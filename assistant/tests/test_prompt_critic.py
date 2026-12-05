"""P3 · T1: the prompt critic is a faithful rewrite, not a new task.

Two defects showed up in the first live use: the suggestion flattened a
numbered list into prose, and (separately) a thinking-capable utility model
returned empty content under a default reasoning pass. Both are pinned here.
"""

from __future__ import annotations

import json

import pytest

from assistant.backend.pipeline.llm_client import ChatResponse
from assistant.backend.pipeline.prompt_critic import SYSTEM, improve_task_prompt


class FakeLLM:
    utility_model = "fake-utility"

    def __init__(self, content: str) -> None:
        self.content = content
        self.kwargs: dict | None = None

    async def chat(self, messages, **kwargs):
        self.kwargs = kwargs
        return ChatResponse(content=self.content, model=self.utility_model, done=True)


@pytest.mark.asyncio
async def test_the_critic_preserves_a_numbered_list():
    suggestion = (
        "Check the news.\n1. Look at BBC and Reuters.\n2. Summarise AI.\n3. Include links."
    )
    content = json.dumps({"critique": "Add a time window.", "suggestion": suggestion})
    result = await improve_task_prompt(
        FakeLLM(content),
        "check the news\n1. BBC\n2. AI\n3. Links",
    )
    assert result["suggestion"] == suggestion, "the list was flattened"
    assert "1." in result["suggestion"] and "3." in result["suggestion"]


@pytest.mark.asyncio
async def test_the_critic_disables_thinking_and_asks_for_json():
    fake = FakeLLM('{"critique": "c", "suggestion": "s"}')
    await improve_task_prompt(fake, "a prompt")
    assert fake.kwargs is not None
    assert fake.kwargs["model"] == "fake-utility"
    # A thinking pass under a structured request can return empty content; the
    # extraction path already hit this on the same model.
    assert fake.kwargs["think"] is False
    assert fake.kwargs["format"] == "json"


def test_the_system_prompt_demands_structure_preservation():
    assert "numbered list stays a numbered list" in SYSTEM
    assert "Do not merge, drop or" in SYSTEM


@pytest.mark.asyncio
async def test_a_malformed_answer_is_an_error_not_an_empty_suggestion():
    with pytest.raises(ValueError):
        await improve_task_prompt(FakeLLM("not json at all"), "a prompt")
