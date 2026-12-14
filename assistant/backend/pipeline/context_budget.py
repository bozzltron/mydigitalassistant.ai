"""The per-turn context budget: how much of the window tool results may use.

The tool loop shares one window with the **fixed cost** (the system prompt, every
tool schema, the history, and the user turn) and with the **answer**. A per-item
fraction cannot see that fixed cost, so a result sized against the whole window
can overflow it. This derives the content allowance from the *measured* fixed
cost instead:

    content = window − fixed cost − reserved answer

The allowance adapts: a long history or a bigger tool set shrinks it; a short one
grows it. It is set once per turn (from the orchestrator, which is where the
components are known) and read by the tool executors while the loop runs.

Chars, not tokens: we do not tokenize locally, so ``CHARS_PER_TOKEN`` is an
estimate and the real number is Ollama's ``prompt_eval_count`` (logged per turn as
``context_usage``). See ``docs/CONTEXT_THROUGHPUT.md``.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

CHARS_PER_TOKEN = 4

# The projection constant, and why it differs from the allowance's 4: the
# allowance sizes a result, where being generous is a little extra context; the
# pre-call guard must never be generous, because the failure it prevents is a
# hard 500. Measured on live 32k turns (2026-10-24/25): 94,623 chars →
# 30,887 tokens, and 82,744 → 27,944 — i.e. 2.96–3.1 chars/token, not 4.
#
# **2.5, not 3 (B-34, measured 2026-12-14).** Those live turns were mixed prose;
# a JSON tool result tokenizes denser, and a tool result is what fills a context
# until the guard matters. Measured against Ollama with the exact shape that
# overflowed: 16,852 chars of JSON → 6,567 tokens (2.574 chars/token) and 66,006
# → 25,928 (2.548); prose of the same size → 5.65. At 3 the guard projected the
# 2026-11-04 scheduled turn at 29,796 and accepted it (limit 31,744); the real
# prompt was ~33,679 tokens — 911 over the 32,768 window — and Ollama answered
# 500 "no user query". 2.5 is the measured minimum rounded down, so the guard
# can only err towards collapsing early, never towards sending an over-window
# prompt. The cost is collapsing slightly sooner; the failure it prevents is a
# dead scheduled run.
PROJECTION_CHARS_PER_TOKEN = 2.5

# The pre-call guard's hard floor. `RESERVED_OUTPUT_TOKENS` (4096) is the quality
# target the content allowance already enforces; demanding it here would collapse
# context to preserve headroom no turn uses. The guard exists to stop the prompt
# itself crossing the window, which is what makes Ollama truncate the user turn.
MIN_GENERATION_TOKENS = 1024

# Room for the model's answer. Matches ``think_num_predict_cap`` so a thinking
# model can reason and still answer, and makes the derived allowance no larger
# than the fraction it replaces in the common case.
RESERVED_OUTPUT_TOKENS = 4096

# A read smaller than this is not worth a marker.
MIN_CONTENT_CHARS = 2_000

# Used only when no turn budget is set (a direct tool call, the CLI, tests): a
# fraction of the configured chat window, the pre-T2 behaviour.
FALLBACK_WINDOW_FRACTION = 0.35

# Fraction of the window reserved for verbatim history. History is otherwise
# bounded only by turn count (`verbatim_history_turns`), so a single huge prior
# turn -- a paste, a long answer -- was re-sent in full on every later turn and
# could exceed the window by itself.
HISTORY_WINDOW_FRACTION = 0.25


@dataclass(frozen=True)
class TurnBudget:
    """One turn's context split: window, measured fixed cost, reserved answer."""

    window_tokens: int
    fixed_cost_chars: int
    reserved_output_tokens: int = RESERVED_OUTPUT_TOKENS

    @property
    def fixed_cost_tokens(self) -> int:
        # Round up: under-counting the fixed cost over-states the allowance.
        return -(-self.fixed_cost_chars // CHARS_PER_TOKEN)

    @property
    def content_tokens(self) -> int:
        return max(
            0,
            self.window_tokens - self.fixed_cost_tokens - self.reserved_output_tokens,
        )

    @property
    def content_chars(self) -> int:
        """The characters tool results may use this turn."""
        return max(MIN_CONTENT_CHARS, self.content_tokens * CHARS_PER_TOKEN)


def measure_budget(
    window_tokens: int,
    *,
    system_prompt_chars: int = 0,
    tool_schema_chars: int = 0,
    history_chars: int = 0,
    user_message_chars: int = 0,
    reserved_output_tokens: int = RESERVED_OUTPUT_TOKENS,
) -> TurnBudget:
    """Build a turn's budget from its measured components."""
    return TurnBudget(
        window_tokens=window_tokens,
        fixed_cost_chars=(
            system_prompt_chars + tool_schema_chars + history_chars + user_message_chars
        ),
        reserved_output_tokens=reserved_output_tokens,
    )


_budget: ContextVar[TurnBudget | None] = ContextVar("turn_budget", default=None)


def set_turn_budget(budget: TurnBudget):
    """Install this turn's budget; returns a token to reset it with."""
    return _budget.set(budget)


def reset_turn_budget(token) -> None:
    _budget.reset(token)


def current_budget() -> TurnBudget | None:
    return _budget.get()


def content_char_limit() -> int:
    """The characters a content-carrying tool result may use right now.

    Uses the turn's budget when one is set; otherwise falls back to a fraction of
    the configured chat window so a direct tool call still cannot fill it.
    """
    budget = current_budget()
    if budget is not None:
        return budget.content_chars
    from assistant.backend.config import settings

    return max(
        MIN_CONTENT_CHARS,
        int(settings.chat_num_ctx * FALLBACK_WINDOW_FRACTION) * CHARS_PER_TOKEN,
    )


def history_char_limit() -> int:
    """The characters of verbatim history a turn may carry.

    History is bounded by turn count elsewhere; this bounds it by size too, so a
    single oversized prior turn cannot exceed the window on its own.
    """
    from assistant.backend.config import settings

    return int(settings.chat_num_ctx * HISTORY_WINDOW_FRACTION) * CHARS_PER_TOKEN
