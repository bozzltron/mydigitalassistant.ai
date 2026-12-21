"""Orchestrator: runs the cognitive loop for chat turns."""

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import urlparse

from pydantic import BaseModel

from assistant.backend.config import settings
from assistant.backend.memory.retrieval import (
    MemoryContext,
    Retriever,
    format_memory_context,
)
from assistant.backend.memory.store import MemoryStore
from assistant.backend.pipeline.context_budget import (
    history_char_limit,
    measure_budget,
    reset_turn_budget,
    set_turn_budget,
)
from assistant.backend.pipeline.llm_client import (
    EMPTY_GENERATION_FALLBACK,
    ChatMessage,
    OllamaClient,
    build_system_prompt,
    system_prompt_overhead,
)
from assistant.backend.pipeline.reasoner import (
    Action,
    Plan,
    classify_intent,
    format_plan_for_prompt,
)
from assistant.backend.pipeline.search import (
    SearchInfo,
    SearchResult,
    WebSearchTool,
    clean_image_url,
    normalize_url,
    search_info_payload,
)
from assistant.backend.pipeline.task_router import TaskType, route
from assistant.backend.pipeline.tools import builtin_tools, filter_tools_for_session
from assistant.backend.pipeline.user_content import CONTENT_SLOT_KEY

if TYPE_CHECKING:  # avoids the circular import the lazy imports below also dodge
    from assistant.backend.pipeline.extractor import ExtractionResult

logger = logging.getLogger(__name__)

T = TypeVar("T")


async def _timed(coro: Awaitable[T]) -> tuple[T, float]:
    """Await one coroutine and return its result with its own duration.

    Phases are logged individually but run in concurrent groups, so reading one
    clock either side of the group's `gather` gives every member the group's wall
    time. Wrapping each member measures that member; the wrappers still go into
    the same `gather`, so the work stays concurrent.
    """
    start = time.monotonic()
    result = await coro
    return result, time.monotonic() - start


# One wording, shared by chat() and chat_stream(). Local inference can be slow
# (large prefill, model load) or the backend briefly unreachable; both paths must
# degrade to the same readable sentence rather than raising.
_GENERATION_FAILURE_MESSAGE = (
    "I'm having trouble reaching my language model right now. "
    "It may still be loading or thinking through a long answer — "
    "please try again in a moment."
)


def _format_search_result(result: SearchResult) -> str:
    """One prompt line for a search result, with its page date when known.

    Brave's LLM Context supplies ``sources[].age`` (``SearchResult.published``);
    showing it lets the model weigh freshness — a 2025 page should not answer a
    "today" question (docs/SEARCH.md §5).
    """
    published = getattr(result, "published", None)
    stamp = f" ({published})" if isinstance(published, str) and published else ""
    return f"- [{result.title}]({result.url}){stamp} - {result.snippet}"


# Image filenames that are site furniture rather than content. The frontend
# filters this class before rendering a hero (`utils/media.ts` `isJunkImage`);
# here it matters for a different reason — a logo offered as a candidate wastes a
# prompt line and invites the model to illustrate an answer with a brand mark.
# Measured on a live query: an image-index candidate was
# `stock_logo_2020.png`, and a result's image was `fb-emh-default.jpg`.
_JUNK_IMAGE = re.compile(
    r"(^|[/_.-])(logos?|icons?|favicons?|sprite|brand|branding|badge|avatar|"
    r"placeholder|blank|spacer|pixel|advert|advertisement|sponsor|banner|"
    r"default|social)([/_.-]|$)",
    re.IGNORECASE,
)


def _is_junk_image(url: str) -> bool:
    return bool(_JUNK_IMAGE.search(url))


def _format_image_candidates(
    search_results: list[SearchResult],
    search_info: "SearchInfo | None",
    limit: int = 6,
) -> str:
    """The images this search returned, listed so the model can place one itself.

    Search is the only source of imagery (docs/SEARCH.md §6). The old rule picked
    a hero by *position* — the first result's og:image — which is why it so often
    showed site chrome: with the LLM Context endpoint the image index is never
    called, so the pool is OG thumbnails. The model can see the titles and knows
    what its own paragraph says, which is the judgement a positional rule cannot
    make.

    Brave's query-matched image index comes first, then each result's own image.
    Which URL is offered differs by source, from the measurements in
    docs/SEARCH.md §6: an image-index entry offers its **500px CDN copy**, because
    the source image (`properties.url`) is sometimes hotlink-blocked and a broken
    image is worse than a smaller one; a web result offers its **full image**,
    because its preview is always ~200px while ~76% of results have a distinct
    1200–2048px image. Returns ``""`` when a search produced no imagery.
    """
    pool: list[tuple[str, str]] = []
    for image in (search_info.image_results if search_info else None) or []:
        url = clean_image_url(image.thumbnail or image.image)
        if url:
            pool.append((url, image.title))
    for result in search_results:
        url = clean_image_url(result.image or result.thumbnail)
        if url:
            pool.append((url, f"{result.title} — {result.url}"))

    lines: list[str] = []
    seen: set[str] = set()
    for url, label in pool:
        if url in seen or _is_junk_image(url):
            continue
        seen.add(url)
        lines.append(f"{len(lines) + 1}. {url}  ({label})")
        if len(lines) >= limit:
            break
    if not lines:
        return ""

    return (
        "\n\n**Images you may use** (you have not seen them):\n"
        + "\n".join(lines)
        + "\n\nPlace at most two of these where they illustrate the point, as "
        "`![caption](URL)`. The caption must be the candidate's title or a short "
        "neutral label — **never a description of what the image shows, because "
        "you cannot see it**. Use only the URLs above, verbatim: never join, "
        "rebuild or guess an image URL. Do not collect images at the end."
    )


def _search_results_block(results: list[SearchResult]) -> str:
    """The search section of the prompt.

    An instruction telling the model "these were fetched moments ago, do not
    search again" was tried here and **removed after measurement**: with it in
    place a live briefing still ran the same query twice from the tool loop
    (`experiments/conversation_recall/`, round 2), and without it the same task
    also ran two. It changed nothing, so it is not carried as prompt weight. The
    duplicate search is real and still open; the remaining candidate is a
    turn-scoped cache, not another sentence.
    """
    text = "\n".join(_format_search_result(r) for r in results)
    return f"\n\n**Search Results:**\n{text}"


def _citations_from_search(
    search_results: list[SearchResult], extraction: "ExtractionResult | None"
) -> list[str]:
    """The pages a search turn actually used, for the sources footer.

    Prefers the URLs the extraction drew facts from (`source_urls` on the
    extracted slots) over every result, so the sources match the answer rather
    than the whole result set. Falls back to the result URLs when the extraction
    drew no facts — the answer still rested on them. URLs are normalised (so
    near-duplicates collapse) and order-preserving.
    """
    used: list[str] = []
    for slot in (extraction.slots if extraction else []):
        used.extend(getattr(slot, "source_urls", None) or [])
    if not used:
        used = [r.url for r in search_results if r.url]

    seen: set[str] = set()
    out: list[str] = []
    for url in used:
        norm = normalize_url(url)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _finalize_event(answer: str, reasoning_trace: str | None = None) -> str:
    """A `finalize` SSE frame. Kept in one place so the wire shape cannot drift."""
    return (
        "data: "
        + json.dumps(
            {
                "type": "finalize",
                "answer": answer,
                "reasoning_trace": reasoning_trace,
            }
        )
        + "\n\n"
    )


def _meta_event_from_response(session_id: str | None, response: "ChatResponse"):
    """A `meta` SSE event carrying a ChatResponse's full transparency payload.

    Used by the early-return branches (scheduled task, correction) that produce a
    ChatResponse via a non-streaming handler: without this they returned after
    `finalize` and never emitted `meta`, so a stream consumer got no summaries,
    search_info, confidence, or citations for those turns. Imports lazily to avoid
    the orchestrator<->streaming circular import.
    """
    from assistant.backend.pipeline.streaming import MetaEvent

    return MetaEvent(
        session_id=session_id,
        task_type=response.task_type,
        extraction_summary=response.extraction_summary,
        search_extraction_summary=response.search_extraction_summary,
        search_info=response.search_info,
        confidence=response.confidence,
        confidence_basis=response.confidence_basis,
        citations=response.citations,
        memory_context=response.memory_context,
        prompt_tokens=response.prompt_tokens,
        context_window=response.context_window,
        conversation_summary=response.conversation_summary,
        conversation_summary_stale=response.conversation_summary_stale,
        conversation_summary_turn_count=response.conversation_summary_turn_count,
        conversation_summary_total_turns=response.conversation_summary_total_turns,
        generation_failed=response.generation_failed,
    )


async def _fetch_url_body(url: str) -> str | None:
    """Fetch a URL and return stripped plain text. Returns None on failure.

    Delegates to the shared `_fetch_page`, so search enrichment gets the same
    robots.txt check and per-hop SSRF check as the `fetch_url` tool -- this path
    used to fetch with `follow_redirects=True` and no robots check, a second,
    weaker implementation of "fetch a page".
    """
    from assistant.backend.pipeline.tools import _fetch_page

    text, _raw, error = await _fetch_page(url)
    if error:
        logger.warning("Failed to fetch %s: %s", url[:80], error)
        return None
    if not text.strip():
        return None
    return text[:8000]


class ChatRequest(BaseModel):
    user_id: int
    message: str
    session_id: str | None = None  # if None, generate one
    # Client-generated id for live stage progress (see /chat/status/{turn_id}).
    turn_id: str | None = None
    # Optional attached files from file upload UI
    attached_files: list[dict] = []
    # Transient base64 images for this user turn (qwen4 vision); never persisted.
    images: list[str] = []
    # User consent for sensitive search queries (Brave)
    search_consent: bool = False
    # Explicit user "Max" toggle (UI) — escalate generation to MAX_MODEL.
    max_intelligence: bool = False
    # Scheduled-task mode: a standing task always checks for new information, so
    # search is forced and the router's storage-style veto must not suppress it.
    force_search: bool = False
    # Scheduled-task mode: the directive delivered as the user turn (the task's
    # script plus the ALERT contract), while `message` (the script) drives routing
    # and retrieval. None for ordinary turns.
    user_turn_override: str | None = None


class ChatResponse(BaseModel):
    response: str
    session_id: str
    task_type: str  # "functional" | "introspective"
    memory_context: str  # for --trace mode
    extraction_summary: dict | None = None  # conversation extraction (async, may be None)
    search_extraction_summary: dict | None = None  # search extraction (sync, available immediately)
    citations: list[str] = []  # source URLs for the response
    search_info: SearchInfo | None = None  # which backend + query + results (for UI transparency)
    confidence: float = 0.0  # 0-1 answer confidence (memory-grounded)
    confidence_basis: str = "none"  # "memory" | "search" | "none"
    # The tool loop's peak prompt and the window it ran in -- the turn's real
    # context cost. `context_stats` logs only the initial system prompt, so this
    # is the number that shows a file filling the window.
    prompt_tokens: int = 0
    context_window: int = 0
    # This conversation's stored summary, if it has one -- transparency, so the
    # UI can show what the agent compressed about the thread. Not part of the
    # prompt.
    conversation_summary: str = ""
    # Whether episodes exist beyond the summary's stored coverage watermark,
    # plus the covered/total counts so the UI can say what the summary covers.
    conversation_summary_stale: bool = False
    conversation_summary_turn_count: int = 0
    conversation_summary_total_turns: int = 0
    # Which terminal branch the turn ended in — more precisely: did the turn
    # produce an answer at all? True when the generation call raised, and True
    # when it returned no content (the loop then substitutes the "my working
    # context filled up" sentence). Live chat shows the sentence and stops there
    # (the user is present); a caller that *records* a run -- the scheduler --
    # must treat it as a failure rather than filing the sentence as output.
    # Structural on purpose: matching the sentence's words would be a phrasing
    # detector, which AGENTS.md forbids.
    generation_failed: bool = False


class ScheduledTaskGenerationError(RuntimeError):
    """A scheduled task's turn produced no answer.

    Raised by `run_scheduled_task` instead of returning the live-chat sentence, so
    the scheduler's existing failure branch records `failed: …` and raises the
    `task_failure` alert. The trigger is `ChatResponse.generation_failed` — the
    loop's own outcome, set when the generation call raised *or* when the model
    returned no content — never the answer's wording.
    """


def compute_answer_confidence(
    retrieved_frames: list,
    search_info: "SearchInfo | None",
    *,
    min_relevance: float = 0.3,
) -> tuple[float, str]:
    """Memory-grounded confidence (0-1) and its basis ('memory'|'search'|'none').

    Memory answers score on the average confidence of the frames that actually
    cleared the relevance bar; search answers score on source corroboration
    (independent result domains). No model call, no extra latency.
    """
    relevant = [
        rf for rf in retrieved_frames if getattr(rf, "relevance", 0.0) >= min_relevance
    ]
    mem_conf = (
        sum(rf.frame.confidence for rf in relevant) / len(relevant)
        if relevant
        else 0.0
    )

    results = getattr(search_info, "results", None) if search_info else None
    if results:
        hosts = {
            host
            for host in (urlparse(getattr(r, "url", "") or "").hostname for r in results)
            if host
        }
        # One source is a claim; several independent sources are corroboration.
        search_conf = min(0.9, 0.5 + 0.1 * max(0, len(hosts) - 1))
        if search_conf >= mem_conf:
            return round(search_conf, 2), "search"

    if mem_conf > 0:
        return round(mem_conf, 2), "memory"
    return 0.0, "none"


@dataclass
class OrchestratorDeps:
    """Dependencies for the orchestrator. Injected for testability."""

    store: MemoryStore
    retriever: Retriever
    llm_client: OllamaClient
    search_tool: WebSearchTool  # Always present (required feature)


