"""Per-turn timing must be visible at INFO on the paths users actually take.

The per-phase timers in the orchestrator were always computed but logged at
DEBUG, which no deployment runs. Latency work therefore had no data to stand on,
and two of the three bugs fixed in this project were "a number nobody could
see" -- the mid-frame prompt cut and the stale embedding-model label. These tests
pin the logging itself, so the observability cannot be demoted back to DEBUG
without the suite noticing.

The assertions are on the *shape* of what is logged (which phases, in ms, at
INFO), not on specific durations. A test that asserted "recall takes under 100ms"
would be a flaky test with no diagnostic value: hardware and model load move
those numbers, and a failure would say nothing about whether the bug is fixed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import pytest

from assistant.backend.pipeline.orchestrator import Orchestrator


def _timing_fields(caplog_text: str, prefix: str) -> dict[str, int]:
    """Parse the `key=value` pairs of one timing line into integer milliseconds."""
    line = next(line for line in caplog_text.splitlines() if f"{prefix}:" in line)
    body = line.split(f"{prefix}:", 1)[1]
    return {
        field.partition("=")[0]: int(field.partition("=")[2])
        for field in body.split()
        if field.partition("=")[1] and field.partition("=")[0].endswith("_ms")
    }


class TestToolLoopRoundTiming:
    """The per-round cost must be visible at INFO, not only in Ollama's log.

    A 508s scheduled turn was diagnosable only from llama-server's own log
    (`prompt eval time`, `eval time`, `graphs reused`). Prefill dominates a round
    — measured 383 tok/s prefill against 37 tok/s decode — so `prompt_tokens` per
    round is the number a slow turn has to be explained by, and it belongs in the
    app's log where the rest of the timings are.
    """

    async def test_logs_round_cost_with_measured_token_counts(self, caplog, tmp_path):
        from assistant.backend.pipeline.llm_client import ChatResponse
        from assistant.backend.pipeline.streaming import stream_tool_loop
        from assistant.backend.pipeline.tool_executor import init_store

        init_store(str(tmp_path / "rounds.db"))

        class StubLLM:
            tools_model = "test-model"

            def __init__(self, responses):
                self.responses = list(responses)

            async def chat(self, messages, **kwargs):
                return self.responses.pop(0)

            def context_window(self, model=None):
                return 16384

        llm = StubLLM(
            [
                ChatResponse(
                    content="done",
                    model="m",
                    done=True,
                    prompt_eval_count=15227,
                    eval_count=42,
                    done_reason="stop",
                )
            ]
        )
        caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.streaming")

        async for _ in stream_tool_loop(
            llm,
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="test-model",
            user_id="1",
            session_id="s-rounds",
            max_turns=2,
        ):
            pass

        line = caplog.text
        assert "tool_loop_round:" in line
        for field in ("turn=1", "prompt_tokens=15227", "gen_tokens=42", "round_ms="):
            assert field in line, f"{field} missing from the round line: {line}"


class TestTurnTimingFormat:
    """The consolidated per-turn line, via `_log_turn_timings`."""

    def test_emits_all_supplied_phases_in_milliseconds(self, caplog):
        caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.orchestrator")

        Orchestrator._log_turn_timings(
            100.0,
            episode_ms=0.010,
            routing_ms=0.020,
            recall_ms=0.030,
            plan_ms=0.040,
            extraction_ms=0.050,
            correction_ms=0.060,
            search_ms=0.070,
            ttft_ms=0.080,
        )

        line = caplog.text
        # turn_start is 100.0 in fake time, so total is small but non-negative.
        assert "turn_timings:" in line
        # Every phase the helper accepts must actually reach the log line. A phase
        # that is computed but never logged is precisely the failure mode here.
        for phase, expected_ms in [
            ("routing_ms", 20),
            ("recall_ms", 30),
            ("plan_ms", 40),
            ("extraction_ms", 50),
            ("correction_ms", 60),
            ("search_ms", 70),
            ("ttft_ms", 80),
            ("episode_ms", 10),
        ]:
            assert f"{phase}={expected_ms}" in line, f"{phase} missing or mis-scaled: {line}"

    def test_omits_phases_that_did_not_run(self, caplog):
        """A phase that never ran should be absent, not reported as zero.

        A hardcoded 0 is indistinguishable from "it genuinely took no time", and
        that difference matters when reading a distribution.
        """
        caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.orchestrator")

        Orchestrator._log_turn_timings(100.0, routing_ms=0.020)

        assert "routing_ms=20" in caplog.text
        assert "ttft_ms" not in caplog.text
        assert "search_ms" not in caplog.text

    def test_logs_at_info_not_debug(self, caplog):
        """The whole point: INFO is on in production, DEBUG is not."""
        caplog.set_level(logging.DEBUG, logger="assistant.backend.pipeline.orchestrator")

        Orchestrator._log_turn_timings(100.0, ttft_ms=0.080)

        record = next(r for r in caplog.records if "turn_timings:" in r.getMessage())
        assert record.levelno == logging.INFO, (
            "per-turn timings dropped below INFO, so production cannot see them"
        )


@pytest.fixture(scope="module")
def streaming_source() -> str:
    """Source of the single loop, the one the UI actually uses."""
    import inspect

    from assistant.backend.pipeline import orchestrator as orch_module

    return inspect.getsource(orch_module.Orchestrator._run_turn)


class TestStreamingPathIsInstrumented:
    """The streaming path is what the UI uses. It must be the instrumented one.

    The non-streaming `chat()` path had timings first. The streaming path is the
    one users experience and the one that can measure time-to-first-token at all,
    so it is the one that must not silently go uninstrumented.
    """

    def test_streaming_logs_pre_generation_phases(self, streaming_source):
        assert "turn_pregen:" in streaming_source
        # Each phase present in the pre-generation span.
        for phase in ("routing_ms", "recall_ms", "plan_ms", "extraction_ms", "search_ms"):
            assert f'"{phase}' in streaming_source or f"{phase}=%.0f" in streaming_source, (
                f"{phase} not reported by the streaming path"
            )

    def test_streaming_measures_time_to_first_token(self, streaming_source):
        """TTFT is the latency users feel, and only streaming can measure it."""
        assert "ttft_s" in streaming_source
        # It must be set from turn entry at the first delta, not measured at the
        # end of the stream (which would just be total turn time in disguise).
        assert "time.monotonic() - turn_start" in streaming_source

    def test_ttft_counts_finalize_not_only_text_delta(self, streaming_source):
        """TTFT must trigger on the first *visible* content, whatever carries it.

        `stream_tool_loop` uses blocking `chat()` calls and emits a whole-answer
        `FinalizeEvent`; `TextDeltaEvent` is defined in `streaming.py` but never
        constructed there. A measurement that only watched for `text_delta` would
        therefore report nothing at all for tool turns -- and if a default were
        substituted for the missing value it would report a small, satisfying,
        completely fictional latency for a wait that never ended early.
        """
        assert 'etype in ("text_delta", "finalize")' in streaming_source

    def test_streaming_logs_turn_timings_on_completion(self, streaming_source):
        assert "_log_turn_timings" in streaming_source

    def test_streaming_logs_the_context_composition(self, streaming_source):
        """Where the window went, not just how big it got.

        `context_usage` reports the peak prompt; `context_fixed` says what it is
        made of (system prompt, tool schemas, history, tool results), so the
        throughput work is driven by the split rather than a guess. Chars are the
        ÷4 token estimate; the true count is Ollama's `prompt_eval_count`.
        """
        assert "context_fixed:" in streaming_source
        for field in (
            "session",
            "history_turns",
            "history_pool",
            "system_prompt_chars",
            "tool_schema_chars",
            "history_chars",
            "tool_result_chars",
            "tool_results_dropped",
        ):
            assert field in streaming_source, f"{field} is not reported"


class TestNonStreamingPathIsInstrumented:
    def test_chat_routes_through_the_instrumented_loop(self):
        """chat() no longer logs itself; it drains the loop that does.

        Before unification chat() carried its own timing logging; now both public
        paths go through `_run_turn`, so instrumentation lives in one place and
        the adapter is only a consumer.
        """
        import inspect

        from assistant.backend.pipeline import orchestrator as orch_module

        chat_source = inspect.getsource(orch_module.Orchestrator.chat)
        assert "_run_turn(" in chat_source, "chat() no longer drains the shared loop"

        loop_source = inspect.getsource(orch_module.Orchestrator._run_turn)
        assert "turn_pregen:" in loop_source
        assert "_log_turn_timings" in loop_source
        # Search is logged inside the pre-generation span, so a slow search turn
        # cannot hide behind a low pregen_ms.
        assert "search_ms" in loop_source


class TestEachPhaseReportsItsOwnCost:
    """`routing‖recall` and `plan‖extraction` must not log one number twice.

    Both members of each pair start together and the clocks were read only after
    the shared `gather`, so the *group* wall time was reported under two phase
    names. That makes the line unable to answer the question it exists for --
    which member of the pair is slow -- and every turn in a live window showed
    `routing_ms == recall_ms` and `plan_ms == extraction_ms`.

    These are behavioural tests with widely separated durations (10 ms against
    300 ms); a source-grep would not notice one clock being read twice.
    """

    _ROUTE_S = 0.010
    _RECALL_S = 0.300
    _PLAN_S = 0.020
    _EXTRACTION_S = 0.250

    async def _drive(
        self,
        store,
        stub_llm,
        stub_search,
        monkeypatch,
        *,
        route_s: float,
        recall_s: float,
        plan_s: float,
        extraction_s: float,
        skip_route: bool = False,
    ):
        from assistant.backend.memory.retrieval import MemoryContext, Retriever
        from assistant.backend.pipeline import decision
        from assistant.backend.pipeline import orchestrator as orch_module
        from assistant.backend.pipeline.orchestrator import (
            ChatRequest,
            OrchestratorDeps,
        )
        from assistant.backend.pipeline.reasoner import Action, MemorySufficiency, Plan
        from assistant.backend.pipeline.task_router import TaskType

        orch = Orchestrator(
            deps=OrchestratorDeps(
                store=store,
                retriever=Retriever(store=store, llm_client=stub_llm),
                llm_client=stub_llm,
                search_tool=stub_search,
            )
        )

        async def sleep_retrieve(**kwargs):
            await asyncio.sleep(recall_s)
            return MemoryContext(
                query=kwargs.get("query", ""),
                retrieved_frames=[],
                recent_episodes=[],
                formatted="",
            )

        monkeypatch.setattr(orch.retriever, "retrieve", sleep_retrieve)

        async def sleep_route(*args, **kwargs):
            await asyncio.sleep(route_s)
            return SimpleNamespace(task_type=TaskType.FUNCTIONAL, wants_search=False)

        monkeypatch.setattr(orch_module, "route", sleep_route)

        def sleep_plan(**kwargs):
            time.sleep(plan_s)
            return Plan(action=Action.ANSWER, sufficiency=MemorySufficiency.HIGH)

        monkeypatch.setattr(orch_module, "classify_intent", sleep_plan)

        async def sleep_extraction(**kwargs):
            await asyncio.sleep(extraction_s)
            return {}

        monkeypatch.setattr(orch_module, "store_turn_memory", sleep_extraction)

        async def no_action(text):
            return None

        monkeypatch.setattr(decision, "needs_action", no_action)

        user = await store.create_user("timing_user")
        async for _ in orch.chat_stream(
            ChatRequest(user_id=user.id, message="hello", session_id="timing"),
            skip_route=skip_route,
        ):
            pass

    async def test_parallel_phases_report_their_own_duration(
        self, store, stub_llm, stub_search, monkeypatch, caplog
    ):
        caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.orchestrator")

        await self._drive(
            store,
            stub_llm,
            stub_search,
            monkeypatch,
            route_s=self._ROUTE_S,
            recall_s=self._RECALL_S,
            plan_s=self._PLAN_S,
            extraction_s=self._EXTRACTION_S,
        )

        fields = _timing_fields(caplog.text, "turn_timings")
        assert fields["routing_ms"] < 100, (
            f"routing_ms={fields['routing_ms']} is the routing‖recall group wall "
            f"time, not the router's own {self._ROUTE_S * 1000:.0f} ms: {caplog.text}"
        )
        assert fields["recall_ms"] > 200, (
            f"recall_ms={fields['recall_ms']} did not report the ~"
            f"{self._RECALL_S * 1000:.0f} ms retrieval: {caplog.text}"
        )
        assert fields["plan_ms"] < 100, (
            f"plan_ms={fields['plan_ms']} is the plan‖extraction group wall "
            f"time, not the reasoner's own {self._PLAN_S * 1000:.0f} ms: {caplog.text}"
        )
        assert fields["extraction_ms"] > 150, (
            f"extraction_ms={fields['extraction_ms']} did not report the ~"
            f"{self._EXTRACTION_S * 1000:.0f} ms extraction: {caplog.text}"
        )

    async def test_skip_route_omits_routing_ms(
        self, store, stub_llm, stub_search, monkeypatch, caplog
    ):
        """A router that never ran has no duration -- on either timing line.

        `skip_route` is the fallback branch where the router is deliberately not
        called, reached from four sites in `_handle_scheduled_task`: task-field
        extraction failure, run-now with a name that does not exist, run-now with
        no name given, and unknown intent. The retrieval's duration was being
        logged under the router's name there. A phase that did not run is omitted,
        matching `_log_turn_timings`' own contract
        (`test_omits_phases_that_did_not_run`).

        A scheduled run is *not* one of these sites: `run_scheduled_task` calls
        `self.chat(request)` with no `skip_route`, so it routes and logs
        `routing_ms` like any other turn -- measured in prod 2026-11-09.
        """
        caplog.set_level(logging.INFO, logger="assistant.backend.pipeline.orchestrator")

        await self._drive(
            store,
            stub_llm,
            stub_search,
            monkeypatch,
            route_s=self._ROUTE_S,
            recall_s=0.050,
            plan_s=0.0,
            extraction_s=0.0,
            skip_route=True,
        )

        timings = _timing_fields(caplog.text, "turn_timings")
        assert "routing_ms" not in timings, (
            f"a skip_route turn logged routing_ms for a router that never ran: {caplog.text}"
        )
        assert timings["recall_ms"] > 0, (
            f"the retrieval that did run lost its own number: {caplog.text}"
        )

        pregen = _timing_fields(caplog.text, "turn_pregen")
        assert "routing_ms" not in pregen, (
            f"turn_pregen still reports retrieval as routing on skip_route: {caplog.text}"
        )
