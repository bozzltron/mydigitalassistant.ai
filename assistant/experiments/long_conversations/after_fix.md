# After-fix verification — long-session summary coverage (H11 P1)

Rerun of the same pre-registered synthetic probe (`experiment.py`) after the
summarizer coverage fix, against local Ollama only (`qwen3.5:4b` utility,
`qwen3-embedding:0.6b`). Raw output: `result_after_fix.json`.

## What changed

`summarize_session` now:

- reads every episode after the stored `summarized_through_episode_id` watermark,
- summarizes unsummarized episodes in budget-sized chunks (oldest-first),
- joins independent chunk summaries (plus the prior summary for already-covered
  turns) instead of asking the utility model to rewrite one growing running
  summary across every chunk, and
- records `turn_count` (covered episodes), `total_turns`, and the watermark;
  generated prose is capped at `summarization_max_chars`.

## Verification against the pre-registered bar

The H11 recommendation's falsifier was: 50- and 100-exchange synthetic summaries
must include the early and middle planted facts (bar: ≥2 of 3 planted facts on
each size), must not grow beyond the configured cap (4,000 chars), and must not
add chat-turn latency (summarization stays on the scheduler).

| Exchanges / episodes | Summary wall | Summary chars | Gold facts in summary | turn_count |
|---|---:|---:|---|---:|
| 20 / 40 | 8.6 s | 401 | early ✓ middle ✓ late ✓ control ✓ | 40 |
| 50 / 100 | 12.3 s | 1,248 | early ✓ middle ✓ late ✓ control ✓ | 100 |
| 100 / 200 | 30.7 s | 2,573 | early ✓ middle ✓ late ✓ control ✓ | 200 |

All three sizes now preserve the early/middle/late facts and stay under the
4,000-char cap. Before the fix, 50 and 100 exchanges omitted both the early and
middle facts.

## What the first attempt got wrong

The first implementation folded a growing running summary through the utility
model one chunk at a time (each chunk's prompt carried the previous summary).
That attempt kept the metadata honest but the 4B utility model dropped earlier
facts while rewriting: 50 exchanges kept middle/late/control but lost early, and
100 exchanges kept only the last chunk's control fact. Replacing model-rewriting
with independent chunk summaries joined under the cap fixed the loss; the model
is now only asked to condense when the joined text actually exceeds the cap.
The successful rerun is the committed `result_after_fix.json`.

## Cost note

The stored summary is richer, so when retrieval auto-injects the summary frame
the status-query prompt grew from ~7.9k to 8.2k / 8.9k / 11.3k chars at 20/50/100
exchanges (still within `max_system_prompt_chars=12000`). No explicit summary
injection was enabled and no hot-path LLM call was added; summarization remains a
scheduler task. The earlier H11 finding that explicit injection adds no recall
still stands.
