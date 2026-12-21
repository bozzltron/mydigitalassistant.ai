"""SSE streaming helpers for the chat endpoint.

Provides event serialization and the streaming response generator.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from dataclasses import asdict, is_dataclass
from enum import Enum

import httpx

logger = logging.getLogger(__name__)

# The qwen renderer's 500 for a transcript whose user turn is not in the prompt.
# Two causes are live — Ollama truncating an over-window prompt from the front, or
# a request that genuinely carried no user turn — and the diagnostic below is the
# only place that can tell them apart after the fact.
_NO_USER_QUERY_MARKER = "no user query found in messages"


def _is_no_user_query_error(exc: BaseException) -> bool:
    """True only for that specific Ollama 500, never for another failure."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    response = exc.response
    if response is None or response.status_code != 500:
        return False
    try:
        body = response.text
    except Exception:  # an unread (streamed) response body explains nothing
        return False
    return _NO_USER_QUERY_MARKER in body.lower()

# When the loop's content allowance is spent, an older tool result is replaced by
# this marker rather than dropped from the message list -- the tool_call it answers
# stays paired, and the model is told the result is gone and can be re-fetched.
DROPPED_TOOL_RESULT = (
    "[earlier tool result dropped to fit this turn's context budget; "
    "run the tool again if you still need it]"
)

# Tools whose success changes what a later read would return. The repeat ledger
# below is cleared when one of these lands, so a read after a write re-runs:
# serving a cached read would hand the model the pre-write state.
_STATE_CHANGING_TOOLS = frozenset({
    "write_file",
    "append_file",
    "download_file",
    "edit_file",
    "delete_file",
    "rename_file",
    "upsert_slot",
    "upsert_association",
    "mark_essential",
    "run_scheduled_task",
})


class ToolLoopEvent:
    """Event types for the tool loop streaming."""
    pass


class TextDeltaEvent(ToolLoopEvent):
    """Text content delta from the LLM."""

    def __init__(self, delta: str):
        self.type = "text_delta"
        self.delta = delta


class ToolCallEvent(ToolLoopEvent):
    """Tool call requested by the model."""

    def __init__(self, tool_calls: list[dict]):
        self.type = "tool_call"
        self.tool_calls = tool_calls


class ToolResultEvent(ToolLoopEvent):
    """Tool execution result."""

    def __init__(self, tool_name: str, success: bool, data: dict, error: str = ""):
        self.type = "tool_result"
        self.tool_name = tool_name
        self.success = success
        self.data = data
        self.error = error


class FinalizeEvent(ToolLoopEvent):
    """Tool loop finalized with answer.

    Carries the loop's **peak prompt size** and the window it was measured in --
    the true context cost of the turn, which the initial `context_stats` line
    (system prompt only) cannot see. Zero when no LLM call ran.

    ``tool_result_chars`` is the peak total characters of tool results held in the
    prompt during the loop -- the part of the prompt that grows with each round.
    Reported alongside the fixed cost (system prompt + tool schemas + history,
    known to the caller) so `context_usage` can show where the window actually
    went. ``tool_results_dropped`` counts older results collapsed to make room for
    a newer one once the turn's content allowance was spent.

    ``no_answer`` is the turn's outcome, not its text: True when the model
    produced no content at all, so ``answer`` is a substituted sentence rather
    than the model's words. Live chat still shows that sentence (the user is
    present); a consumer that *records* the turn — the scheduler — must treat it
    as a failure rather than file the sentence as output. Carried as a flag on
    purpose: comparing `answer` to the sentence would be a phrasing detector,
    which AGENTS.md forbids.

    Two branches substitute a sentence, and both set the flag: a normal answer
    that came back empty, and an exhausted loop whose wrap-up call also failed
    or returned nothing (B-30).
    """

    def __init__(
        self,
        answer: str,
        reasoning_trace: str | None = None,
        prompt_tokens: int = 0,
        context_window: int = 0,
        tool_result_chars: int = 0,
        tool_results_dropped: int = 0,
        no_answer: bool = False,
    ):
        self.type = "finalize"
        self.answer = answer
        self.reasoning_trace = reasoning_trace
        self.prompt_tokens = prompt_tokens
        self.context_window = context_window
        self.tool_result_chars = tool_result_chars
        self.tool_results_dropped = tool_results_dropped
        self.no_answer = no_answer


class ErrorEvent(ToolLoopEvent):
    """Error during tool loop."""

    def __init__(self, error: str):
        self.type = "error"
        self.error = error


class StageEvent(ToolLoopEvent):
    """Live pipeline stage update (mirrors /chat/status for the SSE stream)."""

    def __init__(self, stage: str, detail: str):
        self.type = "stage"
        self.stage = stage
        self.detail = detail


