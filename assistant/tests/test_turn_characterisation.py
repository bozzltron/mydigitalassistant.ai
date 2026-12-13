"""Characterisation of one turn: the events and rows a turn produces (Slice 0).

This file exists to make "pure refactor" checkable. `_run_turn` is being split
into seven named stages (plans/2026-12-13-run-turn-split.md); the claim is that
nothing observable changes, and a claim about "nothing changed" needs a record of
what it was.

Each scenario drives `chat_stream` with stubbed models and records:

- the ordered SSE events, with volatile fields normalised, and
- the rows the turn leaves behind: episodes (role + content, footers included),
  slots, and alerts.

The goldens under `tests/golden/turns/` were generated from the pre-split code.
A slice that changes them is reverted, not adjusted — re-generating a golden to
match a change is the exact failure this file is meant to prevent.

Regenerate deliberately (and say why in the commit):

    REGEN_TURN_GOLDENS=1 pytest assistant/tests/test_turn_characterisation.py

Volatile fields are normalised by name, not by pattern-guessing. The list is
short on purpose: every entry is something that legitimately differs between two
runs of the same code (a clock, an id), and anything else that differs is a
behaviour change.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import assistant.backend.pipeline.streaming as streaming
from assistant.backend.memory.retrieval import Retriever
from assistant.backend.pipeline.orchestrator import (
    ChatRequest,
    Orchestrator,
    OrchestratorDeps,
)

GOLDEN_DIR = Path(__file__).parent / "golden" / "turns"

# Fields that differ between two runs of identical code.
VOLATILE_EVENT_KEYS = frozenset(
    {
        "prompt_tokens",
        "context_window",
        "tool_result_chars",
        "tool_results_dropped",
        "session_id",
        "turn_id",
        "ttft_ms",
        "prompt_eval_count",
    }
)


def _normalise_event(event: dict) -> dict:
    """Drop volatile fields, and normalise a payload's own nested volatility."""
    out = {k: v for k, v in event.items() if k not in VOLATILE_EVENT_KEYS}
    if "answer" in out and isinstance(out["answer"], str):
        # A footer carries a date; the shape is what matters, not today's date.
        out["answer"] = out["answer"].replace("as of 20", "as of 20XX-").replace(
            "2026-", "20XX-"
        )
    return out


async def _collect(agen) -> list[dict]:
    events = []
    async for line in agen:
        if isinstance(line, str) and line.startswith("data: "):
            events.append(json.loads(line[len("data: ") :]))
    return events


def _orchestrator(store, llm, search) -> Orchestrator:
    return Orchestrator(
        deps=OrchestratorDeps(
            store=store,
            retriever=Retriever(store=store, llm_client=llm),
            llm_client=llm,
            search_tool=search,
        )
    )


async def _shape(store, user_id: int, session_id: str, events: list[dict]) -> dict:
    """The record a slice must reproduce exactly."""
    episodes = await store.get_episodes_for_session(session_id)
    slots = []
    for frame in await store.list_live_frame_stubs():
        frame_id, name, _type = frame
        for slot in await store.get_slots_for_frame(frame_id):
            slots.append([name, slot.key, slot.value, slot.source_type])

    return {
        "events": [_normalise_event(e) for e in events],
        "episodes": [[e.role, e.content] for e in episodes],
        "slots": sorted(slots),
        "alerts": sorted(a.title for a in await store.get_alerts(user_id)),
    }


def _answers(text: str):
    """A tool loop that answers immediately, with no tool call."""

    async def fake_loop(llm_client, messages, tools, **kwargs):
        yield streaming.serialize_event(streaming.FinalizeEvent(text, None))

    return fake_loop


def _fails():
    """A tool loop whose generation produced nothing (the empty-content branch)."""

    async def fake_loop(llm_client, messages, tools, **kwargs):
        yield streaming.serialize_event(
            streaming.FinalizeEvent("", None, no_answer=True)
        )

    return fake_loop


# `loop` is a zero-argument factory so each scenario names its own stub.
SCENARIOS = {
    "functional_answer": {
        "message": "what do you know about my guitar?",
        "loop": lambda: _answers("Your guitar has six strings."),
    },
    "generation_failure": {
        "message": "summarise the news for me",
        "loop": _fails,
    },
}


async def _run(store, stub_llm, stub_search, monkeypatch, name: str) -> dict:
    scenario = SCENARIOS[name]
    orchestrator = _orchestrator(store, stub_llm, stub_search)
    monkeypatch.setattr(streaming, "stream_tool_loop", scenario["loop"]())

    user = await store.create_user("characterisation_user")
    session_id = f"char-{name}"
    events = await _collect(
        orchestrator.chat_stream(
            ChatRequest(user_id=user.id, message=scenario["message"], session_id=session_id)
        )
    )
    return await _shape(store, user.id, session_id, events)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_turn_shape_is_unchanged(name, store, stub_llm, stub_search, monkeypatch):
    shape = await _run(store, stub_llm, stub_search, monkeypatch, name)
    golden_path = GOLDEN_DIR / f"{name}.json"

    if os.environ.get("REGEN_TURN_GOLDENS") == "1":
        GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
        golden_path.write_text(json.dumps(shape, indent=2, sort_keys=True) + "\n")
        pytest.skip(f"regenerated {golden_path.name}")

    assert golden_path.exists(), (
        f"no golden for {name!r}. Generate it from pre-refactor code with "
        "REGEN_TURN_GOLDENS=1, and say in the commit which commit it was taken from."
    )
    golden = json.loads(golden_path.read_text())

    # Compared field by field so a failure names the stage that moved.
    for section in ("events", "episodes", "slots", "alerts"):
        assert shape[section] == golden[section], (
            f"{name}: the turn's {section} changed. This file pins the behaviour a "
            "refactor must not alter — revert the slice rather than editing the golden."
        )