@dataclass
class TurnOpening:
    """What opening a turn establishes: who it is for, and the user's episode.

    Extracted from `_run_turn` (plan: plans/2026-12-13-run-turn-split.md) so the
    body reads as stages. Pure move: same calls, same order, same values.
    """

    session_id: str
    turn_start: float
    episode_log_time: float
    user_episode: object


@dataclass
class Routing:
    """Stage 3's result: what the turn is, and what memory says about it.

    The three members of the group (`route`, retrieval, `needs_action`) run in one
    `asyncio.gather`; their per-member timings travel separately because the
    group's wall time is the max of them, and reporting one clock either side of
    the gather under every member's name would be a lie.
    """

    task_type: object
    classification: object | None
    memory_context: object
    routing_time: float | None
    recall_time: float
    action_kind: str | None
    action_time: float | None
    expects_action: bool


@dataclass
class Learning:
    """Stage 5-6's result: what the turn plans to do, and what it just learned.

    The two members run as concurrent tasks and are awaited in one gather, so the
    pair costs its slowest member. Their timings travel separately for the same
    reason the routing group's do.
    """

    plan: object
    plan_time: float
    extraction_summary: dict
    extraction_time: float


@dataclass
class TurnKind:
    """Which kind of turn this is, once the plan has been settled.

    `is_correction` is a decision, not an action: the correction branch yields
    events and returns, so the loop keeps that exit where `yield` is legal and the
    stage only says which kind it is. The supplied-content rule is applied inside
    the stage (it only ever suppressed a search); the prompt stage re-derives it
    from the extraction summary, so there is nothing to carry.
    """

    is_correction: bool


@dataclass
class ConsentRequired:
    """A search the user must approve before it leaves the machine.

    Modelled as data rather than an inline `yield`/`return` inside the search
    stage: the stage cannot emit events, so it says what to ask and the loop
    emits. The message is built where the sensitivity is, so the wording cannot
    drift away from the record it describes.
    """

    info: object
    message: str


@dataclass
class SearchOutcome:
    """What a search produced, plus the prompt it extended.

    The stage takes the prompt in and returns it extended, rather than returning
    fragments for the caller to append: the appends are interleaved with what the
    search learned (result block, imagery, facts stored, no-results warning), so
    handing back the finished string is the verbatim move. `system_prompt` is a
    str, so this cannot alias the caller's value by accident.
    """

    prompt: str
    results: list
    info: object | None
    citations: list[str]
    extraction_summary: dict
    seconds: float
    consent: ConsentRequired | None = None


@dataclass
class TurnPrompt:
    """The finished prompt and the numbers that describe its fixed cost.

    `tool_schema_chars` starts at zero and is set by the generation stage when
    tools are enabled: the schemas are added by Ollama from `tools`, not from the
    system prompt, so only generation knows their size.
    """

    prompt: str
    messages: list
    messages_dict: list
    history_messages: list
    history_pool: int
    system_prompt_chars: int
    history_chars: int
    tool_schema_chars: int


@dataclass
class PromptParts:
    """The assembled prompt, and the pieces the cap must protect.

    These four travel together across the search call, which is why they are a
    record rather than four locals: assembly produces them, search extends
    `prompt`, and message building needs the other three to fit the cap without
    cutting into a memory frame.
    """

    prompt: str
    prompt_with_memory: str
    plan_instructions: str
    self_context: str


@dataclass
class Generated:
    """What generation produced, including the parts that only arrive as events.

    This replaces eight `nonlocal` closures over the loop's locals. The values are
    filled by parsing the loop's own events (answer, reasoning, tokens, the
    `no_answer` flag) and by the tool loop's search sink, so a mutable record is
    the honest shape: the streaming stage emits as it learns.
    """

    answer: str = ""
    reasoning: str | None = None
    prompt_tokens: int = 0
    context_window: int = 0
    tool_result_chars: int = 0
    tool_results_dropped: int = 0
    tool_schema_chars: int = 0
    generation_failed: bool = False
    ttft: float | None = None
    info: object | None = None


@dataclass
class TurnTimings:
    """Per-member phase costs. Each is None when its phase did not run."""

    routing: float | None = None
    recall: float | None = None
    action: float | None = None
    plan: float | None = None
    extraction: float | None = None
    search: float | None = None
    ttft: float | None = None


@dataclass
class TurnContextCost:
    """The prompt's fixed cost, for the `context_fixed` line."""

    history_turns: int
    history_pool: int
    system_prompt_chars: int
    tool_schema_chars: int
    history_chars: int


@dataclass
class TurnOutcome:
    """What the turn produced, as the finalise stage needs it."""

    answer: str
    reasoning: str | None
    generation_failed: bool
    citations: list[str]
    task_type: object
    memory_context: object
    extraction_summary: dict
    search_extraction_summary: dict
    search_info: object | None
    prompt_tokens: int
    context_window: int
    tool_result_chars: int
    tool_results_dropped: int


SCHEDULED_TASK_ALERT_PREFIX = "ALERT:"


def build_scheduled_task_directive(prompt: str) -> str:
    """Build the user message delivered to the model for a scheduled task.

    The task's instruction must reach the model as an explicit user turn;
    when it is only folded into the system prompt, a small local model
    drifts and regurgitates whatever is loudest in memory context instead
    of doing the task.

    The trailing ALERT contract lets the model flag genuinely important
    findings; the scheduler parses a final ``ALERT: <title>`` line (with an
    optional one-sentence body) into a high-visibility alert for the user.
    """
    return (
        "You are executing one of the user's standing scheduled tasks.\n\n"
        f"Task: {prompt}\n\n"
        "Complete the task now: use the search results and memory state above, "
        "check for the latest information, and deliver a concrete, useful report "
        "to the user. Do not restate old memories as if they were new findings.\n\n"
        "If something in your findings is important enough that the user should "
        f"see it right away, end your report with a line starting with "
        f"'{SCHEDULED_TASK_ALERT_PREFIX}' followed by a short title, then a "
        "one-sentence reason on the next line. Otherwise end normally."
    )