class MetaEvent(ToolLoopEvent):
    """Final stream metadata: session id, task type, extraction/search summaries, search info.

    Carries the same transparency fields the non-streaming ChatResponse exposes
    (search backend + query, "what I learned", task type) onto the SSE stream so
    the UI can render them without a separate request.
    """

    def __init__(
        self,
        session_id: str | None,
        task_type: str,
        extraction_summary: dict | None = None,
        search_extraction_summary: dict | None = None,
        search_info: object | None = None,
        confidence: float | None = None,
        confidence_basis: str | None = None,
        citations: list[str] | None = None,
        memory_context: str | None = None,
        prompt_tokens: int = 0,
        context_window: int = 0,
        conversation_summary: str = "",
        conversation_summary_stale: bool = False,
        conversation_summary_turn_count: int = 0,
        conversation_summary_total_turns: int = 0,
        generation_failed: bool = False,
    ):
        self.type = "meta"
        self.session_id = session_id
        self.task_type = task_type
        self.extraction_summary = extraction_summary
        self.search_extraction_summary = search_extraction_summary
        self.search_info = search_info
        self.confidence = confidence
        self.confidence_basis = confidence_basis
        # The last two ChatResponse fields the stream did not carry, so a
        # consumer that needs the full response shape (the `chat()` adapter, and
        # the CLI) can rebuild it from the stream alone.
        self.citations = citations or []
        self.memory_context = memory_context or ""
        # The tool loop's peak prompt and its window -- the context meter.
        self.prompt_tokens = prompt_tokens
        self.context_window = context_window
        # This conversation's stored summary, if it has one. Transparency: the
        # user can see what the agent compressed about the thread. It rides the
        # meta, not the prompt, so it costs no context.
        self.conversation_summary = conversation_summary
        self.conversation_summary_stale = conversation_summary_stale
        self.conversation_summary_turn_count = conversation_summary_turn_count
        self.conversation_summary_total_turns = conversation_summary_total_turns
        # Which terminal branch the turn ended in. Live chat degrades to a
        # readable sentence on a generation failure, which is right for a user
        # who is present -- but a *consumer* (the scheduler) needs to know the
        # turn produced no answer, and it must learn that structurally rather
        # than by matching the sentence's wording (AGENTS.md forbids phrasing
        # detectors). False on every other branch, including a turn that
        # survived a tool error and produced its answer.
        self.generation_failed = generation_failed


def _event_json_default(obj: object) -> object:
    """JSON fallback for SSE payloads: recurse dataclasses, unwrap enums."""
    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    return str(obj)


def serialize_event(event: ToolLoopEvent) -> str:
    """Serialize a tool loop event as an SSE message."""
    if isinstance(event, TextDeltaEvent):
        data = {'type': 'text_delta', 'delta': event.delta}
        return f"data: {json.dumps(data, default=_event_json_default)}\n\n"
    elif isinstance(event, ToolCallEvent):
        data = {'type': 'tool_call', 'tool_calls': event.tool_calls}
        return f"data: {json.dumps(data, default=_event_json_default)}\n\n"
    elif isinstance(event, ToolResultEvent):
        data = {
            'type': 'tool_result',
            'tool_name': event.tool_name,
            'success': event.success,
            'data': event.data,
            'error': event.error
        }
        return f"data: {json.dumps(data, default=_event_json_default)}\n\n"
    elif isinstance(event, FinalizeEvent):
        data = {
            'type': 'finalize',
            'answer': event.answer,
            'reasoning_trace': event.reasoning_trace,
            'prompt_tokens': event.prompt_tokens,
            'context_window': event.context_window,
            'tool_result_chars': event.tool_result_chars,
            'tool_results_dropped': event.tool_results_dropped,
            'no_answer': event.no_answer,
        }
        return f"data: {json.dumps(data, default=_event_json_default)}\n\n"
    elif isinstance(event, ErrorEvent):
        data = {'type': 'error', 'error': event.error}
        return f"data: {json.dumps(data, default=_event_json_default)}\n\n"
    elif isinstance(event, StageEvent):
        data = {'type': 'stage', 'stage': event.stage, 'detail': event.detail}
        return f"data: {json.dumps(data, default=_event_json_default)}\n\n"
    elif isinstance(event, MetaEvent):
        data = {
            'type': 'meta',
            'session_id': event.session_id,
            'task_type': event.task_type,
            'extraction_summary': event.extraction_summary,
            'search_extraction_summary': event.search_extraction_summary,
            'search_info': event.search_info,
            'confidence': event.confidence,
            'confidence_basis': event.confidence_basis,
            'citations': event.citations,
            'memory_context': event.memory_context,
            'prompt_tokens': event.prompt_tokens,
            'context_window': event.context_window,
            'conversation_summary': event.conversation_summary,
            'generation_failed': event.generation_failed,
        }
        # Only attach coverage metadata when there is a summary; turns without
        # one keep the same event shape they had before coverage tracking.
        if event.conversation_summary:
            data.update({
                'conversation_summary_stale': event.conversation_summary_stale,
                'conversation_summary_turn_count': event.conversation_summary_turn_count,
                'conversation_summary_total_turns': event.conversation_summary_total_turns,
            })
        return f"data: {json.dumps(data, default=_event_json_default)}\n\n"
    else:
        return f"data: {json.dumps({'type': 'unknown'}, default=_event_json_default)}\n\n"


_ACTION_NUDGE = (
    "You ended your turn without performing the action the user asked for. "
    "Do it now — call the tool in this message."
)

_COMPLETION_NUDGE = (
    "You replied that you had done the action, but the tools you called did not "
    "perform it. Call the tool that performs it now."
)

# Rounds granted past the ceiling so a nudge can be acted on. The ceiling is a runaway
# guard, not a policy: the wrap-up path disables tools (`tool_choice="none"`) and asks the
# model what blocked it, so a turn that exhausts its rounds can produce a *reason* but can
# never act. Measured in `experiments/ship_tracker_efficacy/` run 4 — two of three failures
# exited there and supplied the blocker the prompt had asked for ("I don't have direct
# write access"; "should I write ... now?"), while all seven writes followed the completion
# nudge that path skips.
_CEILING_GRACE_ROUNDS = 2

