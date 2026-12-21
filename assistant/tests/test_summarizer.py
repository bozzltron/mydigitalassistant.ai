"""Tests for background conversation summarization."""

import json

import pytest

from assistant.backend.pipeline.llm_client import OllamaClient
from assistant.backend.scheduler.summarizer import Summarizer


class StubLLMClient(OllamaClient):
    """Deterministic stub for utility model summarization."""

    def __init__(self):
        super().__init__()
        self._next_summary = None
        self.last_user_prompt = ""

    def set_summary(self, summary: dict):
        self._next_summary = summary

    async def chat(
        self,
        messages,
        model=None,
        temperature=0.7,
        format=None,
        stream=False,
        think=None,
        num_predict=None,
        num_ctx=None,
        tools=None,
    ):
        from assistant.backend.pipeline.llm_client import ChatResponse
        for m in messages:
            if getattr(m, "role", None) == "user":
                self.last_user_prompt = m.content
        if self._next_summary:
            import json
            return ChatResponse(
                content=json.dumps(self._next_summary),
                model="test",
                done=True,
            )
        return ChatResponse(
            content='{"summary": "test", "key_entities": [], "open_questions": []}',
            model="test",
            done=True,
        )

    async def embed(self, text, model=None):
        """Deterministic vector; the base class would POST to Ollama and retry.

        The summarizer embeds the summary frame it creates (`embed_one`), so a stub
        without this method made each of these tests spend ~1.5s on real connection
        attempts against `127.0.0.1:11434` — a hidden network dependency and the
        slowest thing in the file.
        """
        from assistant.backend.pipeline.llm_client import EmbeddingResponse

        return EmbeddingResponse(embedding=[0.1] * 768, model=model or "stub")


class EmbeddingStubLLMClient(StubLLMClient):
    """Stub whose `embed_one` returns a bare vector, matching real usage.

    `embed` returns an `EmbeddingResponse`, exactly as `OllamaClient` does. The
    summarizer used to hand `embed` to `embed_frames`, which expected `list[float]`
    and raised inside `json.dumps`; `embed_frames` swallowed it per frame, so the
    summary frame was created with no embedding and only a warning was logged.
    """

    async def embed_one(self, text: str) -> list[float]:
        return [0.1] * 768

    async def embed(self, text, model=None):
        from assistant.backend.pipeline.llm_client import EmbeddingResponse

        return EmbeddingResponse(embedding=[0.1] * 768, model=model or "stub")


@pytest.mark.asyncio
async def test_summarizer_creates_frame(store, tmp_path):
    """Summarizer creates a new summary frame for a session with enough turns."""
    from assistant.backend.config import settings

    # Override settings for test
    settings.summarization_min_turns = 3
    settings.summarization_max_chars = 4000
    settings.summarization_timeout_seconds = 60

    user = await store.create_user("testuser")
    session_id = "test_session_123"

    # Add enough episodes
    await store.create_episode(
        user.id, session_id, "user", "Hello, I want to research festivals", frame_ids=[]
    )
    await store.create_episode(
        user.id, session_id, "assistant", "Sure, let me help", frame_ids=[]
    )
    await store.create_episode(
        user.id, session_id, "user", "Focus on Texas indie festivals", frame_ids=[]
    )
    await store.create_episode(
        user.id, session_id, "assistant", "Found several options", frame_ids=[]
    )
    await store.create_episode(
        user.id, session_id, "user", "Let's write a bio", frame_ids=[]
    )

    llm = StubLLMClient()
    llm.set_summary({
        "summary": "User researched Texas indie festivals and started bio draft",
        "key_entities": ["Texas", "festivals", "indie"],
        "open_questions": ["Which festivals have open applications?"]
    })
    summarizer = Summarizer(store=store, llm_client=llm)

    result = await summarizer.summarize_session(session_id, user.id)

    assert result is not None
    assert result.created is True
    assert result.turn_count == 5
    assert "Texas" in result.summary
    assert "festivals" in result.key_entities


@pytest.mark.asyncio
async def test_summarizer_updates_existing_frame(store, tmp_path):
    """Summarizer updates existing summary frame instead of creating duplicate."""
    from assistant.backend.config import settings

    settings.summarization_min_turns = 3

    user = await store.create_user("testuser2")
    session_id = "update_test"

    # Add episodes
    for i in range(5):
        await store.create_episode(user.id, session_id, "user", f"Message {i}", frame_ids=[])

    # First summarization
    summarizer = Summarizer(store=store, llm_client=StubLLMClient())
    summarizer.llm_client.set_summary({
        "summary": "First summary",
        "key_entities": ["test"],
        "open_questions": []
    })

    result1 = await summarizer.summarize_session(session_id, user.id)
    assert result1 is not None
    assert result1.created is True

    # Add more episodes
    for i in range(3):
        await store.create_episode(user.id, session_id, "user", f"More {i}", frame_ids=[])

    # Second summarization (should update)
    summarizer.llm_client.set_summary({
        "summary": "Updated summary with more content",
        "key_entities": ["test", "more"],
        "open_questions": []
    })

    result2 = await summarizer.summarize_session(session_id, user.id)
    assert result2 is not None
    assert result2.created is False
    assert "Updated summary" in result2.summary


@pytest.mark.asyncio
async def test_summarizer_skips_insufficient_turns(store, tmp_path):
    """Summarizer skips sessions with insufficient turns."""
    from assistant.backend.config import settings

    settings.summarization_min_turns = 10

    user = await store.create_user("testuser3")
    session_id = "short_session"

    # Only 3 turns - below minimum
    await store.create_episode(user.id, session_id, "user", "Hi", frame_ids=[])
    await store.create_episode(user.id, session_id, "assistant", "Hello", frame_ids=[])
    await store.create_episode(user.id, session_id, "user", "Bye", frame_ids=[])

    summarizer = Summarizer(store=store, llm_client=StubLLMClient())

    result = await summarizer.summarize_session(session_id, user.id)

    assert result is None


@pytest.mark.asyncio
async def test_summarizer_stores_embedding_for_summary_frame(store):
    """Regression: a summary frame must actually get its embedding stored.

    Before the fix the summarizer passed `llm_client.embed` (which returns an
    `EmbeddingResponse`) where `embed_frames` wanted `list[float]`. `json.dumps`
    rejected it for every frame, the failure was swallowed, and the frame was
    left unindexed — the "stored 0 of 1" warning in the live logs.
    """
    from assistant.backend.config import settings

    settings.summarization_min_turns = 3

    user = await store.create_user("embeduser")
    session_id = "embed_session"
    for i in range(4):
        await store.create_episode(user.id, session_id, "user", f"Message {i}", frame_ids=[])

    summarizer = Summarizer(store=store, llm_client=EmbeddingStubLLMClient())
    summarizer.llm_client.set_summary(
        {"summary": "A summary", "key_entities": [], "open_questions": []}
    )

    result = await summarizer.summarize_session(session_id, user.id)
    assert result is not None

    frame = await store.get_frame_by_name(f"conversation_summary_{session_id}")
    assert frame is not None
    chunks = await store.count_frame_embedding_chunks(frame.id, settings.embedding_model)
    assert chunks >= 1, "summary frame was created without an embedding"


def test_refresh_current_summary_uses_the_recent_tail_not_the_opening():
    """Manual refresh (no pending episodes) reads the recent tail + prior summary.

    Full summarization now covers every unsummarized episode in chunks (H11); this
    helper is only used by `_refresh_current_summary` when nothing is pending.
    """
    from types import SimpleNamespace

    from assistant.backend.config import settings
    from assistant.backend.scheduler.summarizer import Summarizer

    original = settings.summarization_max_chars
    settings.summarization_max_chars = 60
    try:
        episodes = [
            SimpleNamespace(role="user", content=f"turn {i} " + "x" * 20)
            for i in range(20)
        ]
        text = Summarizer(store=None, llm_client=None)._recent_episodes_text(episodes)
    finally:
        settings.summarization_max_chars = original

    assert "turn 19" in text  # the most recent turn is kept
    assert "turn 0 " not in text  # the opening is dropped to fit


