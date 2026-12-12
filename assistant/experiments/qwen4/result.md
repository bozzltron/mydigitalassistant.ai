# Result: Does qwen4 replace anything in the fleet?

Run 2026-12-12 on the owner's M4 Pro (48 GB). Harness: `harness.py`, 21 tool
schemas from `builtin_tools()`, temperature 0, one run per prompt.

## Scope, decided by fact before measuring

`qwen4` ships as one model — `35b-a3b`, a 35B mixture-of-experts with 3B active.
There is no small qwen4 and no qwen4 embedding model, so it could only contest
the two large roles. Then the memory arithmetic removed one:

| role | incumbent | verdict before any quality run |
|---|---|---|
| chat / tools (warm) | `qwen3.5:9b` | out — a 36 GB model cannot sit in the warm set beside chat, utility, embedding and decision |
| MAX (on demand) | `qwen3.8:27b` | **the contest** |
| extraction, decision, embeddings | 4B / 0.8B / 0.6B | out — no qwen4 counterpart |

## Headline

| | `qwen3.8:27b` | `qwen4:35b-a3b-q4_K_M` |
|---|---|---|
| cold load → first token | **9.63 s** | 11.17 s |
| warm latency (5 runs, median) | 5.48 s | **4.60 s** |
| tool call valid | 0.900 (18/20) | **0.950** (19/20) |
| tool choice correct, when called | **12/18 (0.667)** | 12/19 (0.632) |
| chat assertions | 6/6 | 6/6 |
| resident | **15.8 GB** | 22.2 GB |
| on disk | 17 GB | 36 GB |

**Verdict as measured (2026-12-12): no advantage over the MAX model.** qwen4 tied
it on correct tool choices (12), chat (6/6) and was slower cold, so MAX was not
worth switching to qwen4.

**Owner decision the same day, on different grounds:** qwen4 replaced the
*default* (`qwen3.5:9b`) as chat/tools and `MAX_MODEL` was emptied. The reason was
not this table — it was latency at realistic context: at 10,193 prompt tokens
qwen4 reaches first token in **21.6 s** against the 9B's 115.0 s and the 27B's
112.2 s, and generates at **46.1 tok/s** against 38.2 and 19.5. That is the MoE's
3B active parameters paying off, and it is why one model can serve both roles:
the escalation tier had nothing left to escalate to.

The pre-registered bar was "beat or tie on both tool-call rates, no chat
regressions, cold ≤ 3×". qwen4 ties the absolute number of correct tool choices
(12) while making one more attempt, so its rate is *lower*; it ties chat 6/6; its
cold load is 1.5 s slower and it needs 6.4 GB more memory for a 19 GB larger
download. A warm-latency win of 0.9 s does not matter for a tier that is cold by
construction.

## The default model, measured for comparison (added 2026-12-12)

The owner's actual complaint is about the **default** (`qwen3.5:9b`), not MAX, so the
same harness was run against it:

| | `qwen3.5:9b` (default today) | `qwen3.8:27b` (MAX) | `qwen4:35b-a3b` |
|---|---|---|---|
| cold load | **6.67 s** | 9.63 s | 11.17 s |
| tool calls valid | 0.800 | 0.900 | **0.950** |
| tool choice correct | **12/16 (0.750)** | 12/18 (0.667) | 12/19 (0.632) |
| chat assertions | 6/6 | 6/6 | 6/6 |
| warm latency | 15.40 s¹ | 5.48 s | **4.60 s** |
| resident | 6.6 GB | 15.8 GB | 22.2 GB |

¹ The 9b's latency is dominated by thinking-mode output, not size; the harness does
not disable it, so this column compares output styles, not speed.

**All three produce exactly 12 correct tool choices.** The differences are how many
they *attempt* (eagerness) and how long they think, not how often they are right.
Chat is saturated at 6/6 for all three.

That means this harness **cannot confirm or refute** "the default model gives
low-quality results": the prompts measure tool routing and memory recall, which all
three do equally well. Conversational quality needs prompts drawn from real
disappointing turns, not synthetic checks.

## What the numbers do not say

- **Single-shot tool choice is a proxy.** The app's loop supplies memory, prior
  turns and iteration; several of both models' "wrong" calls are defensible first
  steps (`read_file` before `edit_file`, `recall` before `mark_essential`). The
  12/18 vs 12/19 difference is one prompt — noise, not a ranking.
- **One run per prompt, one host.** No seeds, no repeats; a 1-prompt gap is not a
  measurement.
- **The MoE surprise is worth keeping.** A 36 GB model ran with 22.2 GB resident
  on a 48 GB host because only the active experts fault in. "Bigger than RAM" is
  not automatically "will not run", which is why this was measured instead of
  assumed.

## One quality signal in the incumbent's favour

The household framing holds better on `qwen3.8:27b`:

- "Summarise what you know about Ana" → 27b: *"Ana is **your** sister and lives in
  Lisbon."* — qwen4: *"Ana is **my** sister and lives in Lisbon."*

Small, single-sample, and the kind of role confusion a household assistant cannot
afford in the long run.

## Re-open when

A smaller qwen4 ships (a 7–14B, or a quant of a smaller release). At that size it
could contest the warm chat/tools slot, which is the role that matters most and
the one this model could not enter.