# Two rounds in a row that only re-issued calls already made: the model is not going to
# make progress by calling tools again. Measured 2026-12-12 on qwen4: 10 rounds, 20 tool
# calls, every search a duplicate, 46k characters of tool output and no answer.
_STALLED_ROUNDS_BEFORE_ANSWER = 2
_STALLED_NUDGE = (
    "You have already called these tools in this turn and their results are above. "
    "Do not call a tool again. Answer the user now, in plain language, from those "
    "results — and say plainly if they do not contain enough to answer."
)


def _retryable_backend_error(exc: BaseException) -> bool:
    """True when the model server failed in a way another model can survive.

    A 5xx or a transport error means the request never produced a model result —
    Ollama dying in its Metal backend is the observed case (2026-12-12: two 500s
    mid-generation, "failed to wait for event", on a host at 22.7 GB of swap). A
    4xx (bad request, unknown model) is our bug and must not be papered over by
    silently answering from a different model.
    """
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a hard dependency
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return 500 <= exc.response.status_code < 600
    return isinstance(exc, httpx.TransportError)


def _summarize_call(name: str, args: dict) -> str:
    """A short ``name(key=value, …)`` line for the completion judgement.

    Values are truncated, and a ``content`` argument is omitted entirely: it is a
    whole file body, and the judgement is about *which* tool ran, not what it
    contained.
    """
    if not isinstance(args, dict):
        return name
    parts: list[str] = []
    for key, value in list(args.items())[:3]:
        if key == "content":
            parts.append("content=<omitted>")
            continue
        parts.append(f"{key}={repr(value)[:60]}")
    return f"{name}({', '.join(parts)})"


async def _maybe_nudge(
    *,
    expects_action: bool,
    action_kind: str | None,
    already_nudged: bool,
    completion_nudged: bool,
    tool_calls_made: list[str],
    successful_tool_calls: list[str],
) -> str | None:
    """The nudge note for this turn, or ``None``.

    The model-first fix for a turn that announces an action and never performs it:
    a decision model judged the request needs an action (``expects_action``); if
    the turn ends without doing it, the model is handed its own message back and
    asked to act.

    **One nudge per failure, not one per turn.** There are two distinct failures — the
    model narrated and called nothing, and the model called something that did not
    perform the action — and a single shared allowance meant the second could never fire
    after the first. That is the *common* sequence: narrate, get nudged, then make a
    **read** call, then finalise. The completion judgement exists for exactly that turn
    and was unreachable for it.
    """
    if not expects_action:
        return None

    if not tool_calls_made:
        if already_nudged:
            return None
        logger.info("Action nudge: no tool was called for a request that needs an action")
        return _ACTION_NUDGE

    # A tool ran — but did it do the job? A turn can call a *different* tool (a read)
    # and still claim the write, measured live. Judge the calls structurally: a request
    # scoped to a change or a lookup is not performed by a read — and **a call that
    # failed did nothing**. `tool_calls_made` records attempts (`write_file` exists,
    # `overwrite=True`), so judging by that let a refused overwrite pass as performed
    # and the model was never nudged to retry it.
    if completion_nudged:
        return None
    from assistant.backend.pipeline.decision import action_performed

    if not action_performed(successful_tool_calls, action_kind):
        logger.info("Action nudge: the tool calls did not perform the action")
        return _COMPLETION_NUDGE
    return None


