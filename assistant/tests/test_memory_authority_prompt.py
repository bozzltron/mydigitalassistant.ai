"""Memory is the current state; the transcript is history (B-47).

Measured 2026-12-13: with the store holding exactly one value —
`spare_key.location = brass tin` — "Where is my spare key?" was answered
"Based on my memory, your spare key is in the green box", then hedged about a
"back-and-forth in our conversation history". No frame anywhere held "green box";
the model had re-read the transcript, preferred an older message, and presented it
as memory.

The introspective branch of the prompt was instructing that: "prefer citing
episode content over slot values". An episode is what was said, a slot is what was
concluded after the contradiction was resolved — so that line asked the model to
prefer the superseded value.

These pin the rule and the removal of the instruction that caused it. Whether the
model obeys is not unit-testable; the pipeline harness measures that, and this
only makes sure the prompt still says the right thing.
"""

from __future__ import annotations

from assistant.backend.pipeline.llm_client import build_system_prompt


def test_the_prompt_states_that_memory_outranks_the_transcript():
    prompt = build_system_prompt("MEMORY", "functional")
    assert "Memory is the current state; the transcript is history" in prompt
    assert "not something to offer the user as equally current" in prompt
    assert "Do not re-derive which statement is the latest" in prompt


def test_the_rule_is_in_the_introspective_prompt_too():
    """The failing turn was a memory question, which routes introspective."""
    prompt = build_system_prompt("MEMORY", "introspective")
    assert "Memory is the current state; the transcript is history" in prompt


def test_the_prompt_no_longer_prefers_episodes_over_slot_values():
    """The exact instruction that produced the wrong answer."""
    for task_type in ("functional", "introspective"):
        prompt = build_system_prompt("MEMORY", task_type)
        assert "prefer citing episode content over slot values" not in prompt

    introspective = build_system_prompt("MEMORY", "introspective")
    assert "Cite the frame/slot that holds the CURRENT value" in introspective
    assert "must never be presented over a" in introspective


def test_the_rule_can_be_switched_off_for_a_measurement():
    """Same escape hatch the time rule has, so its effect can be measured."""
    with_rule = build_system_prompt("MEMORY", "functional")
    without = build_system_prompt("MEMORY", "functional", include_memory_authority_rule=False)
    assert "Memory is the current state" in with_rule
    assert "Memory is the current state" not in without
    assert "as of YYYY-MM-DD" in without, "only that one paragraph is optional"
