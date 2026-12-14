"""Regression tests for the SSE streaming helpers.

Covers the two pieces added to fix "stream shows a status but no response":
1. ``serialize_event`` for the new ``stage`` event type.
2. ``merge_sse`` — the generator that interleaves live pipeline stage events
   with the primary SSE stream without ever cancelling a long-awaited step.
"""

import asyncio
import json
import re

import httpx
import pytest

from assistant.backend.pipeline.streaming import (
    ErrorEvent,
    MetaEvent,
    StageEvent,
    merge_sse,
    serialize_event,
)


def test_serialize_stage_event():
    """Stage events serialize to the wire format the frontend parses."""
    msg = serialize_event(StageEvent("recall", "checking my memory"))
    assert msg == (
        'data: {"type": "stage", "stage": "recall", '
        '"detail": "checking my memory"}\n\n'
    )


def test_serialize_error_event():
    """Error events match the frontend's expected wire format."""
    msg = serialize_event(ErrorEvent("boom"))
    assert msg == 'data: {"type": "error", "error": "boom"}\n\n'


def test_serialize_meta_event():
    """Meta events serialize dataclass/enum payloads (the SearchInfo shape)."""
    from dataclasses import dataclass
    from enum import Enum

    class Level(Enum):
        SAFE = "safe"

    @dataclass
    class Snippet:
        title: str
        url: str

    @dataclass
    class SearchInfoLike:
        backend: str
        query: str
        level: Level
        results: list

    msg = serialize_event(
        MetaEvent(
            session_id="s-1",
            task_type="search",
            extraction_summary={"slots_applied": 1},
            search_info=SearchInfoLike(
                backend="brave",
                query="hi there",
                level=Level.SAFE,
                results=[Snippet(title="t", url="u")],
            ),
        )
    )
    parsed = json.loads(msg[len("data: "):].strip("\n"))
    assert parsed["type"] == "meta"
    assert parsed["session_id"] == "s-1"
    assert parsed["task_type"] == "search"
    assert parsed["extraction_summary"] == {"slots_applied": 1}
    # Nested dataclasses are expanded; enums become their string values.
    assert parsed["search_info"]["backend"] == "brave"
    assert parsed["search_info"]["level"] == "safe"
    assert parsed["search_info"]["results"] == [{"title": "t", "url": "u"}]



@pytest.fixture(autouse=True)
def _no_model_fallback(monkeypatch):
    """These tests pin what happens *when* the backend 500s.

    The fallback (test_tool_loop_recovery.py) would answer from another model and
    the 500 would never reach the assertions, so it is off here by design.
    """
    from assistant.backend.config import settings

    monkeypatch.setattr(settings, "chat_fallback_model", "")

async def _collect(agen):
    return [ev async for ev in agen]


def _delta(text: str) -> str:
    return f"data: {json.dumps({'type': 'text_delta', 'delta': text})}\n\n"


async def test_merge_sse_interleaves_stage_events():
    """Stage events queued while the pipeline runs reach the client in order."""
    async def primary():
        for i in range(3):
            await asyncio.sleep(0.02)
            yield _delta(str(i))

    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(serialize_event(StageEvent("routing", "reading your message")))
    queue.put_nowait(serialize_event(StageEvent("recall", "checking my memory")))

    events = await _collect(merge_sse(primary(), queue, poll=0.005))

    stage = [ev for ev in events if '"type": "stage"' in ev]
    assert len(stage) == 2

    deltas = [ev for ev in events if '"type": "text_delta"' in ev]
    assert len(deltas) == 3

    # Events queued before the merge started are emitted first.
    assert events[0] == serialize_event(StageEvent("routing", "reading your message"))
    assert events[1] == serialize_event(StageEvent("recall", "checking my memory"))

    # Primary events keep their relative order.
    assert deltas == [_delta("0"), _delta("1"), _delta("2")]


async def test_merge_sse_surfaces_primary_exception():
    """Failures inside the stream become an SSE error event, not a dead stream.

    This matters for the streaming UX: before this, an exception mid-pipeline
    left the tab stuck on "checking my memory" forever.
    """
    async def broken():
        yield serialize_event(StageEvent("routing", "reading your message"))
        raise RuntimeError("boom")

    queue: asyncio.Queue = asyncio.Queue()
    events = await _collect(merge_sse(broken(), queue, poll=0.005))

    assert any(ev == 'data: {"type": "error", "error": "boom"}\n\n' for ev in events)


async def test_merge_sse_flushes_queue_after_primary_completes():
    """Stage events emitted right at completion are not dropped."""
    async def primary():
        yield f"data: {json.dumps({'type': 'finalize', 'answer': 'hi'})}\n\n"

    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(serialize_event(StageEvent("responding", "writing a reply")))

    events = await _collect(merge_sse(primary(), queue, poll=0.005))

    assert any('"type": "stage"' in ev for ev in events)
    assert any('"type": "finalize"' in ev for ev in events)


async def test_merge_sse_emits_stage_events_during_long_pipeline_step():
    """Stage events stream out while the primary is mid-step (not only at
    primary event boundaries). This is the behavior that makes the status bar
    feel live during a multi-second retrieval + LLM turn.
    """
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_primary():
        yield _delta("first")
        started.set()
        await release.wait()  # long awaited pipeline step
        yield _delta("second")

    queue: asyncio.Queue = asyncio.Queue()

    async def observer():
        collected = []
        async for ev in merge_sse(slow_primary(), queue, poll=0.005):
            collected.append(ev)
            if ev == _delta("first"):
                # Pipeline is now blocked on the long step; push a stage update.
                queue.put_nowait(
                    serialize_event(StageEvent("recall", "checking my memory"))
                )
            if '"type": "stage"' in ev:
                break
        release.set()
        return collected

    collected = await observer()
    assert _delta("first") in collected
    assert any('"type": "stage"' in ev for ev in collected)
    # The stage event arrives BEFORE the primary finishes its long step.
    assert collected[-1].startswith("data: ")


