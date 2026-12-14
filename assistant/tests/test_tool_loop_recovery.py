"""The tool loop must end in an answer, not in exhaustion or a 500.

Both behaviours are from the 2026-12-12 prod log:

- qwen4 re-issued the same `web_search` five times and the loop handed it its own
  results for 10 rounds, 20 calls and 46 k characters of tool output, then
  finalized with no answer. A model that is looping needs to be *told to stop*,
  not given more rounds.
- Ollama 500'd mid-generation twice (Metal failed under memory pressure) and the
  turn surfaced "Streaming generation failed" with nothing to read. A backend
  failure is not a bad answer; a smaller model can still answer.
"""

import httpx
import pytest

from assistant.backend.config import settings
from assistant.backend.pipeline.llm_client import ChatResponse, ToolCall
from assistant.backend.pipeline.streaming import (
    _retryable_backend_error,
    stream_tool_loop,
)
from assistant.backend.pipeline.tool_executor import init_store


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


def _tool_call(name: str, **arguments) -> ChatResponse:
    return ChatResponse(
        content="",
        model="m",
        done=True,
        tool_calls=[ToolCall(name=name, arguments=arguments)],
    )


def _answer(text: str) -> ChatResponse:
    return ChatResponse(content=text, model="m", done=True)


def _events(stream) -> list[str]:
    """Collect the SSE frames' JSON payloads, in order."""
    return [frame for frame in stream if frame.startswith("data: ")]


@pytest.mark.asyncio
async def test_a_repeating_tool_call_is_stopped_and_answered(tmp_path, monkeypatch):
    """Two rounds of the same call end tool calling; the model must then answer.

    The executor is stubbed: this pins the loop's brake, not the tools. A real
    tool made the test depend on a model or a store — the gate proved that by
    failing where `compute`'s model call did.
    """
    from assistant.backend.pipeline import tool_executor
    from assistant.backend.pipeline.tool_executor import ToolResult

    async def fake_execute(name, args, **kwargs):
        return ToolResult(success=True, data={"items": ["notes.txt"]})

    monkeypatch.setattr(tool_executor, "execute_tool", fake_execute)
    monkeypatch.setattr(tool_executor, "format_tool_result", lambda result: "notes.txt")

    # `list_files` cannot fail and calls no model: `compute` does both, and inside
    # the gate its model call fails, so the tool never produced a result to
    # duplicate and this test passed only where the model happened to answer.
    llm = StubLLM(
        [
            _tool_call("list_files"),  # new -> executes and is remembered
            _tool_call("list_files"),  # duplicate #2 -> stalled 1
            _tool_call("list_files"),  # duplicate #3 -> stalled 2
            _answer("here is what is in the sandbox"),  # answers once tools are off
        ]
    )

    frames = []
    async for frame in stream_tool_loop(
        llm,
        messages=[{"role": "user", "content": "what files do I have?"}],
        tools=[{"type": "function", "function": {"name": "list_files", "parameters": {}}}],
        model="test-model",
        user_id="1",
        session_id="s-stall",
        max_turns=10,
    ):
        frames.append(frame)

    assert llm.calls[0]["tool_choice"] == "auto"
    # The call after the second stalled round must withhold tools, not offer them.
    assert llm.calls[-1]["tool_choice"] == "none", "a looping model keeps getting tools"
    finalize = [frame for frame in frames if '"type": "finalize"' in frame]
    assert finalize and "sandbox" in finalize[-1]
    # And it says so, rather than looking like a normal turn.
    assert any("repeated tool-call loop" in frame for frame in finalize)