class ChunkRecordingLLM(EmbeddingStubLLMClient):
    """Records every summary prompt and echoes fact markers it sees."""

    def __init__(self, fail_on_call: int | None = None):
        super().__init__()
        self.prompts: list[str] = []
        self.fail_on_call = fail_on_call
        self.calls = 0

    async def chat(
        self,
        messages,
        model=None,
        temperature=0.7,
        format=None,
        stream=False,
        think=None,
        num_predict=None,
        num_ctx=None,
        tools=None,
    ):
        from assistant.backend.pipeline.llm_client import ChatResponse

        self.calls += 1
        if self.fail_on_call == self.calls:
            return ChatResponse(content="", model="test", done=True)
        prompt = next(
            (m.content for m in messages if getattr(m, "role", None) == "user"), ""
        )
        self.prompts.append(prompt)
        markers = [
            marker
            for marker in ("EARLY_FACT", "MIDDLE_FACT", "LATE_FACT")
            if marker in prompt
        ]
        summary = "Summary: " + " ".join(markers) if markers else "Summary: filler"
        return ChatResponse(
            content=json.dumps(
                {"summary": summary, "key_entities": ["Atlas"], "open_questions": []}
            ),
            model="test",
            done=True,
        )


@pytest.mark.asyncio
async def test_long_session_summarizes_every_chunk_not_only_recent_tail(store, monkeypatch):
    """H11 regression: a long session must cover its opening and middle.

    The recent-tail-only summarizer dropped early facts on 50/100-turn threads
    while recording turn_count as the whole session, so the scheduler never
    revisited the skipped turns.
    """
    from assistant.backend.config import settings

    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_chars", 260)

    user = await store.create_user("longsession")
    session_id = "long-session"
    markers = {
        0: "EARLY_FACT budget is 42000.",
        15: "MIDDLE_FACT launch city is Reykjavik.",
        29: "LATE_FACT review is Thursday.",
    }
    for i in range(30):
        content = markers.get(i, f"filler turn {i} with enough text to consume budget")
        await store.create_episode(
            user.id, session_id, "user" if i % 2 == 0 else "assistant", content
        )

    llm = ChunkRecordingLLM()
    result = await Summarizer(store=store, llm_client=llm).summarize_session(
        session_id, user.id
    )
    assert result is not None
    assert result.created is True

    # The session was split into multiple bounded chunks and every chunk was
    # summarized in order, including the opening and middle.
    assert len(llm.prompts) > 1
    assert "EARLY_FACT" in llm.prompts[0]
    assert "LATE_FACT" not in llm.prompts[0]
    assert "LATE_FACT" in llm.prompts[-1]

    episodes = await store.get_episodes_for_session(session_id, user_id=user.id)
    slots = await store.get_conversation_summary_slots(session_id, user.id)
    assert slots["turn_count"] == "30"
    assert slots["total_turns"] == "30"
    assert slots["summarized_through_episode_id"] == str(episodes[-1].id)
    assert result.turn_count == 30
    assert result.total_turns == 30
    assert result.summarized_through_episode_id == episodes[-1].id
    assert "EARLY_FACT" in slots["summary"]
    assert "MIDDLE_FACT" in slots["summary"]
    assert "LATE_FACT" in slots["summary"]


@pytest.mark.asyncio
async def test_summary_watermark_resumes_with_only_new_episodes(store, monkeypatch):
    """A stored watermark means the next pass reads only unsummarized turns."""
    from assistant.backend.config import settings

    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_chars", 4000)

    user = await store.create_user("watermarkuser")
    session_id = "watermark-session"
    for i in range(4):
        await store.create_episode(user.id, session_id, "user", f"old-{i}")

    llm = ChunkRecordingLLM()
    summarizer = Summarizer(store=store, llm_client=llm)
    first = await summarizer.summarize_session(session_id, user.id)
    assert first is not None
    first_eps = await store.get_episodes_for_session(session_id, user_id=user.id)
    assert first.summarized_through_episode_id == first_eps[-1].id

    for i in range(2):
        await store.create_episode(user.id, session_id, "user", f"new-{i}")

    second = await summarizer.summarize_session(session_id, user.id)
    assert second is not None
    assert "new-0" in llm.prompts[-1]
    assert "new-1" in llm.prompts[-1]
    assert "old-0" not in llm.prompts[-1]
    all_eps = await store.get_episodes_for_session(session_id, user_id=user.id)
    assert second.turn_count == 6
    assert second.total_turns == 6
    assert second.summarized_through_episode_id == all_eps[-1].id
    slots = await store.get_conversation_summary_slots(session_id, user.id)
    assert slots["turn_count"] == "6"
    assert slots["total_turns"] == "6"
    assert slots["summarized_through_episode_id"] == str(all_eps[-1].id)


@pytest.mark.asyncio
async def test_summary_respects_the_configured_output_cap(store, monkeypatch):
    """Folding chunks must not grow the stored summary beyond the cap."""
    from assistant.backend.config import settings

    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_chars", 80)

    user = await store.create_user("capuser")
    session_id = "cap-session"
    for i in range(4):
        await store.create_episode(user.id, session_id, "user", f"m{i}")

    llm = StubLLMClient()
    llm.set_summary({"summary": "x" * 500, "key_entities": [], "open_questions": []})
    result = await Summarizer(store=store, llm_client=llm).summarize_session(
        session_id, user.id
    )
    assert result is not None
    assert len(result.summary) <= 80
    assert result.summary.endswith("…")


@pytest.mark.asyncio
async def test_partial_chunk_failure_saves_watermark_and_resumes(store, monkeypatch):
    """A failed later chunk persists the last good chunk and resumes from it."""
    from assistant.backend.config import settings

    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_chars", 260)

    user = await store.create_user("partialuser")
    session_id = "partial-session"
    for i in range(6):
        marker = "EARLY_FACT " if i == 0 else ("LATE_FACT " if i == 5 else "")
        await store.create_episode(
            user.id, session_id, "user",
            f"{marker}filler turn {i} with enough text to fill the chunk budget",
        )

    llm = ChunkRecordingLLM(fail_on_call=2)
    summarizer = Summarizer(store=store, llm_client=llm)
    first = await summarizer.summarize_session(session_id, user.id)
    assert first is not None
    episodes = await store.get_episodes_for_session(session_id, user_id=user.id)
    assert 0 < first.turn_count < 6
    assert first.total_turns == 6
    assert first.summarized_through_episode_id == episodes[first.turn_count - 1].id
    assert "EARLY_FACT" in first.summary
    assert "LATE_FACT" not in first.summary
    slots = await store.get_conversation_summary_slots(session_id, user.id)
    assert slots["turn_count"] == str(first.turn_count)
    assert slots["total_turns"] == "6"
    assert slots["summarized_through_episode_id"] == str(
        episodes[first.turn_count - 1].id
    )

    # Resume: only the unsummarized chunk is read, and the prior summary is kept.
    llm.fail_on_call = None
    llm.calls = 0
    llm.prompts.clear()
    second = await summarizer.summarize_session(session_id, user.id)
    assert second is not None
    assert "LATE_FACT" in llm.prompts[-1]
    assert "EARLY_FACT" not in llm.prompts[-1]
    assert second.turn_count == 6
    assert second.total_turns == 6
    assert second.summarized_through_episode_id == episodes[-1].id
    assert "EARLY_FACT" in second.summary
    assert "LATE_FACT" in second.summary


@pytest.mark.asyncio
async def test_summarizer_times_out_a_stalled_utility_call(store, monkeypatch):
    """SUMMARIZATION_TIMEOUT_SECONDS is enforced on the utility call."""
    import asyncio

    from assistant.backend.config import settings

    class SlowLLM(EmbeddingStubLLMClient):
        async def chat(self, *args, **kwargs):
            await asyncio.sleep(1)

    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_timeout_seconds", 0.01)

    user = await store.create_user("timeoutuser")
    session_id = "timeout-session"
    for i in range(4):
        await store.create_episode(user.id, session_id, "user", f"m{i}")

    result = await Summarizer(store=store, llm_client=SlowLLM()).summarize_session(
        session_id, user.id
    )
    assert result is None


@pytest.mark.asyncio
async def test_run_summarization_revisits_legacy_summary_without_watermark(
    store, monkeypatch
):
    """Old summary frames without a watermark are treated as stale, not current."""
    from types import SimpleNamespace

    from assistant.backend.config import settings
    from assistant.backend.scheduler.runner import _run_summarization

    monkeypatch.setattr(settings, "summarization_enabled", True)
    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_sessions_per_run", 5)

    llm = EmbeddingStubLLMClient()
    orchestrator = SimpleNamespace(llm_client=llm)
    user = await store.create_user("legacy_summary_user")
    session_id = "legacy-summary"
    await store.create_session_if_missing(session_id, user.id)
    for i in range(4):
        await store.create_episode(user.id, session_id, "user", f"m{i}")

    # Simulate the pre-fix frame: claims all 4 turns but has no watermark.
    frame = await store.create_frame(
        name=f"conversation_summary_{session_id}",
        type="conversation_summary",
        confidence=0.8,
        owner_user_id=user.id,
        source_type="summarization",
        source_reliability=0.8,
    )
    await store.set_derived_slot(
        frame_id=frame.id, key="summary", value="LEGACY", source_type="summarization"
    )
    await store.set_derived_slot(
        frame_id=frame.id, key="turn_count", value="4", source_type="summarization"
    )

    await _run_summarization(store, orchestrator)

    slots = await store.get_conversation_summary_slots(session_id, user.id)
    episodes = await store.get_episodes_for_session(session_id, user_id=user.id)
    assert slots["summary"] != "LEGACY"
    assert slots["summarized_through_episode_id"] == str(episodes[-1].id)
    assert slots["turn_count"] == "4"
    assert slots["total_turns"] == "4"


@pytest.mark.asyncio
async def test_run_summarization_uses_watermark_not_turn_count(store, monkeypatch):
    """A frame claiming all turns but with an older watermark is still stale."""
    from types import SimpleNamespace

    from assistant.backend.config import settings
    from assistant.backend.scheduler.runner import _run_summarization

    monkeypatch.setattr(settings, "summarization_enabled", True)
    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_sessions_per_run", 5)

    llm = EmbeddingStubLLMClient()
    orchestrator = SimpleNamespace(llm_client=llm)
    user = await store.create_user("watermark_runner_user")
    session_id = "watermark-runner"
    await store.create_session_if_missing(session_id, user.id)
    episodes = [
        await store.create_episode(user.id, session_id, "user", f"m{i}")
        for i in range(5)
    ]
    frame = await store.create_frame(
        name=f"conversation_summary_{session_id}",
        type="conversation_summary",
        confidence=0.8,
        owner_user_id=user.id,
        source_type="summarization",
        source_reliability=0.8,
    )
    for key, value in {
        "summary": "MARKER",
        "turn_count": "5",
        "total_turns": "5",
        "summarized_through_episode_id": str(episodes[2].id),
    }.items():
        await store.set_derived_slot(
            frame_id=frame.id, key=key, value=value, source_type="summarization"
        )

    await _run_summarization(store, orchestrator)

    slots = await store.get_conversation_summary_slots(session_id, user.id)
    assert slots["summary"] != "MARKER"
    assert slots["summarized_through_episode_id"] == str(episodes[-1].id)


@pytest.mark.asyncio
async def test_conversation_summary_meta_reports_coverage_and_stale(store):
    """Turn meta exposes the same honest coverage state as the summary API."""
    from types import SimpleNamespace

    from assistant.backend.pipeline.orchestrator import Orchestrator

    user = await store.create_user("meta_summary_user")
    session_id = "meta-summary"
    episodes = [
        await store.create_episode(user.id, session_id, "user", f"m{i}")
        for i in range(4)
    ]
    frame = await store.create_frame(
        name=f"conversation_summary_{session_id}",
        type="conversation_summary",
        confidence=0.8,
        owner_user_id=user.id,
        source_type="summarization",
        source_reliability=0.8,
    )
    for key, value in {
        "summary": "Summary prose.",
        "turn_count": "2",
        "total_turns": "2",
        "summarized_through_episode_id": str(episodes[1].id),
    }.items():
        await store.set_derived_slot(
            frame_id=frame.id, key=key, value=value, source_type="summarization"
        )

    orchestrator = SimpleNamespace(store=store)
    meta = await Orchestrator._conversation_summary_meta(
        orchestrator, session_id, user.id
    )
    assert meta == {
        "conversation_summary": "Summary prose.",
        "conversation_summary_stale": True,
        "conversation_summary_turn_count": 2,
        "conversation_summary_total_turns": 4,
    }


@pytest.mark.asyncio
async def test_second_summary_folds_in_the_prior_summary(store):
    """Summarization is incremental: the prior summary is carried forward."""
    from assistant.backend.config import settings

    settings.summarization_min_turns = 3

    user = await store.create_user("incuser")
    session_id = "incremental_session"
    for i in range(4):
        await store.create_episode(user.id, session_id, "user", f"Message {i}", frame_ids=[])

    llm = StubLLMClient()
    llm.set_summary({"summary": "FIRST SUMMARY", "key_entities": [], "open_questions": []})
    summarizer = Summarizer(store=store, llm_client=llm)
    await summarizer.summarize_session(session_id, user.id)

    llm.set_summary({"summary": "SECOND SUMMARY", "key_entities": [], "open_questions": []})
    await summarizer.summarize_session(session_id, user.id)

    assert "FIRST SUMMARY" in llm.last_user_prompt


