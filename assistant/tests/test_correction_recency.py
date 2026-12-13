"""B-46: a correction by the same speaker wins on recency, not on confidence.

Measured 2026-12-12: told the spare key was in the blue drawer, then the green box,
then the brass tin, the brain answered "blue drawer" every time and cited
`confidence 0.65 for location, 0.50 for ...`. The first value was promoted by
REPEAT_DISCOUNT — the assistant's own reply counts as a second sighting of the
same fact — so a correction stated once could never out-score it.

The rule now: when both the standing value and the new one come from the user,
the newer one is a correction and wins. A competing *source* is still judged on
reliability and confidence, unchanged.
"""

import pytest

from assistant.backend.memory.belief_revision import revise
from assistant.backend.memory.confidence import ConflictResolution
from assistant.backend.memory.store import MemoryStore

USER = "user"
CORRECTION = "user_correction"


def slot(value: str, source: str = USER, confidence: float = 0.65) -> dict:
    return {
        "value": value,
        "confidence": confidence,
        "source_reliability": 0.95,
        "priority": 0.5,
        "source_type": source,
    }


class TestTheRule:
    def test_a_user_correction_wins_over_a_promoted_earlier_value(self):
        """The measured case: 0.65 standing value against a 0.5-corrected one."""
        result = revise(
            existing_slot=slot("blue drawer", confidence=0.65),
            new_value="brass tin",
            source_type=USER,
            new_source_reliability=0.95,
            new_priority=0.5,
        )
        assert result.conflict is True
        assert result.resolution == ConflictResolution.NEW_WINS
        assert result.new_value == "brass tin"

    def test_user_and_user_correction_are_the_same_speaker(self):
        result = revise(
            existing_slot=slot("blue drawer", source=CORRECTION),
            new_value="brass tin",
            source_type=USER,
            new_source_reliability=0.95,
            new_priority=0.5,
        )
        assert result.resolution == ConflictResolution.NEW_WINS

    def test_a_competing_source_is_still_judged_on_merit(self):
        """A search result must not overwrite a user's fact just by being newer."""
        result = revise(
            existing_slot=slot("blue drawer", source=USER, confidence=0.65),
            new_value="green box",
            source_type="search",
            new_source_reliability=0.5,
            new_priority=0.5,
        )
        assert result.resolution == ConflictResolution.EXISTING_WINS
        assert result.new_value == "blue drawer", "the user's value stands"

    def test_a_more_reliable_source_still_wins_over_the_user(self):
        """The authority rule is about the same speaker, not about recency in general."""
        result = revise(
            existing_slot=slot("blue drawer", source="search", confidence=0.5),
            new_value="brass tin",
            source_type="manual_override",
            new_source_reliability=1.0,
            new_priority=0.5,
        )
        assert result.resolution == ConflictResolution.NEW_WINS


@pytest.mark.asyncio
async def test_three_statements_end_with_the_third(store: MemoryStore):
    """The falsifier from the experiment, at the store: recall returns the third."""
    frame = await store.create_frame(
        name="spare_key_location", type="entity", source_type=USER
    )
    for value in ("blue drawer", "green box", "brass tin"):
        await store.upsert_slot(frame.id, "location", value, source_type=USER)

    stored = await store.get_slot(frame.id, "location")
    assert stored is not None
    assert stored.value == "brass tin", "the latest statement is what recall returns"

    conflicts = await store.get_conflicts_for_frame(frame.id)
    assert len(conflicts) == 2, "each correction is recorded, not silently dropped"
    assert all(c.status == "auto_resolved" for c in conflicts)
    assert {c.resolved_value for c in conflicts} == {"green box", "brass tin"}


