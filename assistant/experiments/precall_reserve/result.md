# Result: the pre-call projection under-counts JSON tool results (B-34)

Measured 2026-12-14 against Ollama 0.40.22, model `qwen3.5:9b`, `num_ctx=32768`.

## Measured chars/token

| shape | chars | prompt_eval_count | chars/token |
|---|---|---|---|
| JSON tool result, 16,852 | 16,903 | 6,567 | **2.574** |
| JSON tool result, 66,006 | 66,057 | 25,928 | **2.548** |
| prose control, 16,852 | 16,903 | 2,994 | 5.646 |

The constant was **3**, measured on mixed live turns (2.96–3.1). JSON tokenizes at
**2.55–2.57** — the guard under-counts the content that actually fills a scheduled
turn's context by about 15%.

## The two incidents, recomputed

```
2026-11-04: projected 29,796 (accepted <= 31,744); measured real ~33,679  -> 911 OVER the window
2026-11-05: projected 30,836 (accepted <= 31,744); measured real ~31,827  -> still fits (-941)
```

- **2026-11-04 is explained by the projection.** The guard accepted a prompt whose
  real size was over 32,768; Ollama truncated it and answered 500.
- **2026-11-05 is not.** At the measured ratio it fits. Either `last_prompt_tokens`
  was describing a different prompt than the one sent, or something other than the
  ratio caused that 500. Left open rather than explained away.

So the hypothesis is **partly confirmed**: the projection is too optimistic, and it
is enough to explain one of the two failures.

## What was changed

`PROJECTION_CHARS_PER_TOKEN` 3 → **2.5** (the measured minimum rounded down, so the
guard can only err towards collapsing early). Pinned by a test that recomputes the
2026-11-04 arithmetic: with 2.5 the guard rejects the call, with 3 it accepted it,
and the measured real size is over the window.

Cost, named: the guard collapses tool results slightly sooner on JSON-heavy turns.
It already collapses only when the projection is within 1,024 tokens of the window,
so the cases affected are those about to overflow.

## What the measurement does not settle

- **A 500 is not retried with a compact-and-retry.** The 5xx fallback added
  2026-12-12 retries once with `CHAT_FALLBACK_MODEL`, but an over-window prompt
  would overflow the fallback model's window too. A true compact-and-retry (collapse
  one more time on a 5xx, then retry once) is not built. That is the second half of
  C1 and remains open.
- **Incident 2's cause** is unexplained (above).
- The ratio was measured with `qwen3.5:9b`, not the incident model `qwen3.8:27b`.
