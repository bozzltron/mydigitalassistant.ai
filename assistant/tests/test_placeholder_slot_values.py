"""A placeholder is not a fact (B-47).

Measured 2026-12-13 on dev: with `spare_key.location = "blue drawer"` stored, the
turn "Where is my spare key?" — which the assistant answered correctly — was
extracted as `spare_key.location = "unknown"` and written over the real value. The
extraction summary for that turn shows it plainly:

    {"slots_applied": 1, "conflicts_created": 1,
     "slots": [{"frame_name": "spare_key", "key": "location", "value": "unknown"}]}

The write had always been available; what made it destructive was the B-46 rule
that a same-speaker contradiction resolves on recency. Recency is right for a real
correction, so the defence has to be that "unknown" never becomes a value. That is
the same reasoning as the blank-value guard: a blank is not a fact, and neither is
the word for blank.
"""

from __future__ import annotations

import pytest

from assistant.backend.memory.store import is_placeholder_value
from assistant.backend.pipeline.extractor import (
    ExtractedSlot,
    ExtractionResult,
    apply_extraction,
)


class TestTheGuard:
    @pytest.mark.parametrize(
        "value",
        ["unknown", "Unknown", " unknown ", "TBD", "<unknown>", "not specified"],
    )
    def test_no_knowledge_words_are_recognised_everywhere(self, value):
        assert is_placeholder_value(value)

    @pytest.mark.parametrize("value", ["n/a", "N/A.", "null", "nil"])
    def test_field_markers_are_placeholders_only_from_a_model(self, value):
        """The store keeps `note = "n/a"`: that is a value a person chose."""
        assert is_placeholder_value(value, from_model=True)
        assert not is_placeholder_value(value)

    @pytest.mark.parametrize(
        "value",
        ["none", "blue drawer", "0", "no", "not sure why he left", "unknownable", "n/a note"],
    )
    def test_real_answers_are_not(self, value):
        """"none" is a real answer ("allergies: none"), so it must survive."""
        assert not is_placeholder_value(value)


class TestTheDefect:
    @pytest.mark.asyncio
    async def test_a_question_cannot_replace_a_stored_value_with_unknown(self, store):
        """The measured case, end to end through the write path."""
        extraction = ExtractionResult(
            slots=[ExtractedSlot(frame_name="spare_key", key="location", value="blue drawer")],
            associations=[],
        )
        await apply_extraction(extraction, store, source_type="user", source_reliability=0.95)
        frame = await store.get_frame_by_name("spare_key")
        assert (await store.get_slot(frame.id, "location")).value == "blue drawer"

        # The recall turn's extraction, verbatim from the live run.
        extraction = ExtractionResult(
            slots=[ExtractedSlot(frame_name="spare_key", key="location", value="unknown")],
            associations=[],
        )
        summary = await apply_extraction(
            extraction, store, source_type="user", source_reliability=0.95
        )

        assert summary["slots_applied"] == 0
        assert summary["placeholder_dropped"] == 1, "the drop must be reported, not silent"
        assert (
            await store.get_slot(frame.id, "location")
        ).value == "blue drawer", "the real value must survive a question about it"

    @pytest.mark.asyncio
    async def test_the_store_refuses_a_placeholder_from_any_writer(self, store):
        """The extraction filter covers its own path; the store must cover the rest."""
        frame = await store.create_frame(name="spare_key", type="household", source_type="user")
        await store.upsert_slot(frame.id, "location", "blue drawer", source_type="user")

        with pytest.raises(ValueError, match="placeholder"):
            await store.upsert_slot(frame.id, "location", "unknown", source_type="user")

        assert (await store.get_slot(frame.id, "location")).value == "blue drawer"

    @pytest.mark.asyncio
    async def test_a_real_correction_still_wins(self, store):
        """The guard must not blunt the B-46 rule it exists to protect."""
        extraction = ExtractionResult(
            slots=[ExtractedSlot(frame_name="spare_key", key="location", value="blue drawer")],
            associations=[],
        )
        await apply_extraction(extraction, store, source_type="user", source_reliability=0.95)
        frame = await store.get_frame_by_name("spare_key")

        extraction = ExtractionResult(
            slots=[ExtractedSlot(frame_name="spare_key", key="location", value="brass tin")],
            associations=[],
        )
        await apply_extraction(extraction, store, source_type="user", source_reliability=0.95)

        assert (await store.get_slot(frame.id, "location")).value == "brass tin"


@pytest.mark.asyncio
async def test_the_extractor_is_told_a_question_is_not_an_assertion():
    """The model produced the placeholder, so the prompt has to rule it out."""
    import json
    from unittest.mock import AsyncMock

    from assistant.backend.pipeline.extractor import extract_facts

    mock_llm = AsyncMock()
    mock_llm.utility_model = "qwen2.5:3b"
    mock_llm.chat.return_value.content = json.dumps({"slots": [], "associations": []})

    await extract_facts("Where is my spare key?", "It is in the blue drawer.", mock_llm)

    messages = mock_llm.chat.call_args.args[0]
    prompt = "\n".join(m.content for m in messages if m.role == "system")
    assert "A question is not an assertion" in prompt
    assert "NEVER emit a placeholder" in prompt