class Orchestrator:
    """Runs the full cognitive loop for a chat turn.

    Flow:
    1. Get/create session_id
    2. Log user episode (conversation)
    3. Classify task type + search intent (router, single LLM pass when needed)
    4. Retrieve memory context (frames/slots/episodes)
    5. Reason: assess memory sufficiency and decide action (reasoner);
       router's wants_search judgment vetoes search for storage-style turns
    5b. Handle correction intent: extract + validate + apply
    6. Extract user-stated facts from the turn and store them (utility model)
    7. Build system prompt with memory context + just-stored facts
    7b. Execute search if still needed; store search facts (deduped vs step 6)
    8. Call LLM; log assistant episode
    9. Return response with extraction summary so learning is visible
    """

    def __init__(self, deps: OrchestratorDeps):
        self.store = deps.store
        self.retriever = deps.retriever
        self.llm_client = deps.llm_client
        self.search_tool = deps.search_tool

    def embed_fn(self) -> Callable[[str | list[str]], Awaitable[list[float] | list[list[float]]]]:
        """Embedding callable for canonical frame resolution and consolidation.

        Returns a callable that accepts a string or list of strings.
        The underlying OllamaClient.embed handles both single and batch inputs.
        """
        async def get_embedding(text: str | list[str]) -> list[float] | list[list[float]]:
            resp = await self.llm_client.embed(text)
            # For single string, resp is EmbeddingResponse with .embedding
            # For list, resp is list[EmbeddingResponse]
            if isinstance(text, list):
                return [r.embedding for r in resp]
            return resp.embedding
        return get_embedding

    async def _detect_math_intent(self, query: str) -> bool:
        """Detect if query needs mathematical computation."""
        math_keywords = {
            "calculate", "compute", "solve", "derive", "integrate", "differentiate",
            "npv", "irr", "roi", "payback", "amortize", "compound", "present value",
            "future value", "annuity", "bond", "yield", "volatility", "sharpe",
            "regression", "correlation", "covariance", "mean", "median", "std",
            "standard deviation", "variance", "percentile", "quantile", "hypothesis",
            "t-test", "chi-square", "anova", "monte carlo", "simulate", "bootstrap",
            "optimize", "minimize", "maximize", "linear programming", "constraint",
            "derivative", "integral", "limit", "series", "taylor", "fourier",
            "matrix", "eigenvalue", "determinant", "inverse", "decomposition",
            "dimensional analysis", "unit conversion", "significant figures"
        }
        q_lower = query.lower()
        return any(kw in q_lower for kw in math_keywords)

    async def _log_episode(
        self,
        user_id: int,
        session_id: str,
        role: str,
        content: str,
        frame_ids: list[int] | None = None,
        reasoning_trace: str | None = None,
        search_info: str | None = None,
    ):
        """Persist a conversation turn and index it for semantic recall.

        Embedding is best-effort: a failed vector write never breaks the chat
        path — the twice-daily consolidation tops up missing embeddings.
        """
        episode = await self.store.create_episode(
            user_id=user_id,
            session_id=session_id,
            role=role,
            content=content,
            frame_ids=frame_ids or [],
            reasoning_trace=reasoning_trace,
            search_info=search_info,
        )
        try:
            embedding = await self.embed_fn()(
                f"{role}: {content[:4000]}"
            )
            await self.store.store_episode_embedding(
                episode.id, embedding, settings.embedding_model
            )
        except Exception as exc:
            logger.warning("Episode embedding deferred (id=%s): %s", episode.id, exc)
        return episode

    async def _run_correction(
        self,
        request: ChatRequest,
        session_id: str,
        user_episode_id: int,
        memory_context,
        progress: "Callable[[str, str], Awaitable[None]] | None" = None,
    ) -> ChatResponse:
        """Extract, validate, and apply a correction — the whole CORRECT branch.

        Shared by ``chat()`` and ``chat_stream()``. The streaming path used to
        call ``chat()`` for this branch, which re-logged the user episode and
        re-ran routing/extraction: the turn appeared twice in history and two
        redundant LLM calls were paid before the answer. The caller has already
        done steps 1-4, so this takes the resolved session id, episode id, and
        memory context rather than resolving them again.
        """
        from assistant.backend.pipeline.extractor import (
            apply_correction,
            extract_correction,
            validate_correction,
        )

        await self._report(progress, "correcting", "updating what I know")
        correction_start = time.monotonic()
        correction = await extract_correction(request.message, self.llm_client)
        correction_summary: dict = {}

        if (
            correction
            and correction.frame_name
            and correction.slot_key
            and correction.new_value is not None
        ):
            # Route before the current-value read and validation: the subject
            # decides the frame, so a rename must be checked against the identity
            # frame it will actually be written to.
            from assistant.backend.pipeline.extractor import route_correction

            correction = route_correction(correction)
            frame = await self.store.get_frame_by_name(correction.frame_name)
            current_slot = (
                await self.store.get_slot(frame.id, correction.slot_key) if frame else None
            )
            current_value = current_slot.value if current_slot else None

            validation = await validate_correction(
                correction=correction,
                current_value=current_value,
                store=self.store,
                search_tool=self.search_tool,
                llm_client=self.llm_client,
            )

            if validation.contradicted:
                logger.info(
                    "Correction contradicted by third party: frame=%s slot=%s "
                    "current=%s attempted=%s",
                    correction.frame_name,
                    correction.slot_key,
                    current_value,
                    correction.new_value,
                )
                # No alert. The presence rule: an alert is warranted when the
                # agent learned something and the user was **not there to hear
                # it**. This happened in the user's own conversation, and
                # `_acknowledge_correction` below already says it in the reply.
                # The alert was a third copy of something on screen, and it was
                # unclearable: there is nothing to answer in a notice about
                # something that already happened. (Measured before removal: of
                # 111 alert rows, 103 were this class of noise.)
                response_text = await self._acknowledge_correction(
                    correction.frame_name,
                    correction.slot_key,
                    correction.new_value,
                    contradicted=True,
                    current_value=current_value,
                )
            else:
                correction_summary = await apply_correction(
                    correction,
                    self.store,
                    source_episode_id=user_episode_id,
                    embed_fn=self.llm_client.embed_one,
                    embedding_model=self.llm_client.embedding_model,
                )
                logger.info(
                    "Correction applied: frame=%s slot=%s value=%s "
                    "corroborated=%s",
                    correction_summary.get("frame_name"),
                    correction_summary.get("slot_key"),
                    correction_summary.get("new_value"),
                    validation.corroborated,
                )
                # No alert for an applied correction, for the same reason as the
                # contradicted branch above: it happened in this conversation and
                # `_acknowledge_correction` says so in the reply. See that branch
                # for the measured rationale.
                response_text = await self._acknowledge_correction(
                    correction.frame_name,
                    correction.slot_key,
                    correction.new_value,
                    contradicted=False,
                    current_value=None,
                )
        else:
            logger.info("Correction could not be parsed — generating natural response")
            # Provide a system prompt so the model doesn't hallucinate
            system = ChatMessage(
                role="system",
                content=(
                    "You are a helpful cognitive assistant. The user sent a message "
                    "that looked like a correction but couldn't be parsed. Respond "
                    "naturally and ask for clarification if needed."
                ),
            )
            natural_response = await self.llm_client.chat(
                [system, ChatMessage(role="user", content=request.message)],
                model=self.llm_client.chat_model,
                temperature=0.7,
                think=True,
            )
            response_text = natural_response.content

        await self._log_episode(
            request.user_id,
            session_id,
            role="assistant",
            content=response_text,
        )

        correction_time = time.monotonic() - correction_start
        logger.debug("Correction pipeline: %.3fs", correction_time)

        return ChatResponse(
            response=response_text,
            session_id=session_id,
            task_type="correction",
            memory_context=memory_context.formatted,
            extraction_summary=None,
            search_extraction_summary=None,
            citations=[],
            search_info=None,
        )

    async def _acknowledge_correction(
        self,
        frame_name: str,
        slot_key: str,
        new_value: str,
        contradicted: bool,
        current_value: str | None,
    ) -> str:
        """Generate a natural correction acknowledgment via the model."""
        if contradicted:
            prompt = (
                "The user corrected a stored fact but third-party evidence "
                f"contradicts the new value.\n"
                f"Frame: {frame_name}\nSlot: {slot_key}\n"
                f"User's claimed value: {new_value}\n"
                f"Current stored value (confirmed by sources): {current_value}\n"
                f"Generate a brief, honest response that:\n"
                f"1. Acknowledges the user's correction attempt\n"
                f"2. Explains that sources suggest the current value is still accurate\n"
                f"3. Notes the correction has been flagged for review\n"
                f"Keep it to 1-2 sentences. Do not use a template like 'Got it — I've updated...'."
            )
        else:
            prompt = (
                f"The user corrected a stored fact and it has been accepted.\n"
                f"Frame: {frame_name}\nSlot: {slot_key}\n"
                f"New value: {new_value}\n"
                f"Generate a brief, natural acknowledgment. "
                f"Keep it to 1 sentence. Do not use a template like 'Got it — I've updated...'."
            )
        messages = [ChatMessage(role="user", content=prompt)]
        resp = await self.llm_client.chat(
            messages,
            model=self.llm_client.chat_model,
            temperature=0.6,
            think=False,
        )
        return resp.content or f"Updated {frame_name}.{slot_key} to '{new_value}'."

    @staticmethod
    async def _report(
        progress: "Callable[[str, str], Awaitable[None]] | None",
        stage: str,
        detail: str,
    ) -> None:
        """Notify a live stage listener; never let progress break the turn."""
        if progress is None:
            return
        try:
            await progress(stage, detail)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("progress callback failed: %s", e)

    async def _select_generation(
        self,
        request: ChatRequest,
        plan: Plan,
    ) -> tuple[str | None, bool]:
        """Pick the generation model and thinking flag for a chat turn.

        Escalation tiers (Phase 6 M6):
        - Base: the configured default (tool loop runs on tools_model, plain
          generation on chat_model) with thinking per plan/default.
        - Max: plan.max_intelligence (auto by the reasoner) or the user's
          explicit "Max" toggle routes the whole generation phase to
          MAX_MODEL with thinking on — when that model is configured and
          supports thinking (and tools, when the tool loop is active).

        Returns (model, think); model=None means "use the role default".
        """
        escalated = request.max_intelligence or plan.max_intelligence
        max_model = self.llm_client.max_model
        use_max = bool(max_model) and escalated
        if use_max:
            supports = await self.llm_client.supports_thinking(max_model)
            if settings.tools_enabled:
                supports = supports and await self.llm_client.supports_tools(max_model)
            if not supports:
                logger.info(
                    "max_model=%s lacks thinking/tools capability; falling back to chat model",
                    max_model,
                )
                use_max = False
        if use_max:
            # Log the escalation and its source. Before this, the logs showed
            # only the model name inside the tool loop, so a slow 27B turn could
            # not be traced to a user toggle versus the reasoner's auto path —
            # which is what made the inverted trigger hard to see.
            logger.info(
                "Generation escalated to max model %s (source=%s)",
                max_model,
                "user-toggle" if request.max_intelligence else "reasoner-auto",
            )
            return max_model, True

        probe = self.llm_client.chat_model
        supports_thinking = await self.llm_client.supports_thinking(probe)
        think = False
        if plan.think and supports_thinking:
            think = True
        elif settings.chat_think_default and supports_thinking:
            think = True
        return None, think

    async def _get_self_context(self) -> str:
        """The agent's own identity facts, for grounding every response.

        Reads the identity frame's slots (name, working agreements, traits).
        Cheap deterministic DB reads — no LLM involved.
        """
        from assistant.backend.pipeline.extractor import IDENTITY_FRAME

        try:
            frame = await self.store.get_frame_by_name(IDENTITY_FRAME)
        except Exception:
            return ""
        if not frame:
            return ""
        slots = await self.store.get_slots_for_frame(frame.id)
        lines = [
            f"- {s.key}: {s.value}"
            for s in sorted(slots, key=lambda s: s.key)
            if s.value
        ]
        return "\n".join(lines)

    @staticmethod
    def _memory_char_budget(
        task_type: str, plan_instructions: str, self_context: str
    ) -> int:
        """Chars the memory section may occupy in the system prompt.

        The flat `system_prompt[:max_system_prompt_chars]` cut further down is a
        backstop only. Memory is appended last, so that cut lands mid-frame: the
        frame keeps its "### name" header and so reads as present while the facts
        in its tail are gone. Fitting memory to the space left after the persona
        and plan prefix drops whole frames, least relevant first, instead.

        system_prompt_overhead measures that prefix rather than reserving a
        guessed number of chars, because the prefix grows with the plan and with
        the agent's self context.
        """
        return max(
            0,
            settings.max_system_prompt_chars
            - system_prompt_overhead(task_type, plan_instructions, self_context),
        )

    @staticmethod
    def _log_turn_timings(
        turn_start: float,
        *,
        episode_ms: float | None = None,
        routing_ms: float | None = None,
        recall_ms: float | None = None,
        action_ms: float | None = None,
        plan_ms: float | None = None,
        extraction_ms: float | None = None,
        search_ms: float | None = None,
        correction_ms: float | None = None,
        ttft_ms: float | None = None,
    ) -> None:
        """Log one greppable line of per-turn phase timings.

        The numbers were always computed but only at DEBUG, which no deployment
        runs, so latency work had no data to stand on. One structured line per
        turn makes it possible to ask "what is slow" instead of guessing.

        Each phase is logged as its own duration. The phases run in two
        concurrent groups -- routing‖recall‖action, then plan‖extraction -- so a
        group's wall time is the `max` of its members and is not logged again
        under the other member's name. A phase that did not run is omitted
        (`None`) rather than reported as a number: `routing_ms` is absent on a
        `skip_route` turn, where the router is never called.

        `action_ms` is the action judgement (`decision.needs_action`), the third
        member of the routing group. It had no field for a long time, so the claim
        that it adds no serial latency had no number behind it: a decision model
        that grew slower than both other members was invisible, and the group's
        wall time could only be derived as `max(routing, recall)` while the member
        that might have set it went unmeasured.

        `ttft_ms` is the one that reflects what a user perceives, but on the
        default configuration it does not yet buy what it implies: with
        `TOOLS_ENABLED=true` every turn goes through `stream_tool_loop`, which
        emits one whole-answer `FinalizeEvent`, so `ttft_ms` ≈ `turn_total_ms`
        rather than the pre-generation span. Measured on the 2026-11-09 prod
        window: `ttft_ms ≈ turn_total_ms` on **71/71** turns (p50 303 s vs 305 s).
        The "arrives early" reading holds only for the no-tools branch, which is
        unreachable in that configuration — see `assistant/AGENTS.md`
        §"Known characteristic: the answer arrives whole".

        What that means for reading this line: routing, recall, plan and
        extraction are still the phases worth watching, because they are the part
        of the wait that could be removed without streaming, and `ttft_ms` will
        start to differ from `turn_total_ms` only once the loop streams deltas.
        """
        parts = [
            f"turn_total_ms={(time.monotonic() - turn_start) * 1000:.0f}",
        ]
        for label, value in (
            ("episode_ms", episode_ms),
            ("routing_ms", routing_ms),
            ("recall_ms", recall_ms),
            ("action_ms", action_ms),
            ("plan_ms", plan_ms),
            ("extraction_ms", extraction_ms),
            ("correction_ms", correction_ms),
            ("search_ms", search_ms),
            ("ttft_ms", ttft_ms),
        ):
            if value is not None:
                parts.append(f"{label}={value * 1000:.0f}")
        logger.info("turn_timings: " + " ".join(parts))

    async def _assemble_prompt(
        self,
        plan: Plan,
        memory_context: MemoryContext,
        task_type: str,
    ) -> tuple[str, str, str]:
        """Render the system prompt, returning it and the inputs used to build it.

        Returns `(prompt_with_memory, plan_instructions, self_context)`. The last
        two are needed verbatim by `_fit_prompt_to_cap` later, once the appends
        are known -- measuring the appends against a re-derived prefix would
        reintroduce the accounting gap that let a frame get cut mid-way.

        This exists so the three prompt-building paths -- chat, scheduled and
        streaming -- cannot drift apart. They were near-identical copies that had
        already drifted once: one passed a hardcoded "functional" where the others
        passed the real task type, so the memory budget and the prompt's own task
        guidance could describe different turns. Copy-pasted sizing arithmetic is
        exactly where a silent, user-visible bug hides.
        """
        plan_instructions = format_plan_for_prompt(plan)
        self_context = await self._get_self_context()
        kept: list = []
        rendered_memory = format_memory_context(
            memory_context,
            self._memory_char_budget(task_type, plan_instructions, self_context),
            kept_frames=kept,
        )
        # B-54: what the trace reports and what the footer counts must be the
        # memory the model was actually shown, not the candidate set the retriever
        # returned. Budgeting drops whole frames; write the surviving ones back.
        memory_context.formatted = rendered_memory
        memory_context.retrieved_frames = kept
        system_prompt = build_system_prompt(
            memory_context=rendered_memory,
            task_type=task_type,
            planinstructions=plan_instructions,
            self_context=self_context,
        )
        return system_prompt, plan_instructions, self_context

    @staticmethod
    def _bounded_history(turns: list) -> list[ChatMessage]:
        """The most recent turns whose total size fits the history budget.

        History is bounded by turn count (`verbatim_history_turns`) but not by
        size, so a single huge prior turn -- a paste, a long answer -- was re-sent
        in full on every later turn and could exceed the window by itself. Keep
        the most recent turns within `history_char_limit`; if the newest alone
        exceeds it, truncate it with a marker rather than dropping it.
        """
        budget = history_char_limit()
        selected: list[ChatMessage] = []
        used = 0
        for ep in reversed(turns):
            content = ep.content or ""
            if selected and used + len(content) > budget:
                break
            if not selected and len(content) > budget:
                marker = "\n\n[earlier turn truncated to fit the context window]"
                content = content[: max(0, budget - len(marker))] + marker
            selected.append(ChatMessage(role=ep.role, content=content))
            used += len(content)
        selected.reverse()
        return selected

    async def _conversation_summary(self, session_id: str | None, user_id: int) -> str:
        """This session's stored conversation summary prose, or "".

        Transparency, not context: it rides the turn's `meta` so the UI can show
        what the agent compressed about the thread, and is never added to the
        prompt. Owner-scoped. Best-effort -- a missing frame is "not summarized".
        """
        meta = await self._conversation_summary_meta(session_id, user_id)
        return meta.get("conversation_summary", "")

    async def _conversation_summary_meta(
        self, session_id: str | None, user_id: int
    ) -> dict:
        """Summary prose plus honest coverage/stale state for the turn meta."""
        if not session_id:
            return {}
        try:
            slots = await self.store.get_conversation_summary_slots(session_id, user_id)
            if not slots:
                return {}
            summary = slots.get("summary") or ""
            if not summary:
                return {}
            try:
                watermark = int(slots.get("summarized_through_episode_id", ""))
            except (TypeError, ValueError):
                watermark = None
            total, unsummarized = await self.store.get_session_episode_counts(
                session_id,
                user_id=user_id,
                after_episode_id=watermark if watermark is not None else 0,
            )
            try:
                covered = int(slots.get("turn_count", "0"))
            except (TypeError, ValueError):
                covered = 0
            return {
                "conversation_summary": summary,
                "conversation_summary_stale": unsummarized > 0,
                "conversation_summary_turn_count": covered,
                "conversation_summary_total_turns": total,
            }
        except Exception as exc:
            logger.debug("Could not read the conversation summary: %s", exc)
            return {}

    async def _render_supplied_content(
        self, system_prompt: str, extraction_summary: dict
    ) -> str:
        """Append content the user supplied this turn, in full, in order.

        Retrieval and extraction run concurrently, so a frame written *during* this
        turn is never among the frames retrieval returns. Without this the model
        holds the user's list in memory and still has nothing to answer from.

        Measured on the Plan A live test (2026-09-30): the 7-URL paste registered
        as frame 4546 and `context_stats` reported the 10 frames retrieval found --
        4546 was not one of them. The answer was then built from search results
        about the links, which is the exact failure Plan A exists to fix.

        Injected whole, for the same reason a file frame renders a content hint
        rather than a preview: a transform request (rank, sort, summarise, compare)
        operates on the sequence, and a truncated view would silently change the
        answer rather than merely shorten it.
        """
        supplied = extraction_summary.get("user_content")
        if not supplied:
            return system_prompt
        frame_id = supplied.get("frame_id")
        if not frame_id:
            return system_prompt

        frame = await self.store.get_frame(frame_id)
        if frame is None:
            return system_prompt
        slots = await self.store.get_slots_for_frame(frame.id)
        content_slot = next((s for s in slots if s.key == CONTENT_SLOT_KEY), None)
        if content_slot is None or not (content_slot.value or "").strip():
            return system_prompt

        item_count = supplied.get("item_count")
        item_note = f" ({item_count} items)" if item_count else ""
        return (
            system_prompt
            + f"\n\n**Content the user supplied this turn{item_note}:**\n"
            + content_slot.value
            + "\nThis content is the subject of the request. Work from it directly "
            "— if the user asked you to rank, sort, summarise, or compare, do that "
            "to THIS content, in the order given. Use search only to add context, "
            "never to replace it."
        )

    def _fit_prompt_to_cap(
        self,
        prompt_with_memory: str,
        final_prompt: str,
        memory_context: MemoryContext,
        task_type: str,
        plan_instructions: str,
        self_context: str,
    ) -> tuple[str, bool]:
        """Re-render memory so the *finished* prompt fits, not just the prefix.

        `_memory_char_budget` can only see `build_system_prompt`'s own overhead.
        Everything appended after the memory section -- stored facts, a computed
        result, search results -- lands outside that budget, so the prompt
        overran the cap and the flat character cut fired. Because memory is
        rendered near the end, that cut sliced through a frame: the frame kept its
        "### name" header and so read as present to the model while the facts in
        its tail were gone. The user saw an answer stop mid-sentence.

        The suffix is the exact set of chars the appends added, so memory gives up
        precisely that much and whole frames are dropped instead. No guessed
        reserve, and it stays correct as the persona, plan and self context grow.

        `prompt_with_memory` is the prompt as `build_system_prompt` returned it and
        `final_prompt` is that plus the appends, so the suffix is the difference.
        """
        cap = settings.max_system_prompt_chars
        if len(final_prompt) <= cap:
            return final_prompt, False

        suffix = final_prompt[len(prompt_with_memory) :]
        budget = max(
            0,
            cap
            - system_prompt_overhead(task_type, plan_instructions, self_context)
            - len(suffix),
        )
        kept: list = []
        refitted_memory = format_memory_context(
            memory_context, budget, kept_frames=kept
        )
        # B-54: the refit may drop more frames than the initial budget did; the
        # trace and the footer count what is left after it, not before.
        memory_context.formatted = refitted_memory
        memory_context.retrieved_frames = kept
        rebuilt = (
            build_system_prompt(
                memory_context=refitted_memory,
                task_type=task_type,
                planinstructions=plan_instructions,
                self_context=self_context,
            )
            + suffix
        )
        if len(rebuilt) > cap:
            # Only reachable when the appends alone exceed the cap. Genuinely a
            # last resort, and the cut lands in the appended tail rather than in
            # a frame.
            logger.warning(
                "System prompt truncated from %d to %d chars: post-memory content "
                "alone exceeds the cap",
                len(rebuilt),
                cap,
            )
            return rebuilt[:cap] + "\n\n[... truncated ...]", True
        logger.info(
            "Refitted memory section by %d chars to fit the prompt cap "
            "(appended %d chars after memory)",
            len(final_prompt) - len(rebuilt),
            len(suffix),
        )
        return rebuilt, False

    async def _remember_computation(self, computation_result: str) -> None:
        """Store a `compute` result as a memory slot, best-effort.

        Shared by chat() and chat_stream(). The streaming path used to build the
        same "Computed Result" prompt and then drop the value, so a fact the user
        had just been given vanished at the end of the turn while the
        non-streaming path kept it.
        """
        from assistant.backend.pipeline.extractor import (
            ExtractedSlot,
            ExtractionResult,
            apply_extraction,
        )

        try:
            extraction = ExtractionResult(
                slots=[
                    ExtractedSlot(
                        frame_name=f"computation_{uuid.uuid4().hex[:8]}",
                        key="result",
                        value=computation_result[:5000],  # Truncate if too long
                        confidence=0.9,
                        source_type="computation",
                    )
                ],
                associations=[],
            )
            await apply_extraction(
                extraction,
                self.store,
                source_type="computation",
                source_reliability=0.9,
            )
            logger.info("Stored computation result in memory")
        except Exception as e:
            logger.warning("Failed to store computation result: %s", e)

    def _append_response_footers(
        self,
        answer: str,
        citations: list[str],
        task_type_value: str,
        retrieved_frame_count: int,
    ) -> str:
        """Append the sources list and the "answered from memory" marker.

        Shared by chat() and chat_stream(). The streaming path is the one the
        frontend actually uses, and it never grew either footer: search answers
        arrived with no citations and introspective answers without the memory
        provenance the non-streaming path had shown all along.

        The empty-answer substitution below is the other place the fallback
        sentence is written. `_run_turn` records the emptiness *before* calling
        this (it is that turn's no-answer outcome), so the sentence never reaches
        a scheduled run as output — and this helper stays a pure string
        transform.
        """
        response_text = answer
        if not response_text:
            response_text = EMPTY_GENERATION_FALLBACK
            logger.warning("Empty LLM response")
        # Sources only for informational/search tasks, never for a chat reply
        # that merely happened to run a search.
        if citations and task_type_value == "search":
            unique_citations = list(dict.fromkeys(citations))
            response_text += "\n\n**Sources:**\n" + "\n".join(
                f"- {url}" for url in unique_citations
            )
        # Memory source indicator: show for introspective/recall when frames were
        # retrieved.
        if task_type_value == "introspective" and retrieved_frame_count:
            fact_word = "facts" if retrieved_frame_count != 1 else "fact"
            response_text += (
                f"\n\n<small>_(Answered from memory"
                f" · {retrieved_frame_count} {fact_word} retrieved)_</small>"
            )
        return response_text

    async def _create_learning_alerts(
        self,
        user_id: int,
        extraction_summary: dict,
        search_extraction_summary: dict,
    ) -> None:
        """No-op. Facts learned mid-conversation are not alerts.

        The presence rule (see assistant/AGENTS.md):

            An alert is warranted when the agent learned something and the user was
            not there to hear it.

        This method did the opposite. It raised bell notifications for a conflict
        auto-resolved during the turn, or for facts a search had just stored — both
        of which happened while the user was watching, in the conversation they were
        having. "New facts learned from search" is not news to the person who just
        asked for the search.

        Nothing is lost by removing it. The information was already on screen twice
        over: the response carries `extraction_summary` and
        `search_extraction_summary`, and Message.tsx renders them as "What I learned"
        and "Found from search", itemised per slot with a conflict flag. The bell
        entry was a third copy of something the user could already read.

        Kept as a named method rather than deleting the call sites, so the two
        orchestrator paths stay symmetrical and the reasoning lives where the
        behaviour used to be. Measured on the live brain before this: of 111 alert
        rows, 103 were this class of noise and 8 were real.
        """
        return


    async def chat(
        self,
        request: ChatRequest,
        progress: "Callable[[str, str], Awaitable[None]] | None" = None,
        skip_route: bool = False,
    ) -> ChatResponse:
        """Run the full cognitive loop for a chat turn (non-streaming).

        An adapter over ``_run_turn``, the single implementation of the loop: it
        drains the same SSE events the UI receives and rebuilds a ``ChatResponse``
        from the terminal ``finalize`` and ``meta`` events. This method used to be
        a second, ~600-line copy of the loop that drifted from the streaming path
        six times (see ``test_stream_parity.py``); the copy is gone, so there is
        one loop to change.

        progress: optional async callback (stage, detail) for live UI status.
        skip_route: when True, skip the task-type router and treat the message as
        functional. Used by internal callers (e.g. scheduled-task management
        responses) that already know the intent.
        """
        answer = ""
        meta: dict = {}
        async for frame in self._run_turn(request, progress, skip_route):
            if not frame.startswith("data: "):
                continue
            try:
                event = json.loads(frame[len("data: "):].strip())
            except (json.JSONDecodeError, ValueError):
                continue
            event_type = event.get("type")
            if event_type == "finalize":
                answer = event.get("answer", answer)
            elif event_type == "meta":
                meta = event

        return ChatResponse(
            response=answer,
            session_id=meta.get("session_id") or request.session_id or "",
            task_type=meta.get("task_type") or "functional",
            memory_context=meta.get("memory_context") or "",
            extraction_summary=meta.get("extraction_summary"),
            search_extraction_summary=meta.get("search_extraction_summary"),
            citations=meta.get("citations") or [],
            search_info=meta.get("search_info"),
            confidence=meta.get("confidence") or 0.0,
            confidence_basis=meta.get("confidence_basis") or "none",
            prompt_tokens=meta.get("prompt_tokens") or 0,
            context_window=meta.get("context_window") or 0,
            conversation_summary=meta.get("conversation_summary") or "",
            conversation_summary_stale=bool(meta.get("conversation_summary_stale")),
            conversation_summary_turn_count=int(
                meta.get("conversation_summary_turn_count") or 0
            ),
            conversation_summary_total_turns=int(
                meta.get("conversation_summary_total_turns") or 0
            ),
            generation_failed=bool(meta.get("generation_failed")),
        )

    async def _handle_scheduled_task(
        self, request: ChatRequest, session_id: str
    ) -> ChatResponse:
        """Handle scheduled task requests: create, list, delete, pause, run-now.

        All responses are generated by the model — no hardcoded response strings.
        """
        from assistant.backend.pipeline.extractor import extract_scheduled_task_fields

        try:
            fields = await extract_scheduled_task_fields(request.message, self.llm_client)
        except Exception as e:
            logger.error("Failed to extract scheduled task fields: %s", e)
            request.message = (
                "I couldn't understand the task details. Try phrasing it like: "
                "'set up a daily briefing on AI news at 9am' or "
                "'list my scheduled tasks'."
            )
            return await self.chat(request, skip_route=True)

        intent = fields.get("intent", "create")
        task_name = fields.get("task_name") or fields.get("name", "")

        if intent == "run_now":
            if task_name:
                tasks = await self.store.get_scheduled_tasks(
                    owner_user_id=request.user_id
                )
                for t in tasks:
                    if t["name"] == task_name:
                        # A generation failure ends the run, not the conversation:
                        # the user is here asking for it, so they get the same
                        # sentence live chat shows and no alert. It is recorded as
                        # failed, though — storing the sentence as the output is
                        # the incident, and leaving the previous summary would show
                        # an older successful run for one that just failed.
                        failure: str | None = None
                        try:
                            result = await self.run_scheduled_task(
                                t["prompt"],
                                request.user_id,
                                t["name"],
                                use_max=bool(t.get("use_max", 0)),
                            )
                        except ScheduledTaskGenerationError as exc:
                            failure = f"failed: {exc}"
                            result = _GENERATION_FAILURE_MESSAGE
                        now_str = datetime.now(UTC).isoformat()
                        summary = failure or (result[:2000] if result else "")
                        await self.store.update_scheduled_task_run(
                            frame_id=t["id"],
                            last_run=now_str,
                            last_result_summary=summary,
                        )
                        # Echo the resolved session id (the same value used for
                        # the whole turn), not a fresh uuid. The frontend keys
                        # conversation state on the returned session_id, so
                        # minting a new one made the next message start an empty
                        # conversation -- the user asked "run my briefing now"
                        # and silently lost their thread.
                        return ChatResponse(
                            response=result,
                            session_id=session_id,
                            task_type="scheduled",
                            memory_context="",
                            extraction_summary=None,
                            search_extraction_summary=None,
                            citations=[],
                        )
                else:
                    request.message = f"I couldn't find a task named '{task_name}'."
                    return await self.chat(request, skip_route=True)
            else:
                request.message = "Which task do you want to run now?"
                return await self.chat(request, skip_route=True)

        elif intent in ("list", "delete", "pause", "resume", "create"):
            return await self._scheduled_task_management_response(
                request, intent, task_name, fields, session_id
            )

        else:
            request.message = (
                "I'm not sure what to do with that. Try something like "
                "'set up a daily AI news briefing' or 'list my scheduled tasks'."
            )
            return await self.chat(request, skip_route=True)

    async def _scheduled_task_management_response(
        self,
        request: ChatRequest,
        intent: str,
        task_name: str,
        fields: dict,
        session_id: str,
    ) -> ChatResponse:
        """Generate a natural-language response for scheduled-task management ops.

        Performs the operation (list/delete/pause/resume/create) and asks the
        model to describe what happened — no hardcoded strings.
        """
        from ..scheduler.schedule import format_next_run, next_daily_run
        op_details = ""

        if intent == "list":
            tasks = await self.store.get_scheduled_tasks(
                owner_user_id=request.user_id
            )
            if not tasks:
                op_details = "no tasks"
            else:
                lines = []
                for t in tasks:
                    enabled = "enabled" if t["enabled"] else "paused"
                    last = t.get("last_run") or "never run"
                    next_ts = _parse_iso_ts_safe(t.get("next_run"))
                    next_r = format_next_run(next_ts) if next_ts else "unknown"
                    lines.append(
                        f"- {t['name']} ({t.get('schedule_cron', '?')}, {enabled}; "
                        f"last: {last}, next: {next_r})"
                    )
                op_details = "tasks:\n" + "\n".join(lines)

        elif intent == "delete":
            if task_name:
                tasks = await self.store.get_scheduled_tasks(
                    owner_user_id=request.user_id
                )
                for t in tasks:
                    if t["name"] == task_name:
                        await self.store.delete_scheduled_task(t["id"])
                        op_details = f"deleted {task_name}"
                        break
                else:
                    op_details = f"not found: {task_name}"
            else:
                op_details = "no task name provided"

        elif intent == "pause":
            if task_name:
                tasks = await self.store.get_scheduled_tasks(
                    owner_user_id=request.user_id
                )
                for t in tasks:
                    if t["name"] == task_name:
                        await self.store.upsert_scheduled_task(
                            name=task_name,
                            description=t.get("description", ""),
                            schedule_cron=t.get("schedule_cron", "daily"),
                            prompt=t.get("prompt", ""),
                            enabled=False,
                            owner_user_id=request.user_id,
                        )
                        op_details = f"paused {task_name}"
                        break
                else:
                    op_details = f"not found: {task_name}"
            else:
                op_details = "no task name provided"

        elif intent == "resume":
            if task_name:
                tasks = await self.store.get_scheduled_tasks(
                    owner_user_id=request.user_id
                )
                for t in tasks:
                    if t["name"] == task_name:
                        next_tick = next_daily_run()
                        await self.store.upsert_scheduled_task(
                            name=task_name,
                            description=t.get("description", ""),
                            schedule_cron=t.get("schedule_cron", "daily"),
                            prompt=t.get("prompt", ""),
                            enabled=True,
                            owner_user_id=request.user_id,
                            next_run=next_tick.astimezone(UTC).isoformat(),
                        )
                        when = format_next_run(next_tick)
                        op_details = f"resumed {task_name}, next run {when}"
                        break
                else:
                    op_details = f"not found: {task_name}"
            else:
                op_details = "no task name provided"

        elif intent == "create":
            name = fields.get("name") or f"task_{uuid.uuid4().hex[:6]}"
            description = fields.get("description", "")
            repeat = bool(fields.get("repeat", True))
            frequency = "daily" if repeat else "once"
            prompt = fields.get("prompt") or request.message
            next_tick = next_daily_run()
            await self.store.upsert_scheduled_task(
                name=name,
                description=description,
                schedule_cron=frequency,
                prompt=prompt,
                enabled=True,
                owner_user_id=request.user_id,
                next_run=next_tick.astimezone(UTC).isoformat(),
            )
            when = format_next_run(next_tick)
            repeat_word = "daily" if repeat else "once"
            op_details = (
                f"created {name} ({repeat_word}): {description[:100]}. "
                f"Prompt: {prompt[:80]}. Next run: {when}."
            )

        prompt_text = (
            f"The user asked to manage their scheduled task list: '{request.message}'.\n"
            f"The operation was: {intent}.\n"
            f"Details: {op_details}.\n"
            f"Write a natural, conversational response telling the user what happened. "
            f"Be concise but informative. If a task wasn't found, say so clearly."
        )

        system_msg = (
            "You are a helpful assistant. The user is managing their daily task list. "
            "Their request has already been processed. Write a brief, natural response "
            "confirming what happened. Do not add unnecessary details."
        )

        from assistant.backend.pipeline.llm_client import ChatMessage

        messages = [
            ChatMessage(role="system", content=system_msg),
            ChatMessage(role="user", content=prompt_text),
        ]
        llm_resp = await self.llm_client.chat(
            messages,
            model=self.llm_client.chat_model,
            think=False,
        )
        response_text = llm_resp.content or ""

        await self._log_episode(
            request.user_id, session_id, role="assistant", content=response_text
        )
        return ChatResponse(
            response=response_text,
            session_id=session_id,
            task_type="scheduled",
            memory_context="",
            extraction_summary=None,
            search_extraction_summary=None,
            citations=[],
        )

    async def run_scheduled_task(
        self, prompt: str, user_id: int, task_name: str, use_max: bool = False
    ) -> str:
        """Execute a scheduled task through the single cognitive loop.

        The task is memory: a `scheduled_task` frame whose `prompt` slot is the
        script. That script drives routing and retrieval, and is delivered to the
        model as the user turn (via the directive, which carries the ALERT
        contract). Search is forced — a standing task must check for new
        information — and the full loop runs, so the model has its tools.

        This used to be a third, partial copy of the pipeline: no router, no tool
        loop, its own search with the instruction as the query, and facts mined
        from its own report. The instruction-as-query was the measured cause of
        `job_postings_monitor` returning tool documentation instead of postings.

        Returns the assistant's answer. The scheduler parses any `ALERT:` footer
        and records the run (episode, daily-run frame, associations, alerts).

        Raises `ScheduledTaskGenerationError` when the loop produced no answer:
        the generation call raised, or the model returned no content and the loop
        substituted `EMPTY_GENERATION_FALLBACK`. Live chat shows that sentence to
        a user who is present, but a run is *recorded* — returning the sentence
        made the scheduler file it as the task's output and log the run as a
        success (the 2026-11-01 incident, and its empty-content sibling). The
        scheduler's existing failure branch then does the rest: `failed: …` and
        the `task_failure` alert.
        """
        date_str = datetime.now(UTC).strftime("%Y_%m_%d")
        request = ChatRequest(
            user_id=user_id,
            message=prompt,
            session_id=f"scheduled-{task_name}-{date_str}",
            force_search=True,
            user_turn_override=build_scheduled_task_directive(prompt),
            # Scheduling the task *is* the user's consent to search for it: there
            # is no one present at the daily tick to answer a consent prompt, and
            # the user asked for this search when they created the task. Without
            # this the loop's Brave sensitivity gate would replace the task's
            # output with a "do you want to proceed?" prompt nobody will see.
            search_consent=True,
            # A task is where the MAX tier costs nothing: nobody is waiting on the
            # daily tick, so the biggest model the user has can do the work.
            max_intelligence=use_max,
        )
        response = await self.chat(request)
        if response.generation_failed:
            raise ScheduledTaskGenerationError(
                "generation failed — the language model returned no answer "
                "(the call raised, or it produced no content; see the "
                "'Streaming generation failed' and 'Empty generation' log lines)"
            )
        return response.response

    async def chat_stream(
        self,
        request: ChatRequest,
        progress: "Callable[[str, str], Awaitable[None]] | None" = None,
        skip_route: bool = False,
    ) -> AsyncGenerator[str, None]:
        """Run the cognitive loop as an SSE event stream (the UI path).

        A thin pass-through over `_run_turn`, the single implementation of the
        loop. Output is byte-identical to what this method produced when it held
        the loop itself.
        """
        async for event in self._run_turn(request, progress, skip_route):
            yield event

    async def _run_turn(
        self,
        request: ChatRequest,
        progress: "Callable[[str, str], Awaitable[None]] | None" = None,
        skip_route: bool = False,
    ) -> AsyncGenerator[str, None]:
        """The single cognitive loop, emitted as serialized SSE events.

        Both public paths consume this: `chat_stream()` re-yields it to the UI,
        and `chat()` drains it to build a `ChatResponse`. It was previously
        duplicated in full by `chat()`, which is how the two drifted six times
        (see test_stream_parity.py).

        Yields SSE-formatted events (`stage` … `finalize` … `meta`) for real-time
        UI updates.
        """
        # Import here to avoid circular imports
        from assistant.backend.pipeline.streaming import MetaEvent, serialize_event

        # 1-2. Session, the user's episode, and the deterministic alert backstop.
        opening = await self._open_turn(request)
        session_id = opening.session_id
        turn_start = opening.turn_start
        user_episode = opening.user_episode

        # 3. Classify task type + search intent AND retrieve memory context, in parallel.
        routing = await self._classify_and_recall(
            request, session_id, progress, skip_route
        )
        task_type = routing.task_type
        classification = routing.classification
        memory_context = routing.memory_context
        routing_time = routing.routing_time
        recall_time = routing.recall_time
        action_kind = routing.action_kind
        action_time = routing.action_time
        expects_action = routing.expects_action

        # 3b. Handle scheduled task intent. Guarded against re-entry: when the
        # router is running *inside* a task's execution (force_search), the script
        # must be executed, not treated as another management request — otherwise
        # run_scheduled_task -> chat -> _handle_scheduled_task -> run_scheduled_task
        # recurses forever.
        if task_type == TaskType.SCHEDULED and not skip_route and not request.force_search:
            # The non-streaming handler does the work; re-emit its response as
            # stream events. The meta event is required (parity gap G2): this
            # branch used to return after finalize, so the response shape never
            # reached a stream consumer.
            response = await self._handle_scheduled_task(request, session_id)
            yield _finalize_event(response.response)
            yield serialize_event(_meta_event_from_response(session_id, response))
            return

        # 5-6. Reason about sufficiency and extract facts, in parallel.
        learning = await self._plan_and_extract(
            request, task_type, memory_context, user_episode, progress
        )
        plan = learning.plan
        plan_time = learning.plan_time
        extraction_summary = learning.extraction_summary
        extraction_time = learning.extraction_time

        # The streaming path runs search after this point, so pre-generation
        # latency is only final once search is done. `stream_search_s` is filled in
        # by the search stage; `ttft` by generation, on the shared timings record.
        stream_search_s = 0.0

        # 5a-5b. Settle what the turn needs (search, or the user's own content) and
        # which kind it is. The correction branch's exit stays here, where `yield`
        # is legal.
        kind = self._resolve_turn_kind(
            request, plan, task_type, classification, skip_route, extraction_summary
        )
        if kind.is_correction:
            # Same handler as chat() -- previously this re-entered chat(), which
            # double-logged the user episode and re-ran routing/extraction.
            response = await self._run_correction(
                request, session_id, user_episode.id, memory_context, progress
            )
            # meta is required here too (parity gap G2), as in the scheduled branch.
            yield _finalize_event(response.response)
            yield serialize_event(_meta_event_from_response(session_id, response))
            return

        # 5b. Handle correction intent
        if plan.action == Action.CORRECT:
            # Same handler as chat() -- previously this re-entered chat(), which
            # double-logged the user episode and re-ran routing/extraction.
            response = await self._run_correction(
                request, session_id, user_episode.id, memory_context, progress
            )
            # meta is required here too (parity gap G2), as in the scheduled branch.
            yield _finalize_event(response.response)
            yield serialize_event(_meta_event_from_response(session_id, response))
            return

        stored_slots = extraction_summary.get("slots") or []

        # 7. Assemble the prompt: memory, plan guidance, facts stored this turn,
        # supplied content, and any computed result.
        parts = await self._assemble_turn_prompt(
            request,
            plan,
            memory_context,
            task_type,
            stored_slots,
            extraction_summary,
            progress,
        )
        system_prompt = parts.prompt

        # 7b. Execute search when the plan asks for it. The stage returns what it
        # found and the prompt it extended; a query the user must approve comes
        # back as data and is emitted here.
        search = await self._search_for_turn(
            request, plan, classification, progress, system_prompt, stored_slots
        )
        if search.consent is not None:
            # Metadata first so the UI can open the consent dialog with the
            # search_info transparency record (backend, query, sources).
            yield serialize_event(
                MetaEvent(
                    session_id=session_id,
                    task_type="search_consent_required",
                    search_info=search.consent.info,
                )
            )
            yield _finalize_event(search.consent.message)
            return

        parts.prompt = search.prompt
        system_prompt = parts.prompt
        search_info = search.info
        citations = search.citations
        search_extraction_summary = search.extraction_summary
        stream_search_s = search.seconds

        # 7c. History, messages, and the numbers that describe the prompt's fixed
        # cost. The phase timings are final now except `ttft`, which generation
        # fills in on the shared record.
        timings = TurnTimings(
            routing=routing_time,
            recall=recall_time,
            action=action_time,
            plan=plan_time,
            extraction=extraction_time,
            search=stream_search_s,
        )
        prompt = await self._build_turn_prompt(
            request,
            session_id,
            parts,
            search.results,
            memory_context,
            task_type,
            turn_start,
            timings,
        )
        system_prompt = prompt.prompt
        history_messages = prompt.history_messages
        history_pool = prompt.history_pool
        system_prompt_chars = prompt.system_prompt_chars
        history_chars = prompt.history_chars
        tool_schema_chars = prompt.tool_schema_chars

        # 8. Generate. The stage emits as it goes and fills the record as it learns;
        # the loop forwards the events and reads the outcome for finalise.
        generated = Generated()
        async for event in self._generate(
            request,
            plan,
            session_id,
            turn_start,
            progress,
            prompt,
            expects_action,
            action_kind,
            search_info,
            citations,
            generated,
        ):
            yield event

        final_answer = generated.answer
        final_reasoning = generated.reasoning
        final_prompt_tokens = generated.prompt_tokens
        final_context_window = generated.context_window
        final_tool_result_chars = generated.tool_result_chars
        final_tool_results_dropped = generated.tool_results_dropped
        generation_failed = generated.generation_failed
        timings.ttft = generated.ttft
        tool_schema_chars = generated.tool_schema_chars
        if generated.info is not None:
            search_info = generated.info


        # 7. Finalise: persistence, footers, timings, meta. Extracted verbatim;
        # the stage reads from the records rather than from two dozen locals.
        async for event in self._finalise(
            request,
            opening,
            timings=timings,
            context_cost=TurnContextCost(
                history_turns=len(history_messages),
                history_pool=history_pool,
                system_prompt_chars=system_prompt_chars,
                tool_schema_chars=tool_schema_chars,
                history_chars=history_chars,
            ),
            outcome=TurnOutcome(
                answer=final_answer,
                reasoning=final_reasoning,
                generation_failed=generation_failed,
                citations=citations,
                task_type=task_type,
                memory_context=memory_context,
                extraction_summary=extraction_summary,
                search_extraction_summary=search_extraction_summary,
                search_info=search_info,
                prompt_tokens=final_prompt_tokens,
                context_window=final_context_window,
                tool_result_chars=final_tool_result_chars,
                tool_results_dropped=final_tool_results_dropped,
            ),
        ):
            yield event

    async def _open_turn(self, request: ChatRequest) -> TurnOpening:
        """Stage 1-2: establish the session, log the user's turn, close stale alerts.

        The alert backstop is deterministic on purpose: relying on the model to
        remember a housekeeping step is a failure this project has already been
        bitten by, so an alert attached to this session closes here whether or not
        the model mentions it.
        """
        session_id = request.session_id or str(uuid.uuid4())
        turn_start = time.monotonic()

        user_episode = await self._log_episode(
            request.user_id,
            session_id,
            role="user",
            content=request.message,
        )
        episode_log_time = time.monotonic() - turn_start

        # Deterministic alert backstop (see chat() for the full note). The
        # streaming path is the one the frontend uses, so this is the copy that
        # actually runs in production.
        try:
            await self.store.resolve_alerts_for_session(session_id)
        except Exception as exc:
            logger.warning("Alert backstop failed: %s", exc)

        return TurnOpening(
            session_id=session_id,
            turn_start=turn_start,
            episode_log_time=episode_log_time,
            user_episode=user_episode,
        )

    async def _classify_and_recall(
        self,
        request: ChatRequest,
        session_id: str,
        progress: "Callable[[str, str], Awaitable[None]] | None",
        skip_route: bool,
    ) -> Routing:
        """Stage 3: classify the turn, retrieve memory, judge whether it needs an action.

        Moved verbatim out of `_run_turn`. The three members stay in one
        `asyncio.gather` — `TestTheRoutingGroupIsActuallyConcurrent` goes red if
        they are ever serialised — and each keeps its own clock, because the
        group's wall time is the max of them and one clock either side of the
        gather would report that under every member's name.
        """
        from assistant.backend.pipeline.decision import needs_action

        await self._report(progress, "routing", "reading your message")
        await self._report(progress, "recall", "checking my memory")

        routing_time: float | None = None
        action_time: float | None = None

        # Does the request need an action, and of which kind? A local decision model
        # judges it (decision.needs_action) — the model-first half of the fix for a turn
        # that announces an action and never calls the tool. It runs alongside routing
        # and retrieval, so it adds no serial latency to the turn.
        #
        # The *kind* rides along because the completion check needs it: a request to
        # change something is not performed by a lookup, and treating both as one action
        # let a fetch satisfy a request to write a file.
        action_kind: str | None = None

        if skip_route:
            task_type = TaskType.FUNCTIONAL
            classification = None
            # Still need retrieval even when skipping route. `routing_time` stays
            # None: the router never ran, so the phase is omitted rather than
            # reporting the retrieval's duration as the router's.
            memory_context, recall_time = await _timed(
                self.retriever.retrieve(
                    query=request.message,
                    user_id=request.user_id,
                    session_id=session_id,
                )
            )
            action_kind, action_time = await _timed(needs_action(request.message))
            expects_action = action_kind is not None
        else:
            # Run routing, retrieval and the action judgement concurrently
            (
                (classification, routing_time),
                (memory_context, recall_time),
                (action_judgement, action_time),
            ) = await asyncio.gather(
                _timed(route(request.message, self.llm_client)),
                _timed(
                    self.retriever.retrieve(
                        query=request.message,
                        user_id=request.user_id,
                        session_id=session_id,
                    )
                ),
                _timed(needs_action(request.message)),
            )
            action_kind = action_judgement
            expects_action = action_kind is not None
            task_type = classification.task_type

        logger.debug(
            "Routing: %s, Memory recall: %.3fs (parallel)",
            f"{routing_time:.3f}s" if routing_time is not None else "skipped",
            recall_time,
        )

        return Routing(
            task_type=task_type,
            classification=classification,
            memory_context=memory_context,
            routing_time=routing_time,
            recall_time=recall_time,
            action_kind=action_kind,
            action_time=action_time,
            expects_action=expects_action,
        )

    async def _plan_and_extract(
        self,
        request: ChatRequest,
        task_type: "TaskType",
        memory_context: object,
        user_episode: object,
        progress: "Callable[[str, str], Awaitable[None]] | None",
    ) -> Learning:
        """Stage 5-6: decide what the turn needs, and learn from it, concurrently.

        Moved verbatim out of `_run_turn`. Both members are created as tasks before
        either is awaited, so the pair costs its slowest member: `classify_intent`
        is synchronous CPU work and goes through `asyncio.to_thread`, extraction is
        already async. Extraction runs before generation on purpose — facts stated
        in this turn are injected into the prompt the model is about to receive.
        """
        # 5. Reason: decide action based on memory sufficiency
        # 6. Extract user-stated facts BEFORE generation (parallel with reasoner)
        # Timed individually for the same reason as the routing group: the two run
        # concurrently, so the pair's wall time is the max of the members.
        plan_task = asyncio.create_task(
            _timed(
                asyncio.to_thread(
                    classify_intent,
                    query=request.message,
                    task_type=task_type.value,
                    memory=memory_context,
                )
            )
        )
        # Report learning stage before parallel extraction
        await self._report(progress, "learning", "learning from our conversation")
        extraction_task = asyncio.create_task(
            _timed(
                store_turn_memory(
                    user_message=request.message,
                    assistant_response="",
                    store=self.store,
                    llm_client=self.llm_client,
                    source_episode_id=user_episode.id,
                )
            )
        )

        (plan, plan_time), (extraction_summary, extraction_time) = await asyncio.gather(
            plan_task, extraction_task
        )

        logger.debug("Reasoner: %.3fs, Extraction: %.3fs (parallel)", plan_time, extraction_time)

        return Learning(
            plan=plan,
            plan_time=plan_time,
            extraction_summary=extraction_summary,
            extraction_time=extraction_time,
        )

    def _resolve_turn_kind(
        self,
        request: ChatRequest,
        plan: object,
        task_type: "TaskType",
        classification: object | None,
        skip_route: bool,
        extraction_summary: dict,
    ) -> TurnKind:
        """Stage 5a-5b: settle the plan, then name the kind of turn.

        Moved verbatim out of `_run_turn`, which is why `plan` is mutated in place:
        the search vetoes and the supplied-content rule decide whether this turn
        searches, and the caller keeps using the same plan object afterwards.
        """
        # 5a. Storage statements must not trigger external search. A scheduled
        # task is exempt: it is a standing instruction to CHECK FOR NEW
        # information, so its search is forced and the veto must not suppress it.
        if request.force_search:
            plan.search_needed = True
        elif (
            plan.search_needed
            and task_type != TaskType.SEARCH
            and not skip_route
            and classification is not None
            and classification.wants_search is False
        ):
            logger.info("Search vetoed by router for storage-style turn")
            plan.action = Action.ANSWER
            plan.search_needed = False
        elif (
            not plan.search_needed
            and task_type != TaskType.SEARCH
            and not skip_route
            and classification is not None
            and classification.wants_search is True
        ):
            # The router's positive judgment overrides the reasoner's heuristic,
            # which is coarse in two ways: `_is_non_info_seeking` declines short
            # recommendation/research questions ("are standing desks worth it?"),
            # and `assess_memory_sufficiency` counts *relevant* memory as
            # sufficient whether or not it is current. The second is how a
            # period-scoped question ("NASA's image of the day") was answered from
            # yesterday's episode without a search.
            #
            # The sufficiency condition was removed rather than relaxed: measured
            # in `experiments/temporal_search_gate/`, it suppressed 10/10
            # period-scoped questions when memory was relevant, and letting the
            # router through raised that to 9/10 with no rise on stable questions
            # (0/10). The veto above is unchanged — a storage-style turn still
            # never searches — so the model's judgement is the only gate.
            logger.info("Search forced by router (model judged current info needed)")
            plan.action = Action.SEARCH
            plan.search_needed = True

        # 5a-bis. A turn transforming user-supplied content answers from that
        # content; search must not become the subject (see chat() for the full
        # note, and Plan A for the failure this prevents).
        supplied_content = extraction_summary.get("user_content")
        if plan.search_needed and supplied_content:
            logger.info(
                "Search de-prioritised: turn transforms user-supplied content "
                "(frame=%s, %s items)",
                supplied_content.get("frame_name"),
                supplied_content.get("item_count"),
            )
            plan.search_needed = False


        return TurnKind(is_correction=plan.action == Action.CORRECT)

    async def _search_for_turn(
        self,
        request: ChatRequest,
        plan: object,
        classification: object | None,
        progress: "Callable[[str, str], Awaitable[None]] | None",
        system_prompt: str,
        stored_slots: list,
    ) -> SearchOutcome:
        """Stage 7b: search when the plan asks for it, and store what it learned.

        Moved out of `_run_turn`. Two things are not verbatim movement, and both
        are stated rather than hidden:

        - the prompt is passed in and returned extended, because the appends are
          interleaved with what the search found;
        - the consent exit used to `yield` and `return` from inside this block,
          which a returning stage cannot do, so it returns `ConsentRequired` and
          the loop emits the same two events in the same order.

        `plan.search_needed` is still mutated in place: when no query can be
        distilled from the instruction, this turn does not search, and the caller
        must not later assume it did.

        `stored_slots` is passed in because search facts are deduplicated against
        what this turn already stored; reading it from the caller's scope would
        have been the one hidden dependency in an otherwise explicit stage.
        """
        search_results: list[SearchResult] = []
        search_extraction_summary: dict = {}
        search_extraction = None  # set by the extraction step; drives citations
        search_info: SearchInfo | None = None
        if plan.search_needed:
            await self._report(progress, "searching", "searching the web")
            stream_search_start = time.monotonic()
            # `classification` is None when skip_route=True; see the identical
            # guard in chat() for why the router veto does not cover it.
            from assistant.backend.pipeline.search import (
                distill_search_query,
                filter_relevant,
            )

            routed_query = classification.search_query if classification else None
            query = routed_query or await distill_search_query(
                request.message, self.llm_client
            )
            if not query:
                # No concrete external target: searching the raw instruction finds
                # "how to search", not the subject. Skip rather than search noise.
                #
                # For a standing task that is a *failure*, not an optimisation: the
                # task exists to check for new information, and it now runs with
                # none. It was logged at INFO, which is how "search is more
                # restricted in tasks than in chat" stays invisible — the task
                # script is not a question, so the distiller declines it more often
                # than it declines a chat message.
                if request.force_search:
                    logger.warning(
                        "Search forced but no query could be derived from the task "
                        "script (session=%s); the run has no fresh results",
                        request.session_id,
                    )
                else:
                    logger.info("Search skipped: no concrete external target")
                plan.search_needed = False
            else:
                logger.info("Reasoner triggered search for: %s", query[:80])
            backend_name = self.search_tool.backend_name
            extraction_budget = self.search_tool.max_results_for_extraction
            relevance_threshold = (
                settings.brave_search_min_relevance
                if backend_name == "brave"
                else settings.search_min_relevance
            )

            user_consent = getattr(request, 'search_consent', False)
            if query:
                try:
                    search_results, search_info = await self.search_tool.search_with_info(
                        query,
                        num_results=extraction_budget,
                        llm_client=self.llm_client,
                        user_consent=user_consent
                    )
                except Exception as e:
                    logger.warning("Search failed, continuing without results: %s", e)
                    search_results = []
                    search_info = None

            if search_info and search_info.consent_required:
                sensitivity = search_info.sensitivity
                categories = (
                    ", ".join(sensitivity.categories)
                    if sensitivity.categories
                    else "general"
                )
                consent_message = (
                    f"This search query may contain sensitive information "
                    f"({sensitivity.level.value}: {sensitivity.reason}). "
                    f"Categories: {categories}. "
                    f"Search via Brave would send this query to their servers. "
                    f"Do you want to proceed?"
                )
                return SearchOutcome(
                    prompt=system_prompt,
                    results=[],
                    info=search_info,
                    citations=[],
                    extraction_summary={},
                    seconds=0.0,
                    consent=ConsentRequired(info=search_info, message=consent_message),
                )

            # Relevance gate: drop links that don't belong to the query before
            # they can pollute the system prompt or citations. Bounded, exactly
            # as in chat(): an embedder that stalls must not hang the live
            # stream, and this is the path the frontend actually uses.
            try:
                search_results = await asyncio.wait_for(
                    filter_relevant(
                        search_results,
                        query,
                        self.embed_fn(),
                        min_relevance=relevance_threshold,
                    ),
                    timeout=settings.search_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "filter_relevant timed out after %.1fs; keeping all results",
                    settings.search_timeout,
                )

            if search_results:
                display_results = search_results[: settings.max_search_results_in_prompt]
                system_prompt += _search_results_block(display_results)
                # The model places imagery itself, from the candidates this
                # search returned; the UI no longer picks a hero behind its back.
                image_block = _format_image_candidates(display_results, search_info)
                if image_block:
                    system_prompt += image_block

                # Extract facts from search results
                from assistant.backend.pipeline.extractor import (
                    apply_search_extraction,
                    extract_facts_from_document,
                    extract_facts_from_search,
                    filter_duplicate_slots,
                    merge_extractions,
                )

                # Extract facts from search snippets with timeout
                try:
                    snippet_extraction = await asyncio.wait_for(
                        extract_facts_from_search(
                            request.message, search_results, self.llm_client
                        ),
                        timeout=settings.search_timeout,
                    )
                except TimeoutError:
                    logger.warning(
                "extract_facts_from_search timed out after %.1fs",
                settings.search_timeout,
            )
                    from assistant.backend.pipeline.extractor import ExtractionResult
                    snippet_extraction = ExtractionResult()

                # Brave: fetch top result bodies in parallel. Skipped when the
                # content already came from Brave's LLM Context endpoint -- the
                # chunks are in the snippets, so fetching the pages again would
                # duplicate work and requests.
                if (
                    backend_name == "brave"
                    and search_results
                    and not settings.brave_llm_context
                ):
                    try:
                        bodies = await asyncio.gather(
                            *[
                                _fetch_url_body(r.url)
                                for r in search_results[: settings.max_search_results_in_prompt]
                            ],
                            return_exceptions=True,
                        )
                        extraction_tasks = [
                            extract_facts_from_document(body, result.url, self.llm_client)
                            for result, body in zip(
                                search_results[: settings.max_search_results_in_prompt],
                                bodies,
                                strict=True,
                            )
                            if not isinstance(body, Exception) and body
                        ]
                        if extraction_tasks:
                            document_extractions = await asyncio.gather(
                                *extraction_tasks, return_exceptions=True
                            )
                            valid_extractions = [
                                ext for ext in document_extractions
                                if not isinstance(ext, Exception) and ext
                            ]
                            if valid_extractions:
                                snippet_extraction = merge_extractions(
                                    snippet_extraction, *valid_extractions
                                )
                    except Exception as e:
                        logger.warning("Brave full-page fetch failed: %s", e)

                search_extraction = filter_duplicate_slots(
                    snippet_extraction,
                    stored_slots,
                )
                # Apply search extraction with timeout
                try:
                    search_extraction_summary = await asyncio.wait_for(
                        apply_search_extraction(
                            search_extraction,
                            search_results,
                            self.store,
                            embed_fn=self.embed_fn(),
                            backend_name=backend_name,
                            embedding_model=self.llm_client.embedding_model,
                        ),
                        timeout=settings.search_timeout,
                    )
                except TimeoutError:
                    logger.warning(
                "apply_search_extraction timed out after %.1fs",
                settings.search_timeout,
            )
                    search_extraction_summary = {}

                logger.info(
                    "Search extraction: %d slots, %d assocs",
                    search_extraction_summary.get("slots_applied", 0),
                    search_extraction_summary.get("associations_created", 0),
                )

                if search_extraction_summary.get("frame_ids"):
                    async def get_embedding(text: str) -> list[float]:
                        resp = await self.llm_client.embed(text)
                        return resp.embedding

                    await self.store.embed_frames(
                        search_extraction_summary["frame_ids"],
                        get_embedding,
                        self.llm_client.embedding_model,
                    )

                if search_extraction_summary.get("slots_applied", 0) > 0:
                    conflicts = search_extraction_summary.get("conflicts_created", 0)
                    if conflicts > 0:
                        fact_word = "fact was" if conflicts == 1 else "facts were"
                        conflict_note = (
                            f" {conflicts} conflicting {fact_word} auto-resolved — "
                            "the new value is stored and the old is preserved in history."
                        )
                    else:
                        conflict_note = ""
                    system_prompt += (
                        f"\n\n**Learned from search:** "
                        f"{search_extraction_summary['slots_applied']} new facts stored in memory."
                        f"{conflict_note}"
                    )
            else:
                system_prompt += (
                    "\n\n**Search Status: No results or SearXNG unavailable.**\n"
                    "You MUST NOT fabricate facts. Say you couldn't fetch current information "
                    "and offer to try again later or answer from memory only."
                )

        # Sources the turn actually used: the pages the extraction drew facts
        # from, else every result when it drew none (see `_citations_from_search`).
        citations = _citations_from_search(search_results, search_extraction)

        # Search sits between the plan and generation, so it is dead time in
        # front of the first token. It is also the part that varies most turn to
        # turn, which is why it needs a number of its own.
        seconds = (
            time.monotonic() - stream_search_start if plan.search_needed else 0.0
        )

        return SearchOutcome(
            prompt=system_prompt,
            results=search_results,
            info=search_info,
            citations=citations,
            extraction_summary=search_extraction_summary,
            seconds=seconds,
        )


    async def _assemble_turn_prompt(
        self,
        request: ChatRequest,
        plan: object,
        memory_context: object,
        task_type: "TaskType",
        stored_slots: list,
        extraction_summary: dict,
        progress: "Callable[[str, str], Awaitable[None]] | None",
    ) -> PromptParts:
        """Stage 7a: assemble the prompt from memory, guidance and this turn.

        Moved verbatim out of `_run_turn`. `computation_result` stays local: it is
        appended to the prompt and remembered, and nothing downstream reads it.
        """
        prompt_with_memory, plan_instructions, self_context = await self._assemble_prompt(
            plan, memory_context, task_type=task_type.value
        )
        system_prompt = prompt_with_memory

        if stored_slots:
            lines = [f"- {s['frame_name']}.{s['key']} = {s['value']}" for s in stored_slots]
            system_prompt += (
                "\n\n**Facts you just stored this turn:**\n"
                + "\n".join(lines)
                + "\nAcknowledge these naturally, in your own words."
            )

        system_prompt = await self._render_supplied_content(
            system_prompt, extraction_summary
        )

        # Math computation path
        computation_result = None
        if await self._detect_math_intent(request.message):
            if self.llm_client.math_model:
                try:
                    await self._report(progress, "computing", "running mathematical computation")
                    computation_result = await self.llm_client.execute_python(
                        f"Solve this step by step: {request.message}"
                    )
                    logger.info("Math computation completed: %d chars", len(computation_result))
                except Exception as e:
                    logger.warning("Math computation failed: %s", e)

        if computation_result:
            system_prompt += (
                f"\n\n**Computed Result (verified via Python execution):**\n"
                f"{computation_result}\n"
                f"Incorporate this result into your response. Cite as 'computed'."
            )
            await self._remember_computation(computation_result)


        return PromptParts(
            prompt=system_prompt,
            prompt_with_memory=prompt_with_memory,
            plan_instructions=plan_instructions,
            self_context=self_context,
        )

    async def _build_turn_prompt(
        self,
        request: ChatRequest,
        session_id: str,
        parts: PromptParts,
        search_results: list,
        memory_context: object,
        task_type: "TaskType",
        turn_start: float,
        timings: TurnTimings,
    ) -> TurnPrompt:
        """Stage 7c: history, messages, and the prompt's fixed cost.

        Moved verbatim out of `_run_turn`. Every input is a real one: the record
        from assembly, what search returned, the memory context and task type the
        cap and its log name, and the shared timings for the `turn_pregen` line.
        Synchronous, because nothing here awaits.
        """
        from assistant.backend.pipeline.llm_client import ChatMessage

        system_prompt = parts.prompt
        # read returned *before* the bounds, logged so a turn that carried no
        # history can be told from a fresh session (see `context_fixed`).
        history_messages: list[ChatMessage] = []
        history_pool = 0
        if session_id:
            # Owner-scoped in SQL now; bound to the tail we can use
            # (`verbatim_history_turns` prior turns plus the current one, which
            # `[:-1]` drops).
            session_episodes = await self.store.get_episodes_for_session(
                session_id,
                user_id=request.user_id,
                limit=settings.verbatim_history_turns + 1,
            )
            history_pool = len(session_episodes)
            prior_turns = session_episodes[:-1]
            max_turns = min(len(prior_turns), settings.verbatim_history_turns)
            prior_turns = prior_turns[-max_turns:] if max_turns > 0 else []
            history_messages = self._bounded_history(prior_turns)

        # Hard limit on system prompt
        system_prompt, truncated = self._fit_prompt_to_cap(
            parts.prompt_with_memory,
            system_prompt,
            memory_context,
            task_type.value,
            parts.plan_instructions,
            parts.self_context,
        )

        # Structured logging
        logger.info(
            "context_stats: prompt_chars=%d frames=%d episodes=%d search_results=%d truncated=%s",
            len(system_prompt),
            len(memory_context.retrieved_frames),
            len(memory_context.recent_episodes),
            len(search_results),
            truncated,
        )

        # Build messages
        messages = [ChatMessage(role="system", content=system_prompt)]
        messages.extend(history_messages)
        messages.append(
            ChatMessage(
                role="user",
                content=request.user_turn_override or request.message,
                images=request.images or None,
            )
        )

        # Convert to dict format for streaming
        messages_dict = [m.model_dump() for m in messages]

        # The window's fixed cost, measured in chars, so `context_usage` can show
        # where the prompt went rather than only how big it got. Tool schemas are
        # added by Ollama from `tools`, not from `system_prompt`, so they are the
        # part the 12k system-prompt cap does not see.
        system_prompt_chars = len(system_prompt)
        history_chars = sum(len(m.content) for m in history_messages)
        tool_schema_chars = 0

        # Everything above the generation call is dead time for the user: no text
        # has been emitted yet, so this span is exactly what they wait through
        # before the first word. It is *not* the whole wait on the default
        # configuration -- the tool loop emits one whole-answer event, so
        # `ttft_ms` ≈ `turn_total_ms` (measured 71/71 turns, 2026-11-09) -- but it
        # is the part that could be removed without touching generation, which is
        # why it is logged separately.
        pregen_parts = [f"pregen_ms={(time.monotonic() - turn_start) * 1000:.0f}"]
        for label, value in (
            ("routing_ms", timings.routing),
            ("recall_ms", timings.recall),
            ("plan_ms", timings.plan),
            ("extraction_ms", timings.extraction),
            ("search_ms", timings.search),
        ):
            # A phase that did not run is omitted, not reported as a number:
            # `routing_ms` is absent on `skip_route` turns.
            if value is not None:
                pregen_parts.append(f"{label}={value * 1000:.0f}")
        logger.info("turn_pregen: " + " ".join(pregen_parts))


        return TurnPrompt(
            prompt=system_prompt,
            messages=messages,
            messages_dict=messages_dict,
            history_messages=history_messages,
            history_pool=history_pool,
            system_prompt_chars=system_prompt_chars,
            history_chars=history_chars,
            tool_schema_chars=tool_schema_chars,
        )

    async def _generate(
        self,
        request: ChatRequest,
        plan: object,
        session_id: str,
        turn_start: float,
        progress: "Callable[[str, str], Awaitable[None]] | None",
        prompt: TurnPrompt,
        expects_action: bool,
        action_kind: str | None,
        search_info: object | None,
        citations: list[str],
        out: Generated,
    ) -> AsyncGenerator[str, None]:
        """Stage 8: generate the answer, streaming as it goes.

        Moved out of `_run_turn`. It stays a generator because the events are the
        streaming interface: buffering them into a return value would delay every
        `stage` and `finalize` until the loop finished.

        What the move changed, stated plainly: eight `nonlocal` closures over the
        loop's locals became writes to `out`, and the empty-answer guard moved in
        with the code that produces the emptiness. The turn-budget lifecycle
        (`set_turn_budget` / `reset_turn_budget` in a `finally`) and the ttft
        measurement are unchanged — ttft must still fire on the first *visible*
        event, because it is the number the latency argument rests on.
        """
        from assistant.backend.pipeline.streaming import stream_tool_loop

        messages = prompt.messages
        messages_dict = prompt.messages_dict
        system_prompt_chars = prompt.system_prompt_chars
        history_chars = prompt.history_chars

        # to fall back to. The streaming path -- which the frontend actually
        # uses -- used to let a generation exception escape the generator, so
        # the user saw a broken stream instead of the sentence chat() shows.
        out.reasoning: str | None = None
        # The tool loop's peak prompt and window, captured from the finalize
        # event (0 when no tool loop ran, e.g. the no-tools branch).
        out.prompt_tokens = 0
        out.context_window = 0
        out.tool_result_chars = 0
        out.tool_results_dropped = 0
        # Set by either of the loop's two "the turn produced no answer" outcomes:
        # the generation call raised, or it returned no content at all (the loop
        # substitutes `EMPTY_GENERATION_FALLBACK` for the user and reports
        # `no_answer` on its finalize). It rides the terminal `meta` event so a
        # recording consumer (the scheduler) can tell "no answer was produced" from
        # "the model said this" without reading the sentence — see
        # `MetaEvent.out.generation_failed`.

        # Check if tools enabled
        if settings.tools_enabled:
            tools = builtin_tools(
                self.search_tool,
                store=self.store,
                llm_client=self.llm_client,
                embed_fn=self.embed_fn(),
            )
            # A scheduled run is not offered the tool that would run a task: it is
            # refused inside one, so the schema would only invite a wasted round.
            tools = filter_tools_for_session(tools, session_id)
            tool_names = [t["function"]["name"] for t in tools]
            out.tool_schema_chars = len(json.dumps(tools))
            logger.info("DEBUG: Available tools for streaming: %s", tool_names)

            # Determine model, think and num_predict (max-intelligence aware).
            # Tool rounds do not inherit ordinary plan.think: high thinking on
            # every round was measured ~8x slower for a simple tool call (H7);
            # enable it only with the explicit setting or Max intelligence.
            gen_model, think = await self._select_generation(request, plan)
            tool_think = think and (
                settings.think_on_tools
                or request.max_intelligence
                or bool(plan.max_intelligence)
            )
            num_predict = settings.think_num_predict_cap if tool_think else None

            if gen_model:
                await self._report(progress, "reasoning", "applying maximum intelligence")
            elif think:
                await self._report(progress, "reasoning", "thinking it through")
            else:
                await self._report(progress, "responding", "writing a reply")

            # The turn's context budget: the tool loop shares one window with the
            # fixed cost (system prompt + tool schemas + history + the user turn)
            # and the answer. Derived from the measured components, not a flat
            # fraction, so a long history or a bigger tool set shrinks the room a
            # read/search/listing may use. See docs/CONTEXT_THROUGHPUT.md.
            loop_window = self.llm_client.context_window(
                gen_model or self.llm_client.tools_model
            )
            budget = measure_budget(
                loop_window,
                system_prompt_chars=system_prompt_chars,
                tool_schema_chars=out.tool_schema_chars,
                history_chars=history_chars,
                user_message_chars=len(request.user_turn_override or request.message),
            )
            budget_token = set_turn_budget(budget)

            # Rounds follow the task: a deep task (the reasoner's thinking /
            # max-intelligence escalation) gets the deeper ceiling; everything
            # else the base. The model ends the loop itself when it is done.
            loop_max_turns = (
                settings.max_tool_rounds_deep
                if (think or plan.max_intelligence)
                else settings.max_tool_rounds
            )

            # Stream using the tool loop (Phase 4: stream full tool loop including tools)
            # We need to capture the final answer to persist it as an episode

            # The search the model runs itself with the `web_search` tool, filled in
            # by the loop (see `search_sink`). Empty when it did not search.
            tool_search: dict = {}

            async def _stream_and_capture():
                async for event in stream_tool_loop(
                    self.llm_client,
                    messages_dict,
                    tools,
                    model=gen_model,
                    think=tool_think,
                    num_predict=num_predict,
                    user_id=str(request.user_id),
                    session_id=session_id,
                    max_turns=loop_max_turns,
                    expects_action=expects_action,
                    action_kind=action_kind,
                    search_sink=tool_search,
                ):
                    # Parse event to capture final answer
                    try:
                        import json
                        event_data = json.loads(event.replace("data: ", "").strip())
                        etype = event_data.get("type")
                        if etype == "text_delta":
                            out.answer += event_data.get("delta", "")
                        elif etype == "finalize":
                            out.answer = event_data.get("answer", out.answer)
                            out.reasoning = event_data.get("reasoning_trace")
                            out.prompt_tokens = event_data.get("prompt_tokens") or 0
                            out.context_window = event_data.get("context_window") or 0
                            out.tool_result_chars = event_data.get("tool_result_chars") or 0
                            out.tool_results_dropped = (
                                event_data.get("tool_results_dropped") or 0
                            )
                            # The loop ended on its normal branch but produced
                            # nothing: the answer is the substituted sentence, so
                            # this turn has no answer either. Folded into the
                            # same flag the raised branch sets, so every
                            # consumer has one outcome to read.
                            if event_data.get("no_answer"):
                                out.generation_failed = True
                        # TTFT is the first moment the user can see any of the
                        # answer. `finalize` counts, and on the tool path it is
                        # currently the ONLY one that arrives: stream_tool_loop
                        # uses blocking chat() calls and emits a whole-answer
                        # FinalizeEvent, so `text_delta` never fires there. So
                        # ttft_ms on tool turns ~= total generation time, which
                        # is the honest number -- the user really did wait that
                        # long for any text. Recording only text_delta would
                        # report a satisfying small number for a wait that never
                        # ended early.
                        if etype in ("text_delta", "finalize") and out.ttft is None:
                            out.ttft = time.monotonic() - turn_start
                    except Exception:
                        pass
                    yield event
            
            try:
                async for event in _stream_and_capture():
                    yield event
            except Exception as e:
                # `%r`, not `%s`: an exception with an empty message (a transport
                # blip, a 500 with no body) logged nothing at all, which is how a
                # failure became undiagnosable. The class name is the minimum.
                logger.error(
                    "Streaming generation failed: %r (session=%s)", e, session_id
                )
                out.generation_failed = True
                out.answer = _GENERATION_FAILURE_MESSAGE
                yield _finalize_event(out.answer)
            finally:
                reset_turn_budget(budget_token)

            # The turn's search record. A search the model performs itself is the
            # search the turn actually rests on — and it was the one missing:
            # `search_info` was built only by the pre-generation search, so a
            # tool-loop search produced no sources, no trace entry and no "Searched
            # via Brave", leaving the user no way to tell it from the model's prose.
            # Adopting it here also feeds the corroboration bonus in
            # `compute_answer_confidence` and the persisted episode, both read below.
            if search_info is None and tool_search.get("info") is not None:
                out.info = tool_search["info"]
                for result in out.info.results or []:
                    if not result.url:
                        continue
                    norm = normalize_url(result.url)
                    if norm not in citations:
                        citations.append(norm)

        else:
            # No tools - just stream the chat response
            gen_model, think = await self._select_generation(request, plan)
            num_predict = settings.think_num_predict_cap if think else None

            if gen_model:
                await self._report(progress, "reasoning", "applying maximum intelligence")
            elif think:
                await self._report(progress, "reasoning", "thinking it through")
            else:
                await self._report(progress, "responding", "writing a reply")

            # Simple streaming without tools - collect deltas
            accumulated_content = ""
            try:
                async for chunk in self.llm_client.chat_stream(
                    messages,
                    model=gen_model or self.llm_client.chat_model,
                    think=think,
                    num_predict=num_predict,
                ):
                    if chunk.content:
                        # First real token: the wait the user actually feels is over.
                        # (No-tools path does stream deltas, so this fires early.)
                        if out.ttft is None:
                            out.ttft = time.monotonic() - turn_start
                        accumulated_content += chunk.content
                        event = {'type': 'text_delta', 'delta': chunk.content}
                        yield f"data: {json.dumps(event)}\n\n"
                    if chunk.done:
                        out.answer = accumulated_content
                        out.reasoning = chunk.thinking
                        event = {
                            'type': 'finalize',
                            'answer': out.answer,
                            'reasoning_trace': chunk.thinking
                        }
                        yield f"data: {json.dumps(event)}\n\n"
                        break
            except Exception as e:
                # `%r`, not `%s`: an exception with an empty message (a transport
                # blip, a 500 with no body) logged nothing at all, which is how a
                # failure became undiagnosable. The class name is the minimum.
                logger.error(
                    "Streaming generation failed: %r (session=%s)", e, session_id
                )
                out.generation_failed = True
                out.answer = _GENERATION_FAILURE_MESSAGE
                yield _finalize_event(out.answer)

        # The no-tools branch (above) turns the stream's deltas into the answer,
        # and a model that returned nothing leaves it empty; the footer helper
        # further down substitutes `EMPTY_GENERATION_FALLBACK` for whoever is
        # watching. Record the emptiness *before* that substitution: a scheduled
        # run must fail on it rather than file the sentence as its output. This
        # also covers any path that ended without a finalize at all.
        #
        # `out.answer` can be `None`: the `finalize` tool's answer is the
        # model's raw argument (`streaming.py`), and a present-but-null key
        # yields `None` — out of `FinalizeArgs`' schema, but tolerated before
        # this check existed. The guard must stay falsy-safe so that input
        # reaches the normal no-answer outcome instead of `.strip()` crashing.
        if not (out.answer or "").strip():
            out.generation_failed = True


    async def _finalise(
        self,
        request: ChatRequest,
        opening: TurnOpening,
        *,
        timings: TurnTimings,
        context_cost: TurnContextCost,
        outcome: TurnOutcome,
    ) -> AsyncGenerator[str, None]:
        """Stage 7: persist, footer, time and report the turn.

        Moved verbatim out of `_run_turn`: the only change is that the values come
        from the records instead of from two dozen locals. The goldens in
        `test_turn_characterisation.py` compare the events and the rows this emits,
        so a slip here is caught rather than argued about.
        """
        from assistant.backend.pipeline.streaming import MetaEvent, serialize_event

        session_id = opening.session_id
        answer = outcome.answer

        # A failed generation is not an answer and must not be remembered as one
        # (B-29). The scheduled path is the one that lies: a run's session is the
        # record of what the task produced, so filing the failure sentence there
        # let "what did my briefing find?" retrieve the apology as the briefing,
        # embedded and indexed like a real report.
        #
        # A live turn keeps its episode on purpose. The user was present and was
        # shown that sentence, so the transcript is the faithful record of the
        # conversation — deleting it would leave their question with no reply on
        # reload. The distinction is what the memory is *for*: a scheduled
        # session records output, a live session records what was said.
        scheduled_run = bool(request.user_turn_override)
        if answer and session_id and not (outcome.generation_failed and scheduled_run):
            try:
                await self._log_episode(
                    request.user_id,
                    session_id,
                    role="assistant",
                    content=answer,
                    # G4: the stream captured `final_reasoning` and emitted it to
                    # the client but never stored it, so a streamed turn's
                    # reasoning trace was lost. chat() has always persisted it.
                    reasoning_trace=outcome.reasoning,
                    search_info=search_info_payload(outcome.search_info),
                )
            except Exception as e:
                logger.warning("Failed to log assistant episode: %s", e)

        # Same two footers chat() has always appended: "**Sources:**" for search
        # answers and the memory-provenance marker for introspective ones. The
        # streamed finalize carried the raw answer, so re-emit only when there is
        # something to add; the frontend replaces the message on finalize.
        footered = self._append_response_footers(
            answer,
            outcome.citations,
            outcome.task_type.value,
            len(outcome.memory_context.retrieved_frames),
        )
        if footered != answer:
            answer = footered
            yield _finalize_event(answer, outcome.reasoning)

        # Learning alerts: the same bell notifications chat() raises, so the web
        # UI learns that a search stored facts or a conflict was auto-resolved.
        await self._create_learning_alerts(
            request.user_id,
            outcome.extraction_summary,
            outcome.search_extraction_summary,
        )

        self._log_turn_timings(
            opening.turn_start,
            episode_ms=opening.episode_log_time,
            routing_ms=timings.routing,
            recall_ms=timings.recall,
            action_ms=timings.action,
            plan_ms=timings.plan,
            extraction_ms=timings.extraction,
            search_ms=timings.search,
            ttft_ms=timings.ttft,
        )
        # The turn's real context cost: the tool loop's peak prompt against the
        # window it ran in. `context_stats` above logs only the initial system
        # prompt, so without this a file that fills the window is invisible.
        # `truncated` is the heuristic "the prompt reached the window", tightened
        # by the read budget in the next phase.
        if outcome.context_window:
            pct = 100.0 * outcome.prompt_tokens / outcome.context_window
            reached = outcome.prompt_tokens >= outcome.context_window
            logger.info(
                "context_usage: prompt_tokens=%d window=%d pct=%.1f truncated=%s",
                outcome.prompt_tokens,
                outcome.context_window,
                pct,
                reached,
            )
            # The backstop: if the prompt reached the window, Ollama truncated it
            # below us and the read marker may not have survived. With the read
            # budgeted this should not happen -- it means the fixed cost alone
            # filled the window, and it needs to be visible.
            if reached:
                logger.warning(
                    "context window reached (prompt_tokens=%d window=%d): Ollama may "
                    "have truncated the prompt, so the model may be answering from a "
                    "fragment it cannot see. Reduce the read or page it.",
                    outcome.prompt_tokens,
                    outcome.context_window,
                )

        # The composition of the fixed cost, so the budget work is driven by where
        # the characters actually go. `context_usage` gives the peak; this says what
        # it is made of. Chars are ÷4 estimates of tokens; the true count is Ollama's.
        #
        # `session`, `history_turns` and `history_pool` attribute a turn to a
        # conversation and separate "no history because the session is fresh"
        # (`history_pool` ≤ 1) from "history existed but did not reach the model"
        # (`history_pool` > 1, `history_turns` = 0) — the two look identical from
        # `history_chars` alone, and telling them apart is why this line exists.
        logger.info(
            "context_fixed: session=%s history_turns=%d history_pool=%d "
            "system_prompt_chars=%d tool_schema_chars=%d "
            "history_chars=%d tool_result_chars=%d tool_results_dropped=%d "
            "peak_prompt_tokens=%d window=%d",
            session_id,
            context_cost.history_turns,
            context_cost.history_pool,
            context_cost.system_prompt_chars,
            context_cost.tool_schema_chars,
            context_cost.history_chars,
            outcome.tool_result_chars,
            outcome.tool_results_dropped,
            outcome.prompt_tokens,
            outcome.context_window,
        )

        # Final metadata: same transparency the non-streaming ChatResponse carries
        # (session id, task type, extraction/search summaries, search info). The UI
        # uses it for the consent dialog, search trace, and "what I learned".
        confidence, confidence_basis = compute_answer_confidence(
            outcome.memory_context.retrieved_frames, outcome.search_info
        )
        summary_meta = await self._conversation_summary_meta(
            session_id, request.user_id
        )
        yield serialize_event(
            MetaEvent(
                session_id=session_id,
                task_type=outcome.task_type,
                extraction_summary=outcome.extraction_summary,
                search_extraction_summary=outcome.search_extraction_summary,
                search_info=outcome.search_info,
                confidence=confidence,
                confidence_basis=confidence_basis,
                citations=outcome.citations,
                memory_context=outcome.memory_context.formatted,
                prompt_tokens=outcome.prompt_tokens,
                context_window=outcome.context_window,
                generation_failed=outcome.generation_failed,
                **summary_meta,
            )
        )