async def test_stream_tool_loop_max_turns_wraps_up_not_metadata(tmp_path):
    """Regression: exhausting tool turns streams a model wrap-up, not metadata.

    Before the fix, stream_tool_loop finalized with a hardcoded dump of the
    tool-call records ("I've considered this for N turns. Here's what I found:
    [...]"), leaking internal tool state into the user's chat.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store
    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self, responses):
            self.responses = list(responses)
            self.tools_model = "test-model"
            self.calls = []

        async def chat(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 16384

    failing = ChatResponse(
        content="",
        model="m",
        done=True,
        tool_calls=[ToolCall(name="read_file", arguments={"path": "nope.csv"})],
    )
    wrap_up = ChatResponse(
        content="I couldn't find a file named nope.csv in your sandbox.",
        model="m",
        done=True,
    )
    llm = StubLLM([failing] * 3 + [wrap_up])

    events = []
    async for ev in stream_tool_loop(
        llm,
        messages=[{"role": "user", "content": "read nope.csv from my files"}],
        tools=[],
        model="test-model",
        user_id="1",
        session_id="s-1",
        max_turns=3,
    ):
        events.append(ev)

    stream = "".join(events)
    assert "Here's what I found" not in stream
    assert "read_file" not in "".join(
        ev for ev in events if '"type": "finalize"' in ev
    )

    # The finalize event carries the model's plain-language wrap-up.
    finalize = [ev for ev in events if '"type": "finalize"' in ev]
    assert finalize
    assert "I couldn't find a file named nope.csv" in finalize[-1]

    # The wrap-up LLM call was text-only (tool_choice="none").
    assert llm.calls[-1]["tool_choice"] == "none"

    # Failed reads surfaced on the wire as tool_result errors.
    assert any(
        '"type": "tool_result"' in ev and "File not found" in ev for ev in events
    )


async def test_stream_tool_loop_retries_empty_generation_with_compacted_history(
    tmp_path,
):
    """Regression: an empty generation is retried without history, not surfaced
    as the old comprehension fallback.

    Root cause (live incident 2026-10-01): the tool-loop prompt (system prompt +
    16 tool schemas + 6 turns of history) reached 8169 tokens against an
    8192-token context. The model emitted 23 tokens, was cut off, and returned
    neither content nor a tool call — so the loop finalized with
    "I'm not sure how to respond." Dropping history gives the model room.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self, responses):
            self.responses = list(responses)
            self.tools_model = "test-model"
            self.calls = []

        async def chat(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 16384

    empty = ChatResponse(content="", model="m", done=True, done_reason="length")
    answer = ChatResponse(content="Here is the strategy.", model="m", done=True)
    llm = StubLLM([empty, answer])

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": "the complex question"},
    ]
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            messages=messages,
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-1",
        )
    ]

    # Exactly one retry, and the user sees the model's answer.
    assert len(llm.calls) == 2
    stream = "".join(events)
    assert "I'm not sure how to respond" not in stream
    finalize = [ev for ev in events if '"type": "finalize"' in ev]
    assert finalize and "Here is the strategy." in finalize[-1]

    # The retry dropped history: system + most recent user turn only.
    retry = llm.calls[1]["messages"]
    assert [m.role for m in retry] == ["system", "user"]
    assert retry[-1].content == "the complex question"


async def test_stream_tool_loop_empty_generation_fallback_is_honest(tmp_path):
    """If even the compacted retry is empty, say the context filled — don't
    blame the question."""
    from assistant.backend.pipeline.llm_client import ChatResponse
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            return ChatResponse(
                content="", model="m", done=True, done_reason="length"
            )

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "q"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-1",
        )
    ]

    assert llm.calls == 2  # one original + one compacted retry
    stream = "".join(events)
    assert "I'm not sure how to respond" not in stream
    assert "my working context filled up" in stream


async def test_stream_tool_loop_reports_the_peak_prompt(tmp_path):
    """The finalize carries the loop's *maximum* prompt, not turn 1's.

    The tool result appended after the first call is what makes the loop the
    largest prompt in the system, so the peak is the number the context meter
    needs -- turn 1 is only the system prompt + history.
    """
    import json

    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self, responses):
            self.responses = list(responses)
            self.tools_model = "test-model"

        async def chat(self, messages, **kwargs):
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 16384

    tool_turn = ChatResponse(
        content="",
        model="m",
        done=True,
        prompt_eval_count=9000,
        tool_calls=[ToolCall(name="read_file", arguments={"path": "nope.csv"})],
    )
    answer_turn = ChatResponse(
        content="done", model="m", done=True, prompt_eval_count=15000
    )
    llm = StubLLM([tool_turn, answer_turn])

    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "q"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-1",
        )
    ]
    finalize = [
        json.loads(ev.replace("data: ", "").strip())
        for ev in events
        if '"type": "finalize"' in ev
    ][-1]
    assert finalize["prompt_tokens"] == 15000  # the peak, not turn 1's 9000
    assert finalize["context_window"] == 16384


def test_serialize_finalize_includes_tool_result_chars():
    """The finalize wire format carries the tool-result total and drop count.

    The orchestrator reads them back to log where the window went; if they are not
    serialized the values silently read as 0 and the composition is a lie.
    """
    from assistant.backend.pipeline.streaming import FinalizeEvent

    msg = serialize_event(
        FinalizeEvent(
            "hi",
            prompt_tokens=10,
            context_window=100,
            tool_result_chars=42,
            tool_results_dropped=3,
        )
    )
    parsed = json.loads(msg[len("data: "):].strip("\n"))
    assert parsed["tool_result_chars"] == 42
    assert parsed["tool_results_dropped"] == 3


async def test_stream_tool_loop_reports_tool_result_chars(tmp_path):
    """The finalize carries the total characters of tool results appended.

    That is the part of the prompt that grows round over round. `context_usage`
    reports it with the fixed cost so the window's composition is visible per
    turn rather than inferred.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self, responses):
            self.responses = list(responses)
            self.tools_model = "test-model"

        async def chat(self, messages, **kwargs):
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 16384

    tool_turn = ChatResponse(
        content="",
        model="m",
        done=True,
        tool_calls=[ToolCall(name="read_file", arguments={"path": "nope.csv"})],
    )
    answer_turn = ChatResponse(content="done", model="m", done=True)
    llm = StubLLM([tool_turn, answer_turn])

    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "q"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-1",
        )
    ]
    finalize = [
        json.loads(ev.replace("data: ", "").strip())
        for ev in events
        if '"type": "finalize"' in ev
    ][-1]
    # The failed read appended an "ERROR: ..." tool result, so the total is > 0.
    assert finalize["tool_result_chars"] > 0


async def test_stream_tool_loop_does_not_resend_thinking(tmp_path):
    """§6.3 hygiene: the model's thinking is returned for audit, never re-sent.

    Ported from the removed `run_tool_loop` tests, since that loop was dead in
    production and this one is the only path.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self, responses):
            self.responses = list(responses)
            self.tools_model = "test-model"
            self.calls = []

        async def chat(self, messages, **kwargs):
            self.calls.append(messages)
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 16384

    first = ChatResponse(
        content="",
        model="m",
        done=True,
        thinking="pondering",
        tool_calls=[ToolCall(name="read_file", arguments={"path": "nope.csv"})],
    )
    answer = ChatResponse(content="done", model="m", done=True)
    llm = StubLLM([first, answer])

    async for _ in stream_tool_loop(
        llm,
        messages=[{"role": "user", "content": "q"}],
        tools=[],
        model="test-model",
        user_id="1",
        session_id="s-1",
    ):
        pass

    assert len(llm.calls) == 2
    assert all(
        "pondering" not in (getattr(m, "content", "") or "") for m in llm.calls[1]
    )


