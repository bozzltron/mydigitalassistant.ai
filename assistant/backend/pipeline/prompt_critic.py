"""Critique and rewrite a standing task prompt.

P3 · T1. The utility model, never the chat model: this is a small structured
rewrite off the conversation hot path. The answer must be JSON with
`critique` and `suggestion` string fields; a malformed answer is an error the
endpoint reports, not a silently empty suggestion.
"""

from __future__ import annotations

import json
import re

from assistant.backend.pipeline.llm_client import ChatMessage

SYSTEM = """You improve a standing daily task prompt for a personal assistant.
The prompt is an instruction the assistant will run unattended each morning.

The suggestion is a faithful rewrite, not a new task:
  - Keep every requirement, constraint, example and item in the original.
  - Preserve the original's structure. A numbered list stays a numbered list
    with the same items; a bullet list stays bullets. Do not merge, drop or
    reorder items, and do not flatten a list into prose.
  - Keep the user's own wording where it is already clear; tighten only what
    the critique names.
  - Add nothing the user did not ask for.
  - If the prompt is already clear, say so in critique and return it unchanged.

Return JSON with exactly two string fields:
  critique   — one or two sentences on what is vague, missing, or likely to
               produce a poor run (for example: no time window, no source, no
               definition of done, an unclear recipient).
  suggestion — the rewritten prompt, as plain text. Use real newlines for a
               list. No markdown fences, no preamble, no quotes around it."""

_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def _strip_json_fence(text: str) -> str:
    """Models sometimes wrap JSON in a markdown fence despite the instruction."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = _FENCE.sub("", stripped).strip()
    return stripped


async def improve_task_prompt(llm_client, prompt: str) -> dict[str, str]:
    response = await llm_client.chat(
        [
            ChatMessage(role="system", content=SYSTEM),
            ChatMessage(role="user", content=prompt.strip()),
        ],
        model=llm_client.utility_model,
        temperature=0.2,
        # Structured output, no reasoning pass: with `think` left to the server,
        # a thinking-capable utility model can spend the whole answer in the
        # reasoning channel and return empty content (the app's client splits
        # <think> out). The same trap extraction hit on this model.
        think=False,
        format="json",
    )
    text = _strip_json_fence(response.content or "")
    if not text:
        raise ValueError("the model returned nothing")
    data = json.loads(text)
    critique = data.get("critique")
    suggestion = data.get("suggestion")
    if not isinstance(critique, str) or not isinstance(suggestion, str):
        raise ValueError("the model did not return critique/suggestion strings")
    if not suggestion.strip():
        raise ValueError("the model returned an empty suggestion")
    return {"critique": critique.strip(), "suggestion": suggestion.strip()}