def _parse_iso_ts_safe(value: str | None):
    """Best-effort ISO parse for display; returns None on failure."""
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts


async def store_turn_memory(
    user_message: str,
    assistant_response: str,
    store: MemoryStore,
    llm_client: OllamaClient,
    source_episode_id: int,
) -> dict:
    """Extract facts from a turn and store them in memory.

    Called synchronously before response generation so the chat model can
    acknowledge what was actually stored. Returns the extraction summary
    ({}, e.g. slots_applied/frame_ids); empty dict if extraction failed
    or found nothing.

    Also registers any body of content the user *supplied* (Plan A). That is a
    separate concern from fact extraction: a pasted list is not a fact about an
    entity, so extraction stores nothing for it and the content would otherwise be
    unreachable on the next turn. Detection is model-free and this runs inside the
    task the orchestrator already dispatches, so the registration costs no extra
    call on the hot path.
    """
    from assistant.backend.pipeline.extractor import extract_and_apply
    from assistant.backend.pipeline.user_content import (
        detect_user_content,
        register_user_content,
        user_content_enabled,
    )

    result = await extract_and_apply(
        user_message,
        assistant_response,
        store,
        llm_client,
        source_episode_id=source_episode_id,
        # Provenance: this is the conversational path, so what it stores is the
        # USER's own statement. It used to pass nothing, which left ~22% of the
        # brain with a NULL source_type -- the user's share was the bucket marked
        # "unknown" (experiments/memory_source_split/).
        source_type="user",
    )

    supplied = None
    if user_content_enabled():
        detected = detect_user_content(user_message)
        if detected is not None:
            try:
                supplied = await register_user_content(
                    detected,
                    store,
                    source_episode_id=source_episode_id,
                    embed_fn=llm_client.embed,
                    embedding_model=llm_client.embedding_model,
                )
            except Exception as exc:  # registration must not break the turn
                logger.warning("Registering user-supplied content failed: %s", exc)

    frame_ids = list(result.get("frame_ids") or [])
    if supplied and supplied.get("frame_id"):
        frame_ids.append(supplied["frame_id"])
    if frame_ids:
        await store.update_episode_frame_ids(source_episode_id, frame_ids)

    if supplied:
        # Surfaced in the same summary shape the UI already reads, so the trace
        # panel can show "registered your list" without a second vocabulary.
        result = {**result, "user_content": supplied}
    return result