async def test_stream_tool_loop_collapses_older_results_when_the_budget_is_spent(
    tmp_path,
):
    """The aggregate cap: rounds share one allowance, older results give way.

    T2 caps each result; without an aggregate cap the loop could still add one per
    round and overflow. Here the allowance fits one large read, so the second read
    collapses the first to a marker -- which the model sees, and which keeps the
    tool_call/tool_result pairing intact.
    """
    from assistant.backend.pipeline import filesystem
    from assistant.backend.pipeline.context_budget import (
        TurnBudget,
        reset_turn_budget,
        set_turn_budget,
    )
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import DROPPED_TOOL_RESULT, stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "stream.db"))
    filesystem.SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
    big = filesystem.SANDBOX_ROOT / "collapse_big.txt"
    big.write_text("\n".join(f"line {i}" for i in range(5000)), encoding="utf-8")
    # A second, *different* file: two reads of the same path are now answered from
    # the repeat ledger and never reach the aggregate cap, which is what this test
    # is about.
    big2 = filesystem.SANDBOX_ROOT / "collapse_big2.txt"
    big2.write_text("\n".join(f"other {i}" for i in range(5000)), encoding="utf-8")

    class StubLLM:
        def __init__(self, responses):
            self.responses = list(responses)
            self.tools_model = "test-model"
            self.calls = []

        async def chat(self, messages, **kwargs):
            self.calls.append(messages)
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 16384

    def read_call(path):
        return ChatResponse(
            content="",
            model="m",
            done=True,
            tool_calls=[ToolCall(name="read_file", arguments={"path": path})],
        )

    llm = StubLLM([
        read_call("collapse_big.txt"),
        read_call("collapse_big2.txt"),
        ChatResponse(content="done", model="m", done=True),
    ])

    # Allowance 4,000 chars: one large read fits, two do not.
    token = set_turn_budget(
        TurnBudget(window_tokens=16384, fixed_cost_chars=0, reserved_output_tokens=16384 - 1000)
    )
    try:
        events = [
            ev
            async for ev in stream_tool_loop(
                llm,
                messages=[{"role": "user", "content": "q"}],
                tools=[],
                model="test-model",
                user_id="1",
                session_id="s-1",
            )
        ]
    finally:
        reset_turn_budget(token)
        big.unlink(missing_ok=True)
        big2.unlink(missing_ok=True)

    finalize = [
        json.loads(ev.replace("data: ", "").strip())
        for ev in events
        if '"type": "finalize"' in ev
    ][-1]
    assert finalize["tool_results_dropped"] >= 1
    # The dropped marker reached the model's messages.
    assert any(
        DROPPED_TOOL_RESULT in (m.content or "")
        for call in llm.calls
        for m in call
    )


async def test_stream_tool_loop_nudges_once_when_an_action_was_expected(tmp_path):
    """Regression: a request that needs an action but gets a reply is nudged once.

    The live failure: asked for a file, the agent announced it ("I'll now create
    X") and called no tool, so nothing was written. A decision model judges that
    the request needs an action (``decision.needs_action``); the loop hands the
    model its own message back once and lets it act.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "nudge.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls: list = []

        async def chat(self, messages, **kwargs):
            self.calls.append(messages)
            if len(self.calls) == 1:
                # The failure: it announces the action and calls no tool.
                return ChatResponse(
                    content="I'll now create the file. Let me write that now!",
                    model="m",
                    done=True,
                )
            if len(self.calls) == 2:
                # After the nudge it acts (read_file on a missing path is enough
                # to prove a tool call happened; no file is written by the test).
                return ChatResponse(
                    content="",
                    model="m",
                    done=True,
                    tool_calls=[
                        ToolCall(name="read_file", arguments={"path": "nudge_probe.txt"})
                    ],
                )
            return ChatResponse(content="Done.", model="m", done=True)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "Create a file called nudge_probe.txt"}],
            tools=[],
            expects_action=True,
        )
    ]

    assert len(llm.calls) >= 2, "the loop must give the model a second chance"
    second = llm.calls[1]
    assert any(
        getattr(m, "role", "") == "user"
        and "without performing the action" in (getattr(m, "content", "") or "")
        for m in second
    ), "the nudge note must reach the model"
    assert any(
        getattr(m, "role", "") == "assistant"
        and "Let me write that now" in (getattr(m, "content", "") or "")
        for m in second
    ), "the model's own message is handed back"
    assert events and '"type": "finalize"' in events[-1]


def test_action_performed_is_structural():
    """A read is not a write, and a lookup is not a change.

    Both halves are regressions from `experiments/ship_tracker_efficacy/`:

    - run 1: 7 of 10 trials read the CSV, never called a write tool, and the previous
      *model* judgement (`outstanding`, `nimble`) called that done;
    - run 2: the first structural rule checked both tool sets and accepted either, so a
      `fetch_url` satisfied a request to write a file — 5 of 10 still failed, one tool
      further along.
    """
    from assistant.backend.pipeline.decision import action_performed

    # A *change* is not performed by a read, nor by a lookup.
    assert not action_performed([], "change")
    assert not action_performed(["read_file", "search_file", "glob"], "change")
    assert not action_performed(["read_file", "fetch_url"], "change")  # run 2's bug
    assert action_performed(["write_file"], "change")
    assert action_performed(["read_file", "edit_file"], "change")
    assert action_performed(["upsert_slot"], "change")

    # A *lookup* is performed by a lookup, and not by a write.
    assert not action_performed(["read_file"], "lookup")
    assert action_performed(["web_search"], "lookup")
    assert action_performed(["fetch_url"], "lookup")
    assert not action_performed(["search_episodes"], "lookup")  # internal, not external

    # An unknown kind performs nothing: the check must not fire on a guess.
    assert not action_performed(["write_file"], None)


async def test_stream_tool_loop_still_judges_completion_after_the_first_nudge(
    tmp_path, monkeypatch
):
    """Narrate -> nudged -> *read* -> finalise: the completion judgement must still run.

    Regression, from a live scheduled task. `_maybe_nudge` checked `already_nudged`
    before both of its branches, so the single allowance was spent by the
    missing-call nudge and the completion judgement — the one written for "a tool ran
    but it did not do the job" — could never fire afterwards. That is the *common*
    sequence, so the branch was dead for the case it exists for: the model narrated, was
    nudged, called `search_file` (a read), and finalised claiming the write.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "sequence.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls: list = []

        async def chat(self, messages, **kwargs):
            self.calls.append(messages)
            if len(self.calls) == 1:
                # Narrates, calls nothing — the missing-call nudge.
                return ChatResponse(content="I'll update the file now.", model="m", done=True)
            if len(self.calls) == 2:
                # Answers the nudge with a *read*, not the write.
                return ChatResponse(
                    content="",
                    model="m",
                    done=True,
                    tool_calls=[
                        ToolCall(name="search_file", arguments={"path": "x.csv", "query": "y"})
                    ],
                )
            if len(self.calls) == 3:
                return ChatResponse(content="Done — the file is updated.", model="m", done=True)
            return ChatResponse(content="Wrote it for real now.", model="m", done=True)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "Update x.csv and write x.geojson"}],
            [],
            expects_action=True,
        )
    ]

    # The *completion* note specifically. Both notes mention "perform", so asserting on
    # that word alone passes even when this branch never runs — which is how the first
    # version of this test passed against the bug it was written for.
    contents = [getattr(m, "content", "") or "" for call in llm.calls for m in call]
    assert any("the tools you called did not perform it" in c for c in contents), contents
    assert events and '"type": "finalize"' in events[-1]