@pytest.mark.asyncio
async def test_a_backend_500_is_answered_by_the_fallback_model(tmp_path, monkeypatch):
    """Ollama dying mid-generation must not become an empty turn."""
    init_store(str(tmp_path / "stream.db"))
    monkeypatch.setattr(settings, "chat_fallback_model", "small-model")

    class FailingBig(StubLLM):
        async def chat(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            if kwargs.get("model") == "big-model":
                request = httpx.Request("POST", "http://ollama/api/chat")
                response = httpx.Response(500, request=request)
                raise httpx.HTTPStatusError("boom", request=request, response=response)
            return _answer("answered by the small model")

    llm = FailingBig([])

    frames = []
    async for frame in stream_tool_loop(
        llm,
        messages=[{"role": "user", "content": "hello"}],
        tools=[],
        model="big-model",
        user_id="1",
        session_id="s-fallback",
        max_turns=2,
    ):
        frames.append(frame)

    assert [call["model"] for call in llm.calls] == ["big-model", "small-model"]
    finalize = [frame for frame in frames if '"type": "finalize"' in frame]
    assert finalize and "answered by the small model" in finalize[-1]
    assert any("answered with small-model" in frame for frame in finalize)


def test_only_server_and_transport_errors_are_retryable():
    request = httpx.Request("POST", "http://ollama/api/chat")

    def status(code: int) -> httpx.HTTPStatusError:
        return httpx.HTTPStatusError(
            "x", request=request, response=httpx.Response(code, request=request)
        )

    assert _retryable_backend_error(status(500))
    assert _retryable_backend_error(status(503))
    assert not _retryable_backend_error(status(400)), "a bad request is our bug, not a retry"
    assert not _retryable_backend_error(status(404))
    assert _retryable_backend_error(httpx.ConnectError("refused", request=request))
    assert not _retryable_backend_error(ValueError("not a network error"))


class _ExhaustsThenFails(StubLLM):
    """Always asks for a tool; the wrap-up call raises, as it did in the run."""

    def __init__(self, wrap_up):
        super().__init__([])
        self.wrap_up = wrap_up
        self.wrap_up_asked = False

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if kwargs.get("tool_choice") == "none":
            self.wrap_up_asked = True
            if isinstance(self.wrap_up, Exception):
                raise self.wrap_up
            return self.wrap_up
        return _tool_call("list_files")


def _finalize_payload(frames: list[str]) -> dict:
    import json

    for frame in reversed(frames):
        if '"type": "finalize"' in frame:
            return json.loads(frame[len("data: ") :])
    raise AssertionError("no finalize event")


@pytest.mark.asyncio
async def test_an_exhausted_loop_whose_wrap_up_fails_has_no_answer(tmp_path, monkeypatch):
    """B-30: the scripted shrug must not be recorded as a successful answer.

    Measured shape: a run used every round, the wrap-up call failed too, and the
    run was filed `completed successfully` with the sentence as its briefing and
    no `task_failure` alert. The fix is the flag, not the wording: only when the
    wrap-up call itself produced nothing.
    """
    from assistant.backend.pipeline import tool_executor
    from assistant.backend.pipeline.tool_executor import ToolResult

    async def fake_execute(name, args, **kwargs):
        return ToolResult(success=True, data={"items": ["a.txt"]})

    monkeypatch.setattr(tool_executor, "execute_tool", fake_execute)
    monkeypatch.setattr(tool_executor, "format_tool_result", lambda result: "a.txt")

    llm = _ExhaustsThenFails(RuntimeError("wrap-up model died"))
    frames = [
        frame
        async for frame in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "run my briefing"}],
            tools=[{"type": "function", "function": {"name": "list_files", "parameters": {}}}],
            model="test-model",
            user_id="1",
            session_id="s-exhausted",
            max_turns=3,
        )
    ]

    assert llm.wrap_up_asked, "the wrap-up call is where the second failure happens"
    payload = _finalize_payload(frames)
    assert "wasn't able to complete" in payload["answer"], "the user still gets a sentence"
    assert payload["no_answer"] is True, (
        "a failed wrap-up leaves no answer; a consumer that records the turn must know"
    )


@pytest.mark.asyncio
async def test_an_exhausted_loop_whose_wrap_up_answers_is_an_answer(tmp_path, monkeypatch):
    """The flag must not fire on the branch working as designed."""
    from assistant.backend.pipeline import tool_executor
    from assistant.backend.pipeline.tool_executor import ToolResult

    async def fake_execute(name, args, **kwargs):
        return ToolResult(success=True, data={"items": ["a.txt"]})

    monkeypatch.setattr(tool_executor, "execute_tool", fake_execute)
    monkeypatch.setattr(tool_executor, "format_tool_result", lambda result: "a.txt")

    llm = _ExhaustsThenFails(_answer("I found three files but could not finish the summary."))
    frames = [
        frame
        async for frame in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "run my briefing"}],
            tools=[{"type": "function", "function": {"name": "list_files", "parameters": {}}}],
            model="test-model",
            user_id="1",
            session_id="s-exhausted-2",
            max_turns=3,
        )
    ]

    payload = _finalize_payload(frames)
    assert payload["answer"].startswith("I found three files")
    assert payload["no_answer"] is False, "the model wrote this wrap-up; it is an answer"


@pytest.mark.asyncio
async def test_a_500_with_a_tool_result_is_retried_once_after_collapsing(
    tmp_path, monkeypatch
):
    """B-48: a 5xx after the guard accepted the call compacts and retries once.

    The 2026-11-04 scheduled prompt was accepted at a projected 29,796 and its
    real size was over the window; Ollama answered 500. The 5xx fallback retries
    with a *smaller model*, which would overflow the same prompt — what can answer
    is a smaller prompt. The oldest tool results must be collapsed and the SAME
    model retried, once.
    """
    from assistant.backend.pipeline import tool_executor
    from assistant.backend.pipeline.tool_executor import ToolResult

    async def fake_execute(name, args, **kwargs):
        return ToolResult(success=True, data={"items": ["a.txt"]})

    monkeypatch.setattr(tool_executor, "execute_tool", fake_execute)
    monkeypatch.setattr(tool_executor, "format_tool_result", lambda result: "a.txt " * 400)

    class Fails500Once(StubLLM):
        def __init__(self):
            super().__init__([])
            self.n = 0

        async def chat(self, messages, **kwargs):
            self.calls.append({"messages": messages, **kwargs})
            self.n += 1
            if self.n == 1:
                return _tool_call("list_files")
            if self.n == 2:
                request = httpx.Request("POST", "http://ollama/api/chat")
                response = httpx.Response(500, request=request)
                raise httpx.HTTPStatusError("boom", request=request, response=response)
            return _answer("answered after collapsing")

    llm = Fails500Once()
    frames = []
    async for frame in stream_tool_loop(
        llm,
        messages=[{"role": "user", "content": "what files do I have?"}],
        tools=[{"type": "function", "function": {"name": "list_files", "parameters": {}}}],
        model="big-model",
        user_id="1",
        session_id="s-compact",
        max_turns=4,
    ):
        frames.append(frame)

    finalize = [f for f in frames if '"type": "finalize"' in f]
    assert finalize and "answered after collapsing" in finalize[-1]
    # Three calls, all the same model: tool call, the 500, the retry.
    assert [c["model"] for c in llm.calls] == ["big-model"] * 3
