# Recommendation — long conversations (H11)

**No production behavior was changed in this task.** These are the measured
recommendations for separate approval; evidence is in `result.json`,
`result.md` and `verification.md`.

## P1 — Fix long-session summary coverage / expose an honest watermark

**Finding:** on 50- and 100-exchange sessions the first `Summarizer` pass only
reads the recent-tail budget (`summarization_max_chars`), yet writes
`turn_count = all episodes` and the full date range. Early/middle facts
(`42,000`, `Reykjavik`) are absent from the summary, and the scheduler sees
`turn_count` == episode count so it will not revisit those turns. The 20-turn
session fit in the tail and covered all facts; the gap appears once the thread
outgrows the 4,000-char tail.

**Proposed change (separate approval):**

- Summarize **unsummarized older ranges** in bounded chunks/fold them into the
  running summary, or persist an explicit `summarized_through_episode_id`
  watermark and choose which episodes need summarizing from it (never mark
  skipped turns as covered).
- Give summary frames both an accurate `turn_count`/total and a
  `summarized_through` (or `coverage`) field; have the scheduler compute lag
  from the watermark rather than total turn count.
- Expose the watermark/stale state through
  `GET /chat/session/{id}/summary` and the turn meta so a user can see what the
  summary actually covers.

- **Expected gain:** long-session summaries stop silently omitting the opening
  and middle; transparency matches reality; future summary injection/compaction
  tools have a trustworthy source.
- **Cost:** bounded extra utility-model summarization over unsummarized ranges
  (one or a few calls per long session), a slot/field on the summary frame, API
  field and tests; no change to the hot chat path.
- **Falsifier:** with the fix, 50/100-exchange synthetic summaries must include
  the early and middle planted facts (bar: ≥2 of 3 planted facts on each
  size), must not grow the summary beyond the configured cap, and must not
  increase chat-turn latency (offline summarizer runs on the scheduler). If
  accurate long summaries cannot be produced within the cap/time without
  inventing facts, keep the current summary labelled partial and rely on
  retrieval instead.

## P1 — Keep the current bounded prompt layers; reject summary injection and rolling compaction by default

**Finding:** current layers answered 4/4 synthetic 100-turn queries with flat
prompt size (7,887 → 7,866 → 7,941 chars over 20 → 100 exchanges). Explicit
summary injection added **no recall** (+4.7% prompt tokens) because the summary
frame was already auto-retrieved; rolling compaction added **no recall** over the
4/4 ceiling, cost **+10.9% prompt tokens** and **35.4 s** to build. Existing
`conversation_recall` still shows real-corpus retrieval misses; those are a
retrieval-ranking problem, not evidence that injecting a duplicate summary helps.

**Recommendation:** do not enable active summary-injection or rolling
compaction now. Keep the 6-turn verbatim tail + 25% history budget + retrieval
digest cap + tool-result collapse/compact fallback, and keep the stable prefix
(volatile summary sections belong at the tail if ever enabled). If a future
real-corpus experiment shows a recall gap, test injection only when the summary
frame was *not* already auto-retrieved, and require a ≥0.20 recall gain within
the cost bounds.

- **Expected gain:** avoids extra prompt cost and 35 s summary builds without
  losing measured recall.
- **Cost:** none.
- **Falsifier:** a real 802-episode-style evaluation where current layers miss
  old facts and non-duplicated summary injection/compaction raises recall by
  ≥0.20 within +20% prompt tokens and latency; if not, leave off.

## P2 — Keep prompt bounds and tool-loop compaction guards

**Finding:** prompt sizes are constant across 20/50/100 exchanges (bounded by
history/retrieval caps, not conversation length). `compact_messages` preserved
system + latest user request, and the history bound truncated a 100k-char turn
with its marker instead of exceeding the window. No evidence of a dropped
current user turn or answer in the synthetic guard probe.

**Recommendation:** preserve these bounded layers and their regression tests;
do not remove the history size cap or pre-call tool-result collapse. Add a
periodic real-thread check for truncated tags/history or compact retries only if
logs show they fire often.

- **Expected gain:** continued flat prompt cost for arbitrarily long threads.
- **Cost:** none.
- **Falsifier:** any real run where the latest user turn/answer is dropped on a
  compact/retry, or prompt cost grows with turn count, reopens the guard design.

## P2 — Defer topic-scoped state

**Finding:** session B's query about the Atlas budget retrieved session A's
budget turns from `past_conversations` (`session_a_budget_retrieved: true`).
Per-session summaries + cross-session episode recall were enough on this probe.

**Recommendation:** do not add a topic-state artifact yet. Revisit only if a
cross-topic/task recall probe shows earlier sessions are missed even with
retrieval; then evaluate a topic keyed to existing frames/associations rather
than a new parallel store.

- **Expected gain:** avoids new schema/storage complexity.
- **Cost:** none.
- **Falsifier:** an evaluation where cross-session recall misses ≥20% of
  topic facts that a topic-state artifact would supply.

## P3 — Summary transparency

The summary endpoint already returns `summary`, `key_entities`,
`open_questions`, `turn_count`, `date_start`, `date_end`; the UI shows it in
"What I learned". The only gap is that `turn_count` currently overclaims
coverage (see P1) and there is no explicit stale watermark. After P1, show
"summary covers through turn/episode …" or a stale badge when episodes exist
beyond the watermark. Until then, treat the view as best-effort context, not a
complete transcript.

## Scope note

- No live brain was read or mutated; synthetic temporary DB only.
- No model tag, config, prompt or dependency changed.
- The initial shared-user synthetic run (`result_shared_user.json`) is kept
  for audit; its 100-turn retrieval pulled the complete 20-turn summary frame
  from the same fake user, so only the isolated primary `result.json` supports
  the per-session conclusions.