async def test_a_failed_write_is_not_a_performed_action(tmp_path):
    """A refused write must trigger the retry nudge.

    `write_file` on an existing path fails with "File exists: … (use overwrite=True)".
    The completion check judged by tool *name*, so the attempt counted as the action,
    the model was never nudged, and the turn ended reporting a failure it could have
    fixed by calling the same tool with `overwrite=True` — the overwrite failure that
    has been costing scheduled runs.
    """
    from assistant.backend.pipeline.filesystem import get_sandbox_root
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "failed-write.db"))
    target = get_sandbox_root() / "failed_write_probe.txt"
    target.write_text("old", encoding="utf-8")

    class StubLLM:
        tools_model = "test-model"

        def __init__(self):
            self.calls = []

        async def chat(self, messages, **kwargs):
            self.calls.append(list(messages))
            if len(self.calls) == 1:
                # No overwrite flag: this call fails.
                return ChatResponse(
                    content="",
                    model="m",
                    done=True,
                    tool_calls=[
                        ToolCall(
                            name="write_file",
                            arguments={"path": "failed_write_probe.txt", "content": "new"},
                        )
                    ],
                )
            return ChatResponse(content="Could not update it.", model="m", done=True)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "Overwrite failed_write_probe.txt with new content"}],
            [],
            expects_action=True,
            action_kind="change",
        )
    ]

    contents = [getattr(m, "content", "") or "" for call in llm.calls for m in call]
    assert any("the tools you called did not perform it" in c for c in contents), contents
    assert events and '"type": "finalize"' in events[-1]
    target.unlink(missing_ok=True)


async def test_stream_tool_loop_nudges_when_the_calls_did_not_do_it(tmp_path, monkeypatch):
    """The live failure: a tool ran (read_file) but the action was not performed.

    "No tool call" is too coarse — the model called a *different* tool and then
    claimed the write. The completion check is structural now: a request that needs a
    change is not performed by a read, and no model has to be asked.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "completion.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls: list = []

        async def chat(self, messages, **kwargs):
            self.calls.append(messages)
            if len(self.calls) == 1:
                return ChatResponse(
                    content="",
                    model="m",
                    done=True,
                    tool_calls=[ToolCall(name="read_file", arguments={"path": "x.md"})],
                )
            if len(self.calls) == 2:
                return ChatResponse(content="I've created the file.", model="m", done=True)
            return ChatResponse(content="Created it for real now.", model="m", done=True)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    _ = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "Create x.md"}],
            tools=[],
            expects_action=True,
        )
    ]

    assert len(llm.calls) >= 3, "the completion nudge must give the model another round"
    third = llm.calls[2]
    assert any(
        getattr(m, "role", "") == "user"
        and "did not perform it" in (getattr(m, "content", "") or "")
        for m in third
    ), "the completion nudge must reach the model"


async def test_stream_tool_loop_does_not_nudge_when_no_action_expected(tmp_path):
    """The other half: a plain reply finalizes with no extra round."""
    from assistant.backend.pipeline.llm_client import ChatResponse
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "nonudge.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls: list = []

        async def chat(self, messages, **kwargs):
            self.calls.append(messages)
            return ChatResponse(content="Paris.", model="m", done=True)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    _ = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "What's the capital of France?"}],
            tools=[],
            expects_action=False,
        )
    ]
    assert len(llm.calls) == 1, "no nudge round when no action is expected"


async def test_stream_tool_loop_keeps_the_search_it_ran_and_announces_it(monkeypatch):
    """A `web_search` the model runs itself must reach the UI.

    Regression: `execute_web_search` returns `{"results": …, "search_info": …}`, and
    the loop kept only the formatted text and dropped the record. So a search the
    model performed left no trace anywhere — no "Searched via Brave", no sources, no
    trace entry — even though Brave had answered. The user had no way to tell a real
    search from the model's prose claiming one, which is exactly how it was reported:
    "it's saying that it's searching the web, but it's not."
    """
    from assistant.backend.pipeline import tool_executor
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.search import SearchInfo, SearchResult
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import ToolResult

    info = SearchInfo(
        backend="brave",
        query="latest news",
        results=[
            SearchResult(
                title="A real headline", url="https://example.com/a", snippet="s", engine="brave"
            )
        ],
    )

    async def fake_execute(name, args, **kwargs):
        return ToolResult(success=True, data={"results": info.results, "search_info": info})

    monkeypatch.setattr(tool_executor, "execute_tool", fake_execute)

    class StubLLM:
        def __init__(self, responses):
            self.responses = list(responses)
            self.tools_model = "test-model"

        async def chat(self, messages, **kwargs):
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM(
        [
            ChatResponse(
                content="",
                model="m",
                done=True,
                tool_calls=[ToolCall(name="web_search", arguments={"query": "latest news"})],
            ),
            ChatResponse(content="Here you go.", model="m", done=True),
        ]
    )

    sink: dict = {}
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "search the news"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-1",
            search_sink=sink,
        )
    ]

    parsed = [json.loads(ev.replace("data: ", "").strip()) for ev in events]
    assert any(
        e.get("type") == "stage" and e.get("stage") == "searching" for e in parsed
    ), "the search was never announced while it ran"
    assert sink.get("info") is info, "the search record the model used was discarded"



async def test_stream_tool_loop_grants_a_round_at_the_ceiling_to_act(tmp_path):
    """Exhaustion must spend the completion nudge, not fall through to a report.

    Regression, from `experiments/ship_tracker_efficacy/` run 4. The ceiling
    (`while turn < max_turns`) fell through to a wrap-up call that sets
    `tool_choice="none"` and asks the model to "state what blocked you". A turn that ran
    out of rounds could therefore produce a *reason* but never act — and the completion
    nudge, which produced all seven of the run's writes, was never reached, because only
    a round ending with no tool call passes through `_maybe_nudge`.

    Measured: 2 of 3 failures exited that way. The model complied with the question it was
    asked — "I don't have direct write access", "should I write ... now?" — while its tool
    list contained `write_file`.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "ceiling.db"))

    class StubLLM:
        """Reads until the ceiling, exactly like run 4's trials 1 and 7."""

        def __init__(self):
            self.tools_model = "test-model"
            self.calls: list = []

        async def chat(self, messages, **kwargs):
            self.calls.append(list(messages))
            if len(self.calls) <= 2:
                return ChatResponse(
                    content="",
                    model="m",
                    done=True,
                    tool_calls=[
                        ToolCall(
                            name="search_file",
                            arguments={"path": "vessels.csv", "query": "ever"},
                        )
                    ],
                )
            return ChatResponse(content="Done - the file is updated.", model="m", done=True)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "Update ship-tracker.geojson"}],
            [],
            max_turns=2,
            expects_action=True,
            action_kind="change",
        )
    ]

    contents = [m.content or "" for call in llm.calls for m in call]
    assert any("the tools you called did not perform it" in c for c in contents), contents
    # The report-only exit must not run while the action is still unperformed: its prompt
    # asks the model what blocked it, which is how run 4 got a fabricated blocker.
    assert not any("You have used all your available tool-call turns" in c for c in contents), (
        contents
    )
    assert events and '"type": "finalize"' in events[-1]


async def test_stream_tool_loop_grants_a_round_when_the_nudge_lands_on_the_last_turn(
    tmp_path,
):
    """The completion nudge firing on the final round must still get a round to be acted on.

    The other half of the same fix. `_maybe_nudge` hands the model its own message back and
    the loop `continue`s — but if that happens on the last round, the ceiling check
    immediately breaks out to the wrap-up, and the nudge is spent for nothing.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "lastround.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls: list = []

        async def chat(self, messages, **kwargs):
            self.calls.append(list(messages))
            if len(self.calls) == 1:
                return ChatResponse(
                    content="",
                    model="m",
                    done=True,
                    tool_calls=[
                        ToolCall(
                            name="search_file",
                            arguments={"path": "vessels.csv", "query": "ever"},
                        )
                    ],
                )
            if len(self.calls) == 2:
                # Answers the *first* round's read with a claim and no tool call — on the
                # last round, so the completion nudge fires here.
                return ChatResponse(
                    content="The file is updated.", model="m", done=True
                )
            return ChatResponse(content="Done for real now.", model="m", done=True)

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "Update ship-tracker.geojson"}],
            [],
            max_turns=2,
            expects_action=True,
            action_kind="change",
        )
    ]

    contents = [m.content or "" for call in llm.calls for m in call]
    assert any("the tools you called did not perform it" in c for c in contents), contents
    assert not any("You have used all your available tool-call turns" in c for c in contents), (
        contents
    )
    # The nudge was answered by the model, not replaced by a wrap-up.
    assert "Done for real now." in events[-1]


class TestToolLoopExitReasonIsLogged:
    """The loop states why it stopped, at INFO, one greppable line per turn.

    Run 4 had to establish that two trials exited through the ceiling *by construction* —
    from the absence of a nudge in the record — because the wrap-up's answer is
    indistinguishable from an ordinary one at the file level. It is the same reasoning the
    turn-timing lines exist for, and it is pinned the same way.
    """

    def _stub(self, *, always_tools: bool):
        from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall

        class StubLLM:
            def __init__(self):
                self.tools_model = "test-model"
                self.calls = 0

            async def chat(self, messages, **kwargs):
                self.calls += 1
                if always_tools:
                    return ChatResponse(
                        content="",
                        model="m",
                        done=True,
                        tool_calls=[
                            ToolCall(
                                name="search_file",
                                arguments={"path": "vessels.csv", "query": "ever"},
                            )
                        ],
                    )
                return ChatResponse(content="An answer.", model="m", done=True)

            def context_window(self, model=None):
                return 16384

        return StubLLM()

    async def test_logs_answered(self, tmp_path, caplog):
        import logging

        from assistant.backend.pipeline.streaming import stream_tool_loop
        from assistant.backend.pipeline.tool_executor import init_store

        init_store(str(tmp_path / "answered.db"))
        caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")

        async for _ in stream_tool_loop(
            self._stub(always_tools=False),
            [{"role": "user", "content": "hello"}],
            [],
            max_turns=3,
        ):
            pass

        assert "tool_loop_exit: reason=answered" in caplog.text, caplog.text

    async def test_logs_exhausted(self, tmp_path, caplog):
        import logging

        from assistant.backend.pipeline.streaming import stream_tool_loop
        from assistant.backend.pipeline.tool_executor import init_store

        init_store(str(tmp_path / "exhausted.db"))
        caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")

        # `expects_action` is False, so there is nothing to act on and the ceiling is a
        # genuine stop — no grant, and the wrap-up path is taken.
        async for _ in stream_tool_loop(
            self._stub(always_tools=True),
            [{"role": "user", "content": "hello"}],
            [],
            max_turns=1,
        ):
            pass

        assert "tool_loop_exit: reason=exhausted" in caplog.text, caplog.text


async def test_stream_tool_loop_terminates_when_the_model_never_stops_acting(tmp_path):
    """`while True` is bounded, and the bound is `grace_rounds_left`.

    The ceiling stopped being the loop condition when it became a grant, so the
    termination argument is now a variable: the budget starts positive, only decreases,
    and every grant spends it. This pins that, because a runaway here would not fail a
    single turn — a scheduled task's firing path has no cap, so the damage would be
    unbounded work rather than a bad answer.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    init_store(str(tmp_path / "runaway.db"))

    class StubLLM:
        """Reads forever and never performs the change."""

        def __init__(self):
            self.tools_model = "test-model"
            self.calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            return ChatResponse(
                content="",
                model="m",
                done=True,
                tool_calls=[
                    ToolCall(
                        name="search_file",
                        arguments={"path": "vessels.csv", "query": "ever"},
                    )
                ],
            )

        def context_window(self, model=None):
            return 16384

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            [{"role": "user", "content": "Update ship-tracker.geojson"}],
            [],
            max_turns=1,
            expects_action=True,
            action_kind="change",
        )
    ]

    # One round, one granted grace round, then the wrap-up call. Bounded, not a spin.
    assert llm.calls == 4, f"loop did not terminate as bounded: {llm.calls} LLM calls"
    assert events and '"type": "finalize"' in events[-1]


async def test_precall_guard_collapses_before_the_prompt_overflows(
    tmp_path, monkeypatch, caplog
):
    """Regression: an over-window tool round became an HTTP 500, not an answer.

    Live cause (2026-10-24/25, 3 in 23 attempts): the prompt was measured at
    30,840 / 32,768 tokens, the next round appended tool results, Ollama truncated
    the prompt from the front, and the qwen3.8 renderer rejected the transcript
    because the user turn was gone (`no user query found in messages`).

    The append-time allowance cannot catch that — it estimates in chars at a
    generous 4/token. The guard must use the measured prompt and run before the
    call, collapsing the oldest results to the marker.
    """
    import logging

    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import DROPPED_TOOL_RESULT, stream_tool_loop
    from assistant.backend.pipeline.tool_executor import ToolResult, init_store

    # Before the loop runs: caplog's level is applied at emit time, so a later
    # set_level() cannot recover records already filtered out.
    caplog.set_level(logging.INFO)

    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls = []
            self.responses = [
                ChatResponse(
                    content="", model="m", done=True,
                    prompt_eval_count=30_000,
                    tool_calls=[ToolCall(name="read_file", arguments={"path": "big.txt"})],
                ),
                ChatResponse(content="done", model="m", done=True, prompt_eval_count=20_000),
            ]

        async def chat(self, messages, **kwargs):
            self.calls.append(list(messages))
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 32768

    async def fake_execute(name, args, user_id=None, session_id=""):
        return ToolResult(success=True, data={"blob": "x" * 30_000})

    monkeypatch.setattr(
        "assistant.backend.pipeline.tool_executor.execute_tool", fake_execute
    )

    llm = StubLLM()
    events = [
        ev
        async for ev in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "read it"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-1",
        )
    ]

    # The second call was made with the oldest result collapsed, not over the window.
    second = llm.calls[1]
    assert any(m.role == "tool" and m.content == DROPPED_TOOL_RESULT for m in second)
    assert any(m.role == "user" for m in second), "the user turn must survive"

    finalize = [
        json.loads(ev.replace("data: ", "").strip())
        for ev in events
        if '"type": "finalize"' in ev
    ][-1]
    assert finalize["tool_results_dropped"] >= 1

    # The guard is observable: a drop the user did not ask for must be traceable.
    assert any(
        "tool_loop_precall_collapse" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


async def test_precall_guard_compacts_when_collapsing_is_not_enough(
    tmp_path, monkeypatch, caplog
):
    """If the prompt is *already* past the window, drop history for that call.

    Collapsing results cannot help when the measurement alone exceeds the window;
    sending it anyway is a guaranteed Ollama 500. The compacted call keeps the
    system prompt and the user turn only.
    """
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import ToolResult, init_store

    init_store(str(tmp_path / "stream.db"))

    class StubLLM:
        def __init__(self):
            self.tools_model = "test-model"
            self.calls = []
            self.responses = [
                ChatResponse(
                    content="", model="m", done=True,
                    prompt_eval_count=32_000,
                    tool_calls=[ToolCall(name="read_file", arguments={"path": "big.txt"})],
                ),
                ChatResponse(content="done", model="m", done=True, prompt_eval_count=900),
            ]

        async def chat(self, messages, **kwargs):
            self.calls.append(list(messages))
            return self.responses.pop(0)

        def context_window(self, model=None):
            return 32768

    async def fake_execute(name, args, user_id=None, session_id=""):
        return ToolResult(success=True, data={"blob": "x" * 1000})

    monkeypatch.setattr(
        "assistant.backend.pipeline.tool_executor.execute_tool", fake_execute
    )

    llm = StubLLM()
    async for _ in stream_tool_loop(
        llm,
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "read it"},
        ],
        tools=[],
        model="test-model",
        user_id="1",
        session_id="s-1",
    ):
        pass

    second = llm.calls[1]
    assert [m.role for m in second] == ["system", "user"]

    import logging

    caplog.set_level(logging.WARNING)
    assert any(
        "tool_loop_precall_compact" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


# --- the `no user query found in messages` failure path ----------------------
#
# Two candidate causes are live for this 500 (measured 2026-10-24/25: 3 in 23
# attempts): an over-window prompt whose leading user turn Ollama truncated away,
# and an absent/empty user turn in the request we sent. From assistant logs alone
# the failure was indistinguishable, so the next occurrence has to explain itself.
# The line carries identifiers, counts and lengths only: the request text is the
# user's, and a diagnostic is not a place to copy it.

_NO_USER_QUERY_CANARY = "CANARY-private-payload-do-not-log-8842"


def _no_user_query_error(*, body: str = "") -> httpx.HTTPStatusError:
    """The exact shape Ollama's 500 arrives in: an HTTPStatusError, body attached."""
    request = httpx.Request("POST", "http://127.0.0.1:11434/api/chat")
    response = httpx.Response(
        500,
        request=request,
        json={"error": body or "no user query found in messages"},
    )
    return httpx.HTTPStatusError(
        "Server error '500 Internal Server Error'", request=request, response=response
    )


def _diagnostic_lines(caplog) -> list:
    return [
        r for r in caplog.records if "ollama_no_user_query_diagnostic" in r.getMessage()
    ]


def _diagnostic_fields(message: str) -> dict[str, str]:
    """Parse the ``key=value`` pairs a reader (human or verifier) sees on the line."""
    return dict(re.findall(r"(\w+)=(\[[^\]]*\]|\S+)", message))


def _assert_no_content_leaked(record, canary: str) -> None:
    """Neither the rendered line nor the log record's args may carry message text."""
    assert canary not in record.getMessage(), record.getMessage()
    assert canary not in repr(record.args), record.args


class _FailingStubLLM:
    """Calls are recorded and answered from a list; an exception can be scripted."""

    def __init__(self, responses):
        self.tools_model = "test-model"
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    def context_window(self, model=None):
        return 32768


async def test_no_user_query_diagnostic_names_an_absent_user_turn(tmp_path, caplog):
    """No user turn at all is one of the two live causes; the line must say so."""
    import logging

    from assistant.backend.pipeline.context_budget import (
        MIN_GENERATION_TOKENS,
        PROJECTION_CHARS_PER_TOKEN,
    )
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "absent.db"))

    boom = _no_user_query_error()
    llm = _FailingStubLLM([boom])

    messages = [
        {"role": "system", "content": "you are a test system prompt"},
        {"role": "assistant", "content": "an earlier answer with no user turn"},
    ]
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        async for _ in stream_tool_loop(
            llm,
            messages=messages,
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-1",
        ):
            pass

    # One failure line, one call, and the *same* exception object re-raised.
    assert excinfo.value is boom
    assert len(llm.calls) == 1
    lines = _diagnostic_lines(caplog)
    assert len(lines) == 1, [r.getMessage() for r in caplog.records]
    record = lines[0]
    assert record.levelname == "ERROR"

    fields = _diagnostic_fields(record.getMessage())
    assert fields["model"] == "test-model"
    assert fields["turn_kind"] == "user"
    assert fields["session"] == "s-1"
    # Zero user turns is the proof of "absent", without exposing any text.
    assert int(fields["user_turns"]) == 0
    assert json.loads(fields["user_turn_chars"]) == []
    # No measured prompt yet: an estimate, explicitly labelled — never a bare 0.
    assert int(fields["last_prompt_tokens"]) == 0
    assert int(fields["chars_since_call"]) == 0
    assert fields["projection_basis"] == "initial_chars"
    outgoing_chars = sum(len(m["content"]) for m in messages)
    assert int(fields["projected_tokens"]) == -(-outgoing_chars // PROJECTION_CHARS_PER_TOKEN)
    assert int(fields["projected_tokens"]) > 0
    assert int(fields["window"]) == 32768
    assert int(fields["reserve_tokens"]) == MIN_GENERATION_TOKENS
    assert fields["precall_collapse_fired"] == "False"


async def test_no_user_query_diagnostic_shows_an_empty_latest_user_turn(
    tmp_path, caplog
):
    """An empty *latest* user turn is the other absent/empty shape — and no text."""
    import logging

    from assistant.backend.pipeline.context_budget import PROJECTION_CHARS_PER_TOKEN
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "empty.sqlite.db"))

    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": f"description carrying {_NO_USER_QUERY_CANARY}",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    messages = [
        {"role": "system", "content": f"system prompt {_NO_USER_QUERY_CANARY}"},
        {"role": "user", "content": f"first user turn {_NO_USER_QUERY_CANARY}"},
        {"role": "assistant", "content": f"an answer {_NO_USER_QUERY_CANARY}"},
        {"role": "user", "content": ""},
    ]
    llm = _FailingStubLLM([_no_user_query_error()])

    with pytest.raises(httpx.HTTPStatusError):
        async for _ in stream_tool_loop(
            llm,
            messages=messages,
            tools=tools,
            model="test-model",
            user_id="1",
            session_id="s-2",
        ):
            pass

    lines = _diagnostic_lines(caplog)
    assert len(lines) == 1, [r.getMessage() for r in caplog.records]
    fields = _diagnostic_fields(lines[0].getMessage())

    # Both user turns, in order, by length: the zero-length last one is the evidence.
    assert int(fields["user_turns"]) == 2
    assert json.loads(fields["user_turn_chars"]) == [
        len(messages[1]["content"]),
        0,
    ]
    # The estimate counts the tool schemas the request carries as well.
    the_chars = sum(len(m["content"]) for m in messages) + len(json.dumps(tools))
    assert int(fields["projected_tokens"]) == -(-the_chars // PROJECTION_CHARS_PER_TOKEN)

    _assert_no_content_leaked(lines[0], _NO_USER_QUERY_CANARY)
    assert _NO_USER_QUERY_CANARY not in caplog.text


async def test_no_user_query_diagnostic_marks_a_scheduled_turn(tmp_path, caplog):
    """The `scheduled-` session contract is how a task run is told from a chat turn."""
    import logging

    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "scheduled.db"))

    llm = _FailingStubLLM([_no_user_query_error()])
    with pytest.raises(httpx.HTTPStatusError):
        async for _ in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "monitor the release notes"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="scheduled-morning_briefing-2026_10_30",
        ):
            pass

    fields = _diagnostic_fields(_diagnostic_lines(caplog)[0].getMessage())
    assert fields["turn_kind"] == "scheduled"
    assert fields["session"] == "scheduled-morning_briefing-2026_10_30"


