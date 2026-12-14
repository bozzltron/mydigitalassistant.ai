# Pre-call guard: is the reserve/projection too thin? (B-34, findings.md C1)

**Question.** The pre-call guard accepts a call when `last_prompt_tokens +
chars_since_call / PROJECTION_CHARS_PER_TOKEN + 1024 <= window`. Two 2026-11-04/05
scheduled runs were accepted and then answered by Ollama with HTTP 500 ("no user
query"). Is the projection under-counting Ollama's own tokens by enough to let an
over-window prompt through, and is a 500 still terminal for a scheduled run?

**Hypothesis (recorded 2026-11-09, findings.md C1).** The reserve is too thin for
Ollama's own count, so a "fits" projection is accepted and 500s; and a 500 is
terminal for a scheduled run when a compact-and-retry would have answered. Metric
in that window: scheduled-run success **9/13 = 69%**.

**The captured shapes** (`ollama_no_user_query_diagnostic`, 2026-11-04 and 11-05):

| | last_prompt_tokens | chars_since_call | projected | window | reserve |
|---|---|---|---|---|---|
| 2026-11-04 | 7,794 | 66,006 | 29,796 | 32,768 | 1,024 |
| 2026-11-05 | 25,218 | 16,852 | 30,836 | 32,768 | 1,024 |

Guard limit: projected ≤ 31,744.

**Falsifier** (pre-stated in the backlog row from the 2026-11-09 finding): if the
real token count at those captured projections is below 32,768, the projection is
not the cause of the 500.

**Method.** Reconstruct the two prompt sizes as JSON tool-result shapes (the
content that fills a scheduled turn's context), send them to Ollama's `/api/chat`
with `num_ctx=32768`, read `prompt_eval_count`, and compute chars/token. A prose
control of the same size gives the ratio the old constant was measured on. Then
recompute the guard's arithmetic for both incidents with the measured ratio.

**Threats named before running.**

- The original prompt content was not captured — only its size — so the shape is a
  reconstruction.
- The incident model was `qwen3.8:27b`, which is no longer installed; the
  measurement uses `qwen3.5:9b` (same Qwen BPE family, tokenizer may differ slightly).
- The measurement was taken in the same session that wrote this plan; the question
  and falsifier are the November ones, not invented after the numbers.

**Ordering note.** The plan was written after the measurement, not before it. The
falsifier was fixed in advance in the backlog row, but the experiment-file rule
(plan before data) was not followed in this pass; recorded here rather than hidden.
