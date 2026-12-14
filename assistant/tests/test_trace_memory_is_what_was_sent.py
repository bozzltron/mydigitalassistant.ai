"""B-54: the trace and footer describe the memory that reached the model.

`memory_context.formatted` was set by the retriever and never updated when the
memory section was budgeted or refitted to fit the prompt cap, so
`MetaEvent.memory_context` and the "answered from N facts" footer reported the
candidate set rather than what the model was shown.
"""

from __future__ import annotations

import pytest

from assistant.backend.config import settings
from assistant.backend.memory.models import Frame, Slot
from assistant.backend.memory.retrieval import (
    MemoryContext,
    RetrievedFrame,
    Retriever,
    format_memory_context,
)
from assistant.backend.pipeline.orchestrator import (
    Orchestrator,
    OrchestratorDeps,
)
from assistant.backend.pipeline.reasoner import Action, MemorySufficiency, Plan


def _context(n: int = 6) -> MemoryContext:
    frames = []
    for i in range(n):
        frame = Frame(id=i + 1, name=f"frame_{i}", type="entity", confidence=0.9)
        slots = [
            Slot(
                id=i * 10 + j,
                frame_id=i + 1,
                key=f"key_{j}",
                value="v" * 120,
                confidence=0.9,
            )
            for j in range(3)
        ]
        frames.append(
            RetrievedFrame(
                frame=frame,
                slots=slots,
                associations=[],
                relevance=0.9 - i * 0.05,
                source="direct_match",
            )
        )
    ctx = MemoryContext(query="q", retrieved_frames=frames, recent_episodes=[], formatted="")
    ctx.formatted = format_memory_context(ctx)
    return ctx


def _orchestrator(store, stub_llm, stub_search) -> Orchestrator:
    return Orchestrator(
        deps=OrchestratorDeps(
            store=store,
            retriever=Retriever(store=store, llm_client=stub_llm),
            llm_client=stub_llm,
            search_tool=stub_search,
        )
    )


@pytest.mark.asyncio
async def test_assembling_the_prompt_reports_only_what_fit(
    store, stub_llm, stub_search, monkeypatch
):
    """The initial budget drops frames; the context must lose them too."""
    ctx = _context(6)
    assert len(ctx.retrieved_frames) == 6
    assert "frame_5" in ctx.formatted

    # A cap below the prompt overhead makes the memory budget zero. The first
    # frame is always admitted; the rest do not fit.
    monkeypatch.setattr(settings, "max_system_prompt_chars", 100)
    orch = _orchestrator(store, stub_llm, stub_search)
    plan = Plan(action=Action.ANSWER, sufficiency=MemorySufficiency.HIGH)

    await orch._assemble_prompt(plan, ctx, "functional")

    assert len(ctx.retrieved_frames) == 1, "the trace still reports dropped frames"
    assert "frame_0" in ctx.formatted
    assert "frame_5" not in ctx.formatted, "a frame the model never saw is in the trace"


def test_the_refit_reports_only_what_fit_after_it(store, stub_llm, stub_search, monkeypatch):
    """The refit can drop more than the first budget did; write that back too."""
    ctx = _context(6)
    orch = _orchestrator(store, stub_llm, stub_search)
    monkeypatch.setattr(settings, "max_system_prompt_chars", 1500)

    prompt_with_memory = "P" * 1000
    final_prompt = prompt_with_memory + "S" * 600  # 1600 > cap 1500 -> refit runs

    rebuilt, _truncated = orch._fit_prompt_to_cap(
        prompt_with_memory, final_prompt, ctx, "functional", "", ""
    )

    assert isinstance(rebuilt, str)
    assert len(ctx.retrieved_frames) == 1, "the trace still reports frames the refit dropped"
    assert "frame_0" in ctx.formatted
    assert "frame_5" not in ctx.formatted