@pytest.mark.asyncio
async def test_existing_summary_reads_the_stored_prose(store):
    from assistant.backend.config import settings

    settings.summarization_min_turns = 3

    user = await store.create_user("readuser")
    session_id = "read_session"
    for i in range(4):
        await store.create_episode(user.id, session_id, "user", f"Message {i}", frame_ids=[])

    summarizer = Summarizer(store=store, llm_client=StubLLMClient())
    summarizer.llm_client.set_summary(
        {"summary": "STORED PROSE", "key_entities": [], "open_questions": []}
    )
    await summarizer.summarize_session(session_id, user.id)

    assert await summarizer._existing_summary(session_id, user.id) == "STORED PROSE"
    assert await summarizer._existing_summary("no_such_session", user.id) is None


@pytest.mark.asyncio
async def test_run_summarization_prefers_missing_over_newest(store, monkeypatch):
    """B-53: the per-run cap must go to missing/stale summaries first.

    `get_sessions_for_user` is last-activity order, so the newest five were
    re-summarized every six hours while older sessions with no summary at all were
    never reached.
    """
    from types import SimpleNamespace

    from assistant.backend.config import settings
    from assistant.backend.scheduler.runner import _run_summarization
    from assistant.backend.scheduler.summarizer import Summarizer

    monkeypatch.setattr(settings, "summarization_enabled", True)
    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_sessions_per_run", 1)

    llm = EmbeddingStubLLMClient()
    orchestrator = SimpleNamespace(llm_client=llm)
    user = await store.create_user("b53_user")

    async def make_session(session_id, when):
        await store.create_session_if_missing(session_id, user.id)
        for i in range(3):
            await store.create_episode(
                user.id, session_id, "user" if i % 2 == 0 else "assistant",
                f"message {i}", frame_ids=[],
            )
        async with store._connect() as db:
            await db.execute(
                "UPDATE episodes SET timestamp = ? WHERE session_id = ?",
                (when, session_id),
            )
            await db.commit()

    await make_session("s-old", "2026-12-01 10:00:00")
    await make_session("s-new", "2026-12-14 10:00:00")

    # The newest session is already current.
    summarizer = Summarizer(store=store, llm_client=llm)
    assert await summarizer.summarize_session("s-new", user.id) is not None
    assert await store.get_conversation_summary_slots("s-new", user.id)

    # Cap = 1. The old order (last-activity DESC) spent it on s-new; the fix
    # spends it on s-old, which has no summary at all.
    await _run_summarization(store, orchestrator)

    assert await store.get_conversation_summary_slots("s-old", user.id), (
        "the missing summary was not created; the cap went to the newest session"
    )


@pytest.mark.asyncio
async def test_run_summarization_skips_a_current_summary(store, monkeypatch):
    """A current summary must not be re-done just because it is the newest."""
    from types import SimpleNamespace

    from assistant.backend.config import settings
    from assistant.backend.scheduler.runner import _run_summarization
    from assistant.backend.scheduler.summarizer import Summarizer

    monkeypatch.setattr(settings, "summarization_enabled", True)
    monkeypatch.setattr(settings, "summarization_min_turns", 3)
    monkeypatch.setattr(settings, "summarization_max_sessions_per_run", 5)

    llm = EmbeddingStubLLMClient()
    orchestrator = SimpleNamespace(llm_client=llm)
    user = await store.create_user("b53_current")
    await store.create_session_if_missing("s-only", user.id)
    for i in range(3):
        await store.create_episode(user.id, "s-only", "user", f"m{i}", frame_ids=[])

    assert await Summarizer(store=store, llm_client=llm).summarize_session(
        "s-only", user.id
    ) is not None

    # Mark the stored summary. If a second run re-summarizes a session that is
    # already current, the marker is overwritten with the stub's "test".
    frame = await store.get_frame_by_name("conversation_summary_s-only")
    await store.set_derived_slot(
        frame_id=frame.id, key="summary", value="MARKER", source_type="summarization"
    )

    await _run_summarization(store, orchestrator)

    slots = await store.get_conversation_summary_slots("s-only", user.id)
    assert slots["summary"] == "MARKER", "a current summary was re-summarized"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