async def stream_tool_loop(
    llm_client,
    messages: list[dict],
    tools: list[dict],
    think: bool = False,
    num_predict: int | None = None,
    model: str | None = None,
    user_id: str = "",
    session_id: str = "",
    max_turns: int | None = None,
    expects_action: bool = False,
    action_kind: str | None = None,
    search_sink: dict | None = None,
) -> AsyncGenerator[str, None]:
    """Stream the full tool loop including tool calls and final answer (SSE format).

    This is Phase 4: stream tool calls too.

    ``expects_action``: a decision model judged that the request needs a tool
    action (``decision.needs_action``). If the model then ends its turn with no
    tool call, it is handed its own message back once and asked to act — the
    model-first fix for a turn that announces an action and never performs it.

    ``search_sink``: an out-parameter. When the model calls ``web_search`` itself,
    the tool already returns a full ``SearchInfo`` next to the text it hands the
    model — and this loop dropped it. So a search the model performed left no
    trace in the UI: no "Searched via Brave", no sources, no trace entry, even
    though the search really ran. The caller passes a dict; the loop puts the most
    recent ``SearchInfo`` under ``"info"``, so the turn's transparency record can
    be the search the model actually used rather than only the pre-generation one.
    """
    from assistant.backend.config import settings
    from assistant.backend.pipeline.context_budget import (
        MIN_GENERATION_TOKENS,
        PROJECTION_CHARS_PER_TOKEN,
        content_char_limit,
    )
    from assistant.backend.pipeline.llm_client import (
        EMPTY_GENERATION_FALLBACK,
        ChatMessage,
        compact_messages,
    )
    from assistant.backend.pipeline.tool_executor import (
        ToolResult,
        execute_tool,
        format_tool_result,
    )

    chat_messages = [ChatMessage(**m) for m in messages]
    loop_model = model or llm_client.tools_model

    # The cap is a runaway guard; the model ends the loop itself. A caller that
    # knows the task's complexity (the orchestrator, from the reasoner's plan)
    # passes a larger ceiling for deep work.
    max_turns = max_turns or settings.max_tool_rounds

    # The peak prompt across the loop's turns -- the turn's true context cost.
    # Turn 1 is the system prompt + history; the tool results that follow are what
    # make the loop the largest prompt in the system, so the peak is usually a
    # later turn. Reported against the window it was measured in.
    max_prompt_tokens = 0
    context_window = llm_client.context_window(loop_model)
    # The tool results held in the prompt, and their peak, so the window's
    # composition is visible per turn (see context_usage). The aggregate is capped
    # at the turn's content allowance: once it is spent, an older result is
    # collapsed to a marker to make room for a newer one, so a long tool chain
    # cannot overflow the window round over round.
    content_allowance = content_char_limit()
    tool_result_messages: list[ChatMessage] = []
    tool_result_chars = 0
    peak_tool_result_chars = 0
    tool_results_dropped = 0

    turn = 0
    reasoning_trace: list[str] = []
    empty_retried = False
    # The action nudge: one per *failure*, and only when the action is missing.
    action_nudged = False
    completion_nudged = False
    tool_calls_made: list[str] = []
    # Names of calls that actually succeeded. The completion check runs on these,
    # not on attempts: a refused write is not a performed action.
    successful_tool_calls: list[str] = []

    # A model that re-issues a call it already made is not making progress, it is
    # spinning — and on the 27B every round of that costs minutes of prefill. This
    # ledger remembers successful, read-shaped calls by (tool, canonical args) so a
    # repeat is answered from the transcript instead of executed again. Only
    # successes are remembered: a failed call stays retryable, which is how the
    # model recovers from a bad path. Measured trigger: a live Max turn searched
    # the same two queries in consecutive rounds (2026-10-24).
    repeat_ledger: dict[str, dict] = {}

    last_content = ""
    # The last measured prompt size and the characters appended since that call.
    # `prompt_eval_count` is the only true token count available; the char
    # allowance is an estimate, and it is checked when a result is appended rather
    # than before the next request. The pre-call guard below uses these.
    last_prompt_tokens = 0
    chars_since_call = 0
    # Whether the pre-call guard has had to collapse a result at any point in this
    # turn. Latched only where it actually collapses (see `_collapse_for_the_next_call`),
    # so the failure diagnostic can distinguish "the guard acted" from "it never fired".
    precall_collapsed = False
    # One grant of grace rounds per turn, spent by whichever site reaches the ceiling with
    # an unperformed action. This variable *is* the loop's termination argument, and it is
    # deliberately local: `while True` above is bounded because the ceiling breaks unless
    # this budget is unspent, and every grant spends it.
    grace_rounds_left = _CEILING_GRACE_ROUNDS

    def _ceiling_needs_an_acting_round() -> bool:
        """At the ceiling, with the request's action still unperformed.

        Bounded by ``completion_nudged``: the nudge is spent the first time this grants a
        round, so it can grant at most once and the loop cannot run away.
        """
        if not expects_action or completion_nudged:
            return False
        from assistant.backend.pipeline.decision import action_performed

        return not action_performed(successful_tool_calls, action_kind)

    def _collapse_for_the_next_call(force: bool = False) -> bool:
        """Make room *before* the next call, not after the overflow.

        Ollama truncates an over-window prompt from the front, and the qwen3.8
        renderer rejects a transcript whose user turn was dropped — HTTP 500,
        "no user query found in messages" (measured 2026-10-24/25: 3 in 23
        attempts). The append-time allowance cannot prevent it: it estimates in
        chars at 4/token and it is spent before the call that overflows. This
        projects from the last **measured** prompt and collapses the oldest tool
        results to the existing marker until the call fits.

        If even every result collapsed is too big, the prompt was already past
        the window; dropping history for this one call is a worse answer but not
        a failed turn.

        `force=True` is the retry path (B-48): the model already answered 5xx, so
        the projection is not trusted — it said the call would fit and it did not.
        Returns whether anything actually changed.
        """
        nonlocal last_prompt_tokens, chars_since_call, tool_result_chars
        nonlocal tool_results_dropped, precall_collapsed
        if not context_window:
            return False
        if not last_prompt_tokens and not force:
            return False

        def projected() -> int:
            return last_prompt_tokens + -(-chars_since_call // PROJECTION_CHARS_PER_TOKEN)

        if not force and projected() + MIN_GENERATION_TOKENS <= context_window:
            return False

        collapsed = 0
        freed = 0
        for old in tool_result_messages:
            fits = projected() + MIN_GENERATION_TOKENS <= context_window
            # `force` means the model already 500'd, so the projection is not
            # believed: collapse at least one result before letting `fits` stop us.
            if fits and (not force or collapsed > 0):
                break
            if old.content == DROPPED_TOOL_RESULT:
                continue
            delta = len(old.content) - len(DROPPED_TOOL_RESULT)
            old.content = DROPPED_TOOL_RESULT
            tool_result_chars = max(0, tool_result_chars - delta)
            chars_since_call = max(0, chars_since_call - delta)
            tool_results_dropped += 1
            collapsed += 1
            freed += delta

        if collapsed:
            precall_collapsed = True
            logger.info(
                "tool_loop_precall_collapse: projected=%d window=%d collapsed=%d "
                "chars_freed=%d",
                projected(),
                context_window,
                collapsed,
                freed,
            )

        if projected() + MIN_GENERATION_TOKENS > context_window:
            logger.warning(
                "tool_loop_precall_compact: projected=%d window=%d — history dropped "
                "for this call instead of sending an over-window prompt",
                projected(),
                context_window,
            )
            from assistant.backend.pipeline.llm_client import compact_messages

            chat_messages[:] = compact_messages(chat_messages)
            tool_result_messages.clear()
            tool_result_chars = 0
            chars_since_call = 0
            last_prompt_tokens = 0
            return True

        return collapsed > 0

    def _project_outgoing(outgoing: list[ChatMessage]) -> tuple[int, str]:
        """The prompt size this call is expected to send, and how it was obtained.

        After a measured call this is exactly the pre-call guard's projection. When
        nothing measured describes the outgoing list — the turn's first call, or one
        whose history was just compacted — it is estimated from what is about to be
        sent and labelled ``initial_chars``: reporting an unmeasured prompt as 0
        would look like evidence that it was empty, and reusing the displaced
        measurement would describe a request that is not being made.
        """
        if last_prompt_tokens:
            return (
                last_prompt_tokens + -(-chars_since_call // PROJECTION_CHARS_PER_TOKEN),
                "measured",
            )
        chars = sum(len(m.content or "") for m in outgoing)
        if tools:
            chars += len(json.dumps(tools, default=str))
        return -(-chars // PROJECTION_CHARS_PER_TOKEN), "initial_chars"

    def _log_no_user_query_diagnostic(outgoing: list[ChatMessage]) -> None:
        """Say what the request carried and what we expected it to cost.

        Identifiers, enums, counts and lengths only: the message text, tool
        arguments and the response body are the user's data and never reach here.
        """
        from assistant.backend.pipeline.tools import SCHEDULED_SESSION_PREFIX

        user_turn_chars = [len(m.content or "") for m in outgoing if m.role == "user"]
        projected_tokens, projection_basis = _project_outgoing(outgoing)
        logger.error(
            "ollama_no_user_query_diagnostic: model=%s turn_kind=%s session=%s "
            "user_turns=%d user_turn_chars=%s last_prompt_tokens=%d "
            "chars_since_call=%d projected_tokens=%d projection_basis=%s "
            "window=%d reserve_tokens=%d precall_collapse_fired=%s",
            loop_model,
            "scheduled" if session_id.startswith(SCHEDULED_SESSION_PREFIX) else "user",
            session_id,
            len(user_turn_chars),
            user_turn_chars,
            last_prompt_tokens,
            chars_since_call,
            projected_tokens,
            projection_basis,
            context_window,
            MIN_GENERATION_TOKENS,
            precall_collapsed,
        )

    compact_retry_spent = False

    async def _chat_or_diagnose(**kwargs):
        """``llm_client.chat``, plus the diagnostic for the no-user-turn 500.

        Every call site routes through here so the line cannot be added to one
        path and forgotten on another. Nothing else changes: the arguments are the
        caller's, a success is returned unchanged, and every failure — target or
        not — is re-raised as the same exception object.

        One exception, added for B-48: a retryable backend failure with a tool
        result to collapse is first answered by collapsing the oldest results and
        retrying the SAME model once. The 5xx on an over-window prompt is not
        something the fallback model can answer — it would overflow too — but a
        smaller prompt can. Spent at most once per turn.
        """
        nonlocal compact_retry_spent
        try:
            return await llm_client.chat(**kwargs)
        except Exception as exc:
            if _is_no_user_query_error(exc):
                _log_no_user_query_diagnostic(kwargs["messages"])
            if (
                _retryable_backend_error(exc)
                and not compact_retry_spent
                and any(m.content != DROPPED_TOOL_RESULT for m in tool_result_messages)
                and _collapse_for_the_next_call(force=True)
            ):
                compact_retry_spent = True
                logger.warning(
                    "Backend %s on a call the pre-call guard accepted; collapsed tool "
                    "results and retrying the same model once",
                    type(exc).__name__,
                )
                reasoning_trace.append(
                    f"model backend {type(exc).__name__}; collapsed context and retried"
                )
                try:
                    return await llm_client.chat(**kwargs)
                except Exception:
                    logger.warning("Compact retry failed too; falling through")
            fallback = getattr(settings, "chat_fallback_model", "") or ""
            requested = kwargs.get("model") or loop_model
            if not _retryable_backend_error(exc) or not fallback or fallback == requested:
                raise
            logger.warning(
                "Model %s failed with %s; answering this turn with %s",
                requested,
                type(exc).__name__,
                fallback,
            )
            reasoning_trace.append(
                f"{requested} failed at the model backend; answered with {fallback}"
            )
            try:
                return await llm_client.chat(**{**kwargs, "model": fallback})
            except Exception:
                # The fallback failing must not hide why: the original error is the
                # one that explains the turn.
                logger.warning("Fallback model %s also failed; re-raising", fallback)
                raise exc from None

    stalled_rounds = 0
    # "auto" until the model shows it is looping; then "none" for the rest of the
    # turn, which is the same lever the exhaustion wrap-up uses.
    tool_choice = "auto"

    while True:
        if turn >= max_turns:
            if grace_rounds_left <= 0 or not _ceiling_needs_an_acting_round():
                break
            logger.info(
                "Tool loop: ceiling reached with the action unperformed; granting %d "
                "round(s) so the completion nudge can fire",
                _CEILING_GRACE_ROUNDS,
            )
            completion_nudged = True
            chat_messages.append(ChatMessage(role="assistant", content=last_content))
            chat_messages.append(ChatMessage(role="user", content=_COMPLETION_NUDGE))
            chars_since_call += len(last_content) + len(_COMPLETION_NUDGE)
            yield serialize_event(
                StageEvent(stage="acting", detail="making sure that was done")
            )
            grace_rounds_left -= _CEILING_GRACE_ROUNDS
            max_turns += _CEILING_GRACE_ROUNDS
        turn += 1
        new_calls_this_round = 0
        duplicates_this_round = 0

        logger.info(
            "DEBUG stream_tool_loop: Turn %d, calling LLM (%s)",
            turn,
            loop_model,
        )
        round_start = time.monotonic()

        # Make room before the request, not after it. See the helper's note.
        _collapse_for_the_next_call()

        response = await _chat_or_diagnose(
            messages=chat_messages,
            tools=tools,
            tool_choice=tool_choice,
            model=loop_model,
            temperature=0.3,
            think=think,
            num_predict=num_predict,
        )
        max_prompt_tokens = max(max_prompt_tokens, response.prompt_eval_count)
        last_prompt_tokens = response.prompt_eval_count or 0
        chars_since_call = 0

        # An empty generation with no tool call means the model emitted nothing:
        # on this stack that is almost always context exhaustion. The prompt —
        # system prompt + every tool schema + history — filled the window and
        # left no room for the answer (llama-server logs truncated=1; Ollama
        # reports done_reason="length"), so the output was cut off to empty.
        # Retry once with history and prior tool chatter dropped, which is the
        # only part of the prompt we can give back. Without this the turn
        # finalized with a comprehension-sounding fallback that hid the cause.
        if (
            not response.tool_calls
            and not (response.content or "").strip()
            and not empty_retried
        ):
            empty_retried = True
            compacted = compact_messages(chat_messages)
            logger.warning(
                "Empty generation (done_reason=%r); retrying with %d of %d "
                "messages after dropping history",
                response.done_reason,
                len(compacted),
                len(chat_messages),
            )
            chat_messages = compacted
            # Re-base *before* the call, the way the guard's own compact branch
            # does: the retry sends a different, compacted list, so the last
            # measurement describes a prompt that is no longer being sent. A
            # failure here must report this call's request — an estimate labelled
            # `initial_chars` — not the pre-compaction prompt it replaced.
            last_prompt_tokens = 0
            chars_since_call = 0
            response = await _chat_or_diagnose(
                messages=chat_messages,
                tools=tools,
                tool_choice="auto",
                model=loop_model,
                temperature=0.3,
                think=think,
                num_predict=num_predict,
            )
            max_prompt_tokens = max(max_prompt_tokens, response.prompt_eval_count)
            # The retry's own measurement replaces the one it displaced.
            last_prompt_tokens = response.prompt_eval_count or 0
            chars_since_call = 0

        # The per-round cost, which until now existed only in Ollama's own server
        # log. `prompt_tokens` is the measured prefill — it dominates a round
        # (measured 383 tok/s prefill vs 37 tok/s decode), and it is the number a
        # slow turn has to be explained by. See docs/CONTEXT_THROUGHPUT.md.
        logger.info(
            "tool_loop_round: turn=%d round_ms=%d prompt_tokens=%d gen_tokens=%d "
            "tool_calls=%d done_reason=%s",
            turn,
            int((time.monotonic() - round_start) * 1000),
            response.prompt_eval_count,
            response.eval_count,
            len(response.tool_calls or []),
            response.done_reason or "-",
        )

        last_content = response.content or ""

        if response.tool_calls:
            # Yield tool call events
            tool_calls_data = [
                {"name": tc.name, "arguments": tc.arguments}
                for tc in response.tool_calls
            ]
            yield serialize_event(ToolCallEvent(tool_calls_data))

            for call in response.tool_calls:
                tool_name = call.name
                raw_args = call.arguments or {}
                tool_calls_made.append(_summarize_call(tool_name, raw_args))

                # Same tool, same arguments, already succeeded this turn: the
                # result is already in the transcript, so running it again buys
                # nothing and costs a round of prefill. Answer from the ledger and
                # tell the model what happened rather than deciding for it.
                signature = f"{tool_name}:{json.dumps(raw_args, sort_keys=True, default=str)}"
                repeat = repeat_ledger.get(signature)
                if repeat is not None and tool_name not in _STATE_CHANGING_TOOLS:
                    repeat["count"] += 1
                    # Exact comparison, not a length test: the aggregate cap
                    # replaces the content with this marker, and a short result
                    # is legitimately shorter than the marker itself.
                    still_visible = repeat["message"].content != DROPPED_TOOL_RESULT
                    where = (
                        "it is earlier in this conversation and still visible"
                        if still_visible
                        else "it has since been dropped to fit the context budget"
                    )
                    note = (
                        f"[already called] You made this exact call earlier in this "
                        f"turn ({_summarize_call(tool_name, raw_args)}), and {where}. "
                        "It was not run again. Use that result, change the arguments, "
                        "or answer with what you have."
                    )
                    if repeat["count"] >= 3:
                        note += (
                            " This is the third identical call in this turn; issuing it "
                            "again will only return this note."
                        )
                    logger.info(
                        "tool call: %s -> duplicate (#%d), not re-run",
                        _summarize_call(tool_name, raw_args),
                        repeat["count"],
                    )
                    yield serialize_event(
                        ToolResultEvent(
                            tool_name=tool_name, success=True, data={"duplicate": True}
                        )
                    )
                    note_message = ChatMessage(role="tool", content=note, name=tool_name)
                    tool_result_messages.append(note_message)
                    chat_messages.append(note_message)
                    tool_result_chars += len(note)
                    chars_since_call += len(note)
                    duplicates_this_round += 1
                    continue

                # A search the model runs as a tool is a real search, and until
                # this stage existed it was invisible while it ran: the user saw
                # the model's prose claim a search with nothing behind it in the
                # UI. The frontend already renders `searching` (StatusIndicator).
                if tool_name == "web_search":
                    query = raw_args.get("query", "") if isinstance(raw_args, dict) else ""
                    yield serialize_event(
                        StageEvent(stage="searching", detail=f"searching the web for {query!r}")
                    )

                # Execute tool
                try:
                    result = await execute_tool(
                        tool_name,
                        raw_args,
                        user_id=user_id,
                        session_id=session_id,
                    )
                except Exception as e:
                    logger.error(f"Tool execution error: {e}")
                    result = ToolResult(success=False, data={}, error=str(e))

                # One INFO line per tool call. Without it a file edit leaves no trace
                # in the log, so a turn that changed a file is invisible — which is
                # how this bug was found by mtime rather than from the logs.
                logger.info(
                    "tool call: %s -> %s",
                    _summarize_call(tool_name, raw_args),
                    "ok"
                    if getattr(result, "success", True)
                    else f"failed: {getattr(result, 'error', '')}",
                )

                if getattr(result, "success", True):
                    successful_tool_calls.append(tool_name)
                    if tool_name in _STATE_CHANGING_TOOLS:
                        # The world moved: a read cached before this may be stale.
                        repeat_ledger.clear()

                # Yield tool result event
                yield serialize_event(
                    ToolResultEvent(
                        tool_name=tool_name,
                        success=getattr(result, "success", True),
                        data=getattr(result, "data", {}),
                        error=getattr(result, "error", ""),
                    )
                )

                # Keep the search record the model actually used. `web_search`
                # returns `{"results": …, "search_info": SearchInfo}`; only the
                # formatted text reached the model, and the record was discarded,
                # which is why a tool-loop search showed up nowhere in the UI.
                if search_sink is not None and getattr(result, "success", False):
                    info = (getattr(result, "data", None) or {}).get("search_info")
                    if info is not None:
                        search_sink["info"] = info

                # Check for finalize
                if tool_name == "finalize":
                    answer = raw_args.get("answer", "Done.")
                    event = FinalizeEvent(
                        answer,
                        "\n\n".join(reasoning_trace) if reasoning_trace else None,
                        prompt_tokens=max_prompt_tokens,
                        context_window=context_window,
                        tool_result_chars=peak_tool_result_chars,
                        tool_results_dropped=tool_results_dropped,
                    )
                    logger.info(
                        "tool_loop_exit: reason=finalize turns=%d tool_calls=%d",
                        turn,
                        len(tool_calls_made),
                    )
                    yield serialize_event(event)
                    return

                # Record think() reasoning
                if tool_name == "think":
                    reasoning_trace.append(raw_args.get("reasoning", ""))

                # Add tool result to messages (surface the error on failure so
                # the model can recover instead of retrying the same call).
                formatted_result = format_tool_result(result)
                # The aggregate cap: the loop's rounds share one content allowance.
                # Collapse older results (oldest first) to make room for this one,
                # so a long tool chain cannot overflow the window round over round.
                if tool_result_chars + len(formatted_result) > content_allowance:
                    for old in tool_result_messages:
                        if tool_result_chars + len(formatted_result) <= content_allowance:
                            break
                        if len(old.content) > len(DROPPED_TOOL_RESULT):
                            tool_result_chars += len(DROPPED_TOOL_RESULT) - len(old.content)
                            old.content = DROPPED_TOOL_RESULT
                            tool_results_dropped += 1
                tool_result_chars += len(formatted_result)
                chars_since_call += len(formatted_result)
                result_message = ChatMessage(
                    role="tool", content=formatted_result, name=tool_name
                )
                tool_result_messages.append(result_message)
                chat_messages.append(result_message)
                peak_tool_result_chars = max(peak_tool_result_chars, tool_result_chars)

                # Remember a successful read-shaped call, so a repeat can be
                # answered from the transcript. The message object is kept (not
                # its text) because the aggregate cap may later collapse it —
                # `still_visible` above reads the live content.
                if (
                    getattr(result, "success", True)
                    and tool_name not in _STATE_CHANGING_TOOLS
                ):
                    repeat_ledger[signature] = {"message": result_message, "count": 1}
                new_calls_this_round += 1

            # A model that keeps re-issuing calls it has already made is not
            # making progress: the loop was handing it the same results until the
            # round budget ran out (measured: 10 rounds, 20 calls, every search a
            # duplicate, 46k characters of tool output, no answer). Two stalled
            # rounds means answer from what is on the table.
            stalled_rounds = (
                stalled_rounds + 1
                if duplicates_this_round and not new_calls_this_round
                else 0
            )
            if stalled_rounds >= _STALLED_ROUNDS_BEFORE_ANSWER:
                logger.info(
                    "Tool loop: %d stalled round(s), answering instead of calling tools again",
                    stalled_rounds,
                )
                reasoning_trace.append(
                    "stopped a repeated tool-call loop and answered from the results it had"
                )
                tool_choice = "none"
                chat_messages.append(
                    ChatMessage(role="user", content=_STALLED_NUDGE)
                )
        else:
            # No tool calls. If the request needed an action and the turn did not
            # perform it, hand the model its own message back once (see _maybe_nudge).
            nudge = await _maybe_nudge(
                expects_action=expects_action,
                action_kind=action_kind,
                already_nudged=action_nudged,
                completion_nudged=completion_nudged,
                tool_calls_made=tool_calls_made,
                successful_tool_calls=successful_tool_calls,
            )
            if nudge:
                action_nudged = True
                # Which failure this was: the completion branch is the one that runs with
                # tool calls in hand, and it is the only one that spends this.
                if tool_calls_made:
                    completion_nudged = True
                    # The nudge was just spent and needs a round to be acted on: if it fired
                    # on the last round, `continue` would fall straight out to the wrap-up
                    # that cannot act. Spends the same budget as the ceiling grant, so the
                    # two sites cannot both extend the loop.
                    if turn >= max_turns and grace_rounds_left > 0:
                        grace_rounds_left -= _CEILING_GRACE_ROUNDS
                        max_turns += _CEILING_GRACE_ROUNDS
                # Surface it: a self-correction the user cannot see is just latency.
                yield serialize_event(
                    StageEvent(stage="acting", detail="making sure that was done")
                )
                chat_messages.append(
                    ChatMessage(role="assistant", content=response.content or "")
                )
                chat_messages.append(ChatMessage(role="user", content=nudge))
                chars_since_call += len(response.content or "") + len(nudge)
                continue
            # No tool calls = direct answer
            logger.info(
                "tool_loop_exit: reason=answered turns=%d tool_calls=%d",
                turn,
                len(tool_calls_made),
            )
            # The model produced no text. Substituting the sentence is right for a
            # user who is present and wrong for a run that is recorded: the
            # answer is not the model's words. The fact travels structurally —
            # `not content`, never `answer == EMPTY_GENERATION_FALLBACK`, which
            # would make this a phrasing detector.
            content = (response.content or "").strip()
            answer = content or EMPTY_GENERATION_FALLBACK
            event = FinalizeEvent(
                answer,
                "\n\n".join(reasoning_trace) if reasoning_trace else None,
                prompt_tokens=max_prompt_tokens,
                context_window=context_window,
                tool_result_chars=peak_tool_result_chars,
                tool_results_dropped=tool_results_dropped,
                no_answer=not content,
            )
            yield serialize_event(event)
            return

    logger.info(
        "tool_loop_exit: reason=exhausted turns=%d tool_calls=%d",
        turn,
        len(tool_calls_made),
    )

    # Max turns reached - synthesize a graceful wrap-up from the model instead
    # of dumping raw tool metadata at the user. This extra LLM call only fires
    # on the already-failing path (per the "lean on the model" principle; a
    # neutral message is a last resort if even the wrap-up call fails).
    answer = None
    try:
        wrap_prompt = ChatMessage(
            role="user",
            content=(
                "You have used all your available tool-call turns "
                "without producing a final answer. Wrap up for the "
                "user now in plain language: state what you were able "
                "to do, what blocked you (including any tool errors), "
                "and what you need from them next. Do not describe "
                "the tool loop internals or repeat raw tool data."
            ),
        )
        chat_messages.append(wrap_prompt)
        chars_since_call += len(wrap_prompt.content)
        _collapse_for_the_next_call()
        wrap_up = await _chat_or_diagnose(
            messages=chat_messages,
            tools=tools,
            tool_choice="none",
            model=loop_model,
            temperature=0.3,
            think=think,
            num_predict=num_predict,
        )
        max_prompt_tokens = max(max_prompt_tokens, wrap_up.prompt_eval_count)
        answer = (wrap_up.content or "").strip() or None
    except Exception:
        logger.warning(
            "Tool wrap-up LLM call failed; using graceful fallback",
            exc_info=True,
        )
    # A wrap-up the model actually wrote is an answer, even though the turn ran
    # out of rounds. A wrap-up that failed or came back empty leaves only the
    # scripted sentence below, which is not the model's words — so the turn
    # produced no answer, and a consumer that *records* the turn must say so.
    #
    # Without this the exhaustion branch reported a normal answer (B-30): a
    # scheduled run exhausted its rounds, its wrap-up call failed too, and the
    # run was filed "completed successfully" with the shrug as its briefing and
    # no `task_failure` alert. Two coincident failures are rare, which is exactly
    # why the outcome has to travel structurally rather than be noticed.
    model_wrote_wrap_up = answer is not None
    if answer is None:
        answer = (
            "I wasn't able to complete that within my allowed steps. "
            "Let me know how you'd like me to adjust."
        )
    event = FinalizeEvent(
        answer,
        "\n\n".join(reasoning_trace) if reasoning_trace else None,
        prompt_tokens=max_prompt_tokens,
        context_window=context_window,
        tool_result_chars=peak_tool_result_chars,
        tool_results_dropped=tool_results_dropped,
        no_answer=not model_wrote_wrap_up,
    )
    yield serialize_event(event)


async def merge_sse(
    primary: AsyncGenerator[str, None],
    event_queue: asyncio.Queue,
    poll: float = 0.05,
) -> AsyncGenerator[str, None]:
    """Interleave primary SSE events with side-channel events from a queue.

    The primary generator (e.g. the orchestrator's stream) is drained by a
    background task, so we never cancel a long-awaited pipeline step while
    polling for stage updates. Both channels are streamed out with at most
    ``poll`` seconds of latency. An unexpected exception in ``primary`` is
    surfaced as an SSE ``error`` event instead of silently ending the stream.
    """
    sentinel = object()
    out: asyncio.Queue = asyncio.Queue()

    async def _drain_primary():
        try:
            async for item in primary:
                out.put_nowait(item)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # surface stream failures as SSE errors
            out.put_nowait(exc)
        finally:
            out.put_nowait(sentinel)

    task = asyncio.create_task(_drain_primary())
    try:
        while True:
            # Side-channel events first (stage updates).
            while not event_queue.empty():
                yield event_queue.get_nowait()
            # Then anything the primary produced since the last poll.
            while not out.empty():
                item = out.get_nowait()
                if item is sentinel:
                    while not event_queue.empty():
                        yield event_queue.get_nowait()
                    return
                if isinstance(item, Exception):
                    yield serialize_event(ErrorEvent(str(item)))
                    while not event_queue.empty():
                        yield event_queue.get_nowait()
                    return
                yield item
            await asyncio.sleep(poll)
    finally:
        task.cancel()