"""B-50: a revision must carry the source's default reliability, not NULL/0.5.

`upsert_slot` applied `default_source_reliability(source_type)` only on insert. On a
differing-value update it passed the raw `source_reliability=None` into `revise`,
which defaulted that side to 0.5 — so a `user` fact revised without an explicit
reliability was compared as if it were as weak as a search result, and the winner
was saved with NULL reliability. The 2026-10-26 audit measured 12 current `user`
slots with NULL reliability and 143/958 conflicts with NULL new reliability.
"""

from __future__ import annotations

import pytest

from assistant.backend.memory.store import MemoryStore


@pytest.mark.asyncio
async def test_user_revision_records_and_stores_the_default_reliability(store: MemoryStore):
    frame = await store.create_frame(name="b50_place", type="entity", source_type="user")
    await store.upsert_slot(frame.id, "location", "Austin", source_type="user")

    # A revision with no explicit reliability: source_type is the provenance.
    await store.upsert_slot(frame.id, "location", "Portland", source_type="user")

    slot = await store.get_slot(frame.id, "location")
    assert slot is not None
    assert slot.value == "Portland"
    assert slot.source_reliability == pytest.approx(0.95), (
        "the user's fact was saved with the wrong reliability"
    )

    conflicts = await store.get_conflicts_for_frame(frame.id)
    assert conflicts, "a differing value must be recorded as a conflict"
    latest = conflicts[-1]
    assert latest.new_source_reliability == pytest.approx(0.95), (
        "the decision ran on 0.5 instead of the source default"
    )


@pytest.mark.asyncio
async def test_a_user_revision_still_beats_a_search_value(store: MemoryStore):
    """The user-vs-search rung, with the source default now actually supplied."""
    frame = await store.create_frame(name="b50_city", type="entity", source_type="user")
    await store.upsert_slot(frame.id, "city", "Austin", source_type="user")
    await store.upsert_slot(frame.id, "city", "Boston", source_type="search")

    slot = await store.get_slot(frame.id, "city")
    assert slot is not None
    assert slot.value == "Austin", "a search value overwrote the user's own fact"

    conflicts = await store.get_conflicts_for_frame(frame.id)
    latest = conflicts[-1]
    assert latest.new_source_reliability == pytest.approx(0.5)
    assert latest.existing_source_reliability == pytest.approx(0.95)


@pytest.mark.asyncio
async def test_an_explicit_reliability_is_still_honoured(store: MemoryStore):
    """The effective value is the explicit one when given — no default override."""
    frame = await store.create_frame(name="b50_explicit", type="entity", source_type="user")
    await store.upsert_slot(
        frame.id, "city", "Austin", source_type="user", source_reliability=0.6
    )
    slot = await store.get_slot(frame.id, "city")
    assert slot is not None
    assert slot.source_reliability == pytest.approx(0.6)