class TestTheProvenanceThatReachesIt:
    """The live probe wrote the same fact through two paths; they must agree.

    Statement 1 came from the extractor as `user`/0.95/priority 0.5. The follow-up
    went through the assistant's `upsert_slot` tool, which labelled it
    `conversation`, defaulted its reliability to 0.5 ("unknown", the same as a
    search result) and its priority to 0 (the forgotten floor). The correction
    therefore arrived as the least authoritative thing in the store and lost.
    """

    def test_a_conversation_write_is_the_participant_speaking(self):
        from assistant.backend.memory.confidence import default_source_reliability

        assert default_source_reliability("conversation") >= 0.9, (
            "a fact stored during the turn is the user's, not an unknown source"
        )

    def test_conversation_and_user_are_the_same_speaker(self):
        result = revise(
            existing_slot=slot("blue drawer", source=USER),
            new_value="brass tin",
            source_type="conversation",
            new_source_reliability=None,
            new_priority=0.5,
        )
        assert result.resolution == ConflictResolution.NEW_WINS

    def test_a_search_result_still_loses_to_the_user(self):
        result = revise(
            existing_slot=slot("blue drawer", source="conversation"),
            new_value="green box",
            source_type="search",
            new_source_reliability=0.5,
            new_priority=1.0,
        )
        assert result.resolution == ConflictResolution.EXISTING_WINS


def test_the_upsert_slot_tool_defaults_to_visible_rather_than_forgotten():
    """Priority 0 is FORGOTTEN_PRIORITY, so a default of 0 hid every stored fact."""
    from assistant.backend.pipeline.tools import UpsertSlotArgs

    args = UpsertSlotArgs(frame_name="spare_key", slot_key="location", slot_value="tin")
    assert args.priority == 0.5
    assert args.source_type == "conversation"



@pytest.mark.asyncio
async def test_the_extractor_is_told_to_name_the_thing_not_the_attribute():
    """Frame instability is why the correction usually had nothing to correct.

    The live probe stored the same fact on `spare_key_location`, `user_identity`
    and `location` across three statements, so two of three never met the slot
    they contradicted. The rule that prevents this has to reach the model, so
    this pins it through the real extraction call rather than by reading source.
    """
    import json
    from unittest.mock import AsyncMock

    from assistant.backend.pipeline.extractor import extract_facts

    mock_llm = AsyncMock()
    mock_llm.utility_model = "qwen2.5:3b"
    mock_llm.chat.return_value.content = json.dumps({"slots": [], "associations": []})

    await extract_facts("Remember my spare key is in the blue drawer.", "Got it.", mock_llm)

    messages = mock_llm.chat.call_args.args[0]
    prompt = "\n".join(m.content for m in messages if m.role == "system")
    assert "names the THING the fact is about" in prompt
    assert '"spare_key", "key": "location"' in prompt, (
        "the counter-example must be concrete, because that is the case that failed"
    )
    assert '"object"' in prompt and '"location"' in prompt, (
        "the observed bare-type frames must be named as forbidden"
    )


@pytest.mark.asyncio
async def test_the_correction_prompt_does_not_read_a_possessive_as_the_user():
    """B-47: "my spare key is in the green box" was filed as the USER's location.

    The live probe wrote it twice: once correctly onto `spare_key.location`, and
    once onto `user_identity.location` as though the owner had said where they
    are. Recall then answered "green box". `route_correction` maps subject "user"
    onto the identity frame, so the subject judgement is the whole decision and
    it is the model's — the rule has to reach it.
    """
    import json
    from unittest.mock import AsyncMock

    from assistant.backend.pipeline.extractor import extract_correction

    mock_llm = AsyncMock()
    mock_llm.utility_model = "qwen2.5:3b"
    mock_llm.chat.return_value.content = json.dumps(
        {"frame_name": None, "slot_key": None, "new_value": None, "subject": "topic"}
    )

    await extract_correction("Actually my spare key is in the green box.", mock_llm)

    messages = mock_llm.chat.call_args.args[0]
    prompt = "\n".join(m.content for m in messages if m.role == "system")
    assert "BELONGS TO" in prompt
    assert "possessive" in prompt, "the trap is the word 'my'"
    assert "my spare key is in the green box" in prompt