async def test_no_user_query_diagnostic_reports_the_measured_projection(
    tmp_path, monkeypatch, caplog
):
    """After a measured call the projection is the guard's own arithmetic.

    Replays the over-window guard scenario: round 1 measures 30,000 prompt tokens,
    a 30k-char result lands, the pre-call guard collapses it — and then the next
    call fails. The line must show the measured prompt, the chars still pending,
    the projection they add up to, the window, the reserve, and that the collapse
    fired. That is the whole difference between "we predicted over-window" and "we
    sent something else".
    """
    import logging

    from assistant.backend.pipeline.context_budget import (
        MIN_GENERATION_TOKENS,
        PROJECTION_CHARS_PER_TOKEN,
    )
    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import ToolResult, init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "measured.db"))

    async def fake_execute(name, args, user_id=None, session_id=""):
        return ToolResult(success=True, data={"blob": "x" * 30_000})

    monkeypatch.setattr(
        "assistant.backend.pipeline.tool_executor.execute_tool", fake_execute
    )

    first = ChatResponse(
        content="",
        model="m",
        done=True,
        prompt_eval_count=30_000,
        tool_calls=[
            ToolCall(
                name="read_file",
                arguments={"path": f"{_NO_USER_QUERY_CANARY}.txt"},
            )
        ],
    )
    llm = _FailingStubLLM([first, _no_user_query_error()])

    with pytest.raises(httpx.HTTPStatusError):
        async for _ in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "read it"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-3",
        ):
            pass

    # The failing call was the loop's second and last one: no retry, no new call.
    assert len(llm.calls) == 2
    line = _diagnostic_lines(caplog)[0]
    fields = _diagnostic_fields(line.getMessage())

    assert int(fields["user_turns"]) == 1
    assert json.loads(fields["user_turn_chars"]) == [len("read it")]
    assert int(fields["last_prompt_tokens"]) == 30_000
    assert fields["projection_basis"] == "measured"
    assert int(fields["window"]) == 32768
    assert int(fields["reserve_tokens"]) == MIN_GENERATION_TOKENS
    assert fields["precall_collapse_fired"] == "True"

    # The projection is exactly `_collapse_for_the_next_call`'s arithmetic.
    chars_since_call = int(fields["chars_since_call"])
    assert chars_since_call > 0
    assert int(fields["projected_tokens"]) == (
        30_000 + -(-chars_since_call // PROJECTION_CHARS_PER_TOKEN)
    )
    # And after the collapse the guard judged the call to fit.
    assert int(fields["projected_tokens"]) + MIN_GENERATION_TOKENS <= 32768
    # Collapsing fired meta-lines too, so the drop is traceable independently.
    assert any(
        "tool_loop_precall_collapse" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]

    _assert_no_content_leaked(line, _NO_USER_QUERY_CANARY)


async def test_no_user_query_diagnostic_covers_the_empty_generation_retry(
    tmp_path, caplog
):
    """The compacted retry is a second call site; a failure there must explain itself.

    The retry replaces the message list, so the prompt measured just before it
    describes a request that is no longer being sent. The line must re-base to the
    compacted request — an estimate, labelled as one — or the next diagnosis starts
    from a size for something we did not ask.
    """
    import logging

    from assistant.backend.pipeline.context_budget import PROJECTION_CHARS_PER_TOKEN
    from assistant.backend.pipeline.llm_client import ChatResponse
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "retry.db"))

    empty = ChatResponse(
        content="", model="m", done=True, done_reason="length", prompt_eval_count=5000
    )
    llm = _FailingStubLLM([empty, _no_user_query_error()])

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "an earlier question"},
        {"role": "assistant", "content": "an earlier answer"},
        {"role": "user", "content": "the real question"},
    ]
    with pytest.raises(httpx.HTTPStatusError):
        async for _ in stream_tool_loop(
            llm,
            messages=messages,
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-4",
        ):
            pass

    assert len(llm.calls) == 2
    # The line describes the messages the retry actually sent (compacted: 1 user turn).
    line = _diagnostic_lines(caplog)[0]
    fields = _diagnostic_fields(line.getMessage())
    assert int(fields["user_turns"]) == 1
    assert json.loads(fields["user_turn_chars"]) == [len("the real question")]
    # The 5,000-token measurement was taken on the *pre-compaction* prompt, which
    # this call does not send: it is discarded, not reported as this call's size.
    assert int(fields["last_prompt_tokens"]) == 0
    assert int(fields["chars_since_call"]) == 0
    assert fields["projection_basis"] == "initial_chars"
    # The projection is the estimate for the request that went out, not for the
    # prompt it replaced.
    sent = llm.calls[1]["messages"]
    assert [m.role for m in sent] == ["system", "user"]
    sent_chars = sum(len(m.content or "") for m in sent)
    assert int(fields["projected_tokens"]) == -(-sent_chars // PROJECTION_CHARS_PER_TOKEN)
    assert int(fields["projected_tokens"]) < 5000
    assert fields["precall_collapse_fired"] == "False"


async def test_no_user_query_diagnostic_covers_the_wrap_up_call(tmp_path, caplog):
    """A failing wrap-up is swallowed into the fallback — the line must survive it."""
    import logging

    from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "wrapup.db"))

    tool_round = ChatResponse(
        content="",
        model="m",
        done=True,
        prompt_eval_count=1234,
        tool_calls=[ToolCall(name="read_file", arguments={"path": "absent.csv"})],
    )
    llm = _FailingStubLLM([tool_round, _no_user_query_error()])

    events = []
    async for ev in stream_tool_loop(
        llm,
        messages=[{"role": "user", "content": "read absent.csv"}],
        tools=[],
        model="test-model",
        user_id="1",
        session_id="s-5",
        max_turns=1,
    ):
        events.append(ev)

    # The wrap-up call went out with tools disabled, as before.
    assert llm.calls[-1]["tool_choice"] == "none"
    line = _diagnostic_lines(caplog)[0]
    fields = _diagnostic_fields(line.getMessage())
    # The wrap prompt is the second user turn in the request it sent.
    assert int(fields["user_turns"]) == 2
    assert json.loads(fields["user_turn_chars"])[0] == len("read absent.csv")
    assert fields["projection_basis"] == "measured"
    assert int(fields["last_prompt_tokens"]) == 1234

    # Behaviour unchanged: the swallow still yields the graceful fallback.
    finalize = [ev for ev in events if '"type": "finalize"' in ev]
    assert finalize
    assert "I wasn't able to complete that within my allowed steps." in finalize[-1]


async def test_success_and_unrelated_errors_emit_no_diagnostic(tmp_path, caplog):
    """The line is for one failure only: success and other errors stay silent."""
    import logging

    from assistant.backend.pipeline.llm_client import ChatResponse
    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "silent.db"))

    # 1. A successful turn logs nothing new, and the request is untouched.
    ok = _FailingStubLLM([ChatResponse(content="An answer.", model="m", done=True)])
    events = [
        ev
        async for ev in stream_tool_loop(
            ok,
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-6",
            num_predict=64,
        )
    ]
    assert any('"type": "finalize"' in ev for ev in events)
    assert _diagnostic_lines(caplog) == []
    sent = ok.calls[0]
    assert sent["tool_choice"] == "auto"
    assert sent["temperature"] == 0.3
    assert sent["model"] == "test-model"
    assert sent["think"] is False
    assert sent["num_predict"] == 64
    # The outgoing messages are the caller's, unmodified.
    assert [m.role for m in sent["messages"]] == ["user"]
    assert sent["messages"][0].content == "hello"

    # 2. A different 500 is not the target: it propagates, silently.
    other = _no_user_query_error(body="model 'nope' not found")
    llm = _FailingStubLLM([other])
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        async for _ in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-6",
        ):
            pass
    assert excinfo.value is other
    assert _diagnostic_lines(caplog) == []

    # 3. A non-HTTP failure is not the target either.
    class BoomError(RuntimeError):
        pass

    boom = BoomError("not an HTTP error")
    llm = _FailingStubLLM([boom])
    with pytest.raises(BoomError) as excinfo:
        async for _ in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-6",
        ):
            pass
    assert excinfo.value is boom
    assert _diagnostic_lines(caplog) == []


@pytest.mark.parametrize("status", [400, 503])
async def test_a_non_500_carrying_the_marker_is_not_the_target(tmp_path, caplog, status):
    """The marker alone is not the failure: only a 500 is the Ollama case we diagnose."""
    import logging

    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / f"status-{status}.db"))

    request = httpx.Request("POST", "http://127.0.0.1:11434/api/chat")
    response = httpx.Response(
        status,
        request=request,
        json={"error": "no user query found in messages"},
    )
    other = httpx.HTTPStatusError("boom", request=request, response=response)
    llm = _FailingStubLLM([other])

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        async for _ in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-status",
        ):
            pass
    assert excinfo.value is other
    assert len(llm.calls) == 1
    assert _diagnostic_lines(caplog) == []


async def test_an_unread_body_cannot_mask_the_original_error(tmp_path, caplog):
    """A streamed 500 whose body was never read must not turn into ResponseNotRead.

    `response.text` raises on an unread stream. The matcher has to treat that as
    "not explained" and let the original HTTPStatusError propagate, same object.
    """
    import logging

    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")
    init_store(str(tmp_path / "unread.db"))

    request = httpx.Request("POST", "http://127.0.0.1:11434/api/chat")
    response = httpx.Response(
        500,
        request=request,
        stream=httpx.ByteStream(b"no user query found in messages"),
    )
    original = httpx.HTTPStatusError("boom", request=request, response=response)
    llm = _FailingStubLLM([original])

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        async for _ in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-unread",
        ):
            pass
    assert excinfo.value is original
    assert len(llm.calls) == 1
    assert _diagnostic_lines(caplog) == []


async def test_canary_in_the_latest_user_turn_and_tool_arguments_stays_out(
    tmp_path, caplog
):
    """Privacy with a non-empty latest turn, tool-call arguments and a tool result.

    The earlier canary sat in turns that were not the latest one, and the latest
    was empty, so a diagnostic that logged the last user body would have passed.
    Here every place a body or argument could leak carries the canary.
    """
    import logging

    from assistant.backend.pipeline.streaming import stream_tool_loop
    from assistant.backend.pipeline.tool_executor import init_store

    caplog.set_level(logging.DEBUG)
    init_store(str(tmp_path / "leak.db"))

    messages = [
        {"role": "system", "content": f"system {_NO_USER_QUERY_CANARY}"},
        {"role": "user", "content": f"latest question {_NO_USER_QUERY_CANARY}"},
        {
            "role": "assistant",
            "content": f"calling a tool {_NO_USER_QUERY_CANARY}",
            "tool_calls": [
                {
                    "function": {
                        "name": "read_file",
                        "arguments": {"path": f"{_NO_USER_QUERY_CANARY}.txt"},
                    }
                }
            ],
        },
        {"role": "tool", "content": f"result {_NO_USER_QUERY_CANARY}", "name": "read_file"},
    ]
    llm = _FailingStubLLM([_no_user_query_error()])

    with pytest.raises(httpx.HTTPStatusError):
        async for _ in stream_tool_loop(
            llm,
            messages=messages,
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-leak",
        ):
            pass

    lines = _diagnostic_lines(caplog)
    assert len(lines) == 1, [r.getMessage() for r in caplog.records]
    fields = _diagnostic_fields(lines[0].getMessage())
    assert json.loads(fields["user_turn_chars"]) == [
        len(f"latest question {_NO_USER_QUERY_CANARY}")
    ]
    _assert_no_content_leaked(lines[0], _NO_USER_QUERY_CANARY)
    assert _NO_USER_QUERY_CANARY not in caplog.text


@pytest.mark.asyncio
async def test_cancelling_the_consumer_cancels_the_blocking_llm_call():
    """T4: stop must reach the blocking model call, not just the spinner.

    The turn runs in a task; cancelling it cancels the `await llm_client.chat`
    inside the tool loop. If this ever regresses to "stop the UI only", the
    fake client's sleep would run to completion and `cancelled` would stay
    unset — the honest fallback the ticket forbids shipping in place of a real
    stop for an in-flight generation.
    """
    from assistant.backend.pipeline.streaming import stream_tool_loop

    started = asyncio.Event()
    cancelled = asyncio.Event()

    class FakeLLM:
        tools_model = "fake-model"

        def context_window(self, model):
            return 8192

        async def chat(self, **kwargs):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    async def consume():
        async for _ in stream_tool_loop(
            FakeLLM(), [{"role": "user", "content": "hi"}], [], max_turns=1
        ):
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set(), "the blocking model call was not cancelled"


def test_the_precall_projection_rejects_the_2026_11_04_overflow():
    """B-34: the projection constant must not accept a prompt that then 500s.

    The 2026-11-04 scheduled turn was projected at 29,796 tokens against a 32,768
    window with a 1,024 reserve and accepted; Ollama answered 500 "no user query".
    Measured 2026-12-14 with that shape: JSON tool results tokenize at 2.55-2.57
    chars/token, so the real prompt was ~33,679 tokens — 911 over the window. The
    constant of 3 was measured on mixed prose (2.96-3.1) and under-counted the
    content that actually fills a context.

    This recomputes the guard's own arithmetic for that turn: with the constant in
    the code the call is rejected, with the old 3 it was accepted. It is the
    arithmetic that is being pinned — the guard's behaviour has its own tests.
    """
    from assistant.backend.pipeline.context_budget import (
        MIN_GENERATION_TOKENS,
        PROJECTION_CHARS_PER_TOKEN,
    )

    window = 32768
    last_prompt_tokens, chars_since_call = 7794, 66006

    projected_now = last_prompt_tokens + -(-chars_since_call // PROJECTION_CHARS_PER_TOKEN)
    assert projected_now + MIN_GENERATION_TOKENS > window, (
        "the guard would accept a prompt the measured tokenizer puts over the window"
    )

    projected_old = last_prompt_tokens + -(-chars_since_call // 3)
    assert projected_old + MIN_GENERATION_TOKENS <= window, (
        "the old constant no longer reproduces the accepted call this test is about"
    )

    # And the measured real size, at the ratio the replay found:
    real_tokens = last_prompt_tokens + chars_since_call / 2.55
    assert real_tokens > window
