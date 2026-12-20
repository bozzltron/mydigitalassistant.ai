# Verification — long conversations / compaction (H11)

Written before `result.md` and `recommendation.md`, per the experiment workflow.

## What was run

- Pre-registration `plan.md` was committed (`9e82ac8`) before data collection.
- `experiment.py` ran inside the assistant image against local Ollama only
  (qwen4 chat, qwen3.5:4b utility summarizer/rolling, qwen3-embedding:0.6b),
  using a temporary SQLite brain and local embeddings. No live brain or cloud
  endpoint was contacted. Settings captured in `result.json` match the plan
  (verbatim 6, history limit 32768 chars, max system prompt 12000, summarizer cap
  4000, retrieval episode limit 5, digest 240).
- **Correction before writing this result:** the first run created all three
  synthetic sessions under one user account, so the 100-turn retrieval also
  auto-retrieved the complete 20-turn summary frame from the same user/topic;
  that run is preserved as `result_shared_user.json` and is **not** used for the
  per-session conclusions. The primary `result.json` gives each session size its
  own zero-history account (and keeps a separate user for the cross-session
  probe), so a size's retrieval cannot see another size's summary frame. Both
  runs are reported honestly rather than hiding the confound.
- An aiosqlite worker printed a benign "Event loop is closed" warning at process
  exit after `result.json` was written; result parsing and timestamps are
  unaffected (the same test-suite shutdown hazard is documented in
  `conftest.py`).

## Checks against the pre-registered bars

- **H1 current layers:** 100-turn isolated account answers hit gold on **4/4**
  queries (early budget, middle city, late review day, in-window demo room).
  `result.json` also shows the early fact in retrieved `past_conversations` for
  the status query; early control is in the verbatim tail. **Pass.**
- **H2 summary accuracy/injection:** first stored summary covers all planted
  facts on the 20-turn session, but on **50 and 100 turns** it contains only the
  late fact (early/middle false) while reporting `turn_count` = all episodes
  (100/200) and date range for the whole session. That fails the pre-registered
  ≥2-of-3 planted-fact summary accuracy bar for the long sessions and exposes a
  coverage/watermark gap in the recent-tail-only first summarization.
  Summary injection (B) hit 4/4, same as A, because the summary frame was
  already auto-retrieved in A (`summary_auto_retrieved` lists the 100-turn
  summary for every query) — the explicit section is a duplicate, matching the
  existing `conversation_recall` finding. **Summary-accuracy fail; injection
  adds no recall.**
- **H3 rolling compaction:** rolling compaction (10 chunks / 10 utility calls /
  35.389 s, 648-char result) retained early/middle/late planted facts (control
  was in the excluded verbatim tail). It hit 4/4 — **no recall gain over the
  4/4 ceiling** — and added median **+10.9% actual prompt-eval tokens** (+8.5%
  chars) versus current. The bar required ≥0.20 recall gain, so rolling
  compaction is **rejected for this pass**; it also took 35 s to build.
- **H4 cross-session topic probe:** session B's query retrieved session A's
  budget turns in `past_conversations` (`session_a_budget_retrieved: true`;
  top two hits contain 42,000/42,000). No topic-scoped artifact is justified by
  this probe. **Pass.**
- **H5 bounds/tool guards:** current prompt chars at 20/50/100 exchanges are
  **7887 / 7866 / 7941** (flat, not linear); status prompt includes 6 history
  messages / 453 chars, 5 past conversations and 10 recent digests at every
  size. `compact_messages` over an over-window synthetic transcript kept the
  system message and the latest user request, dropped old tool chatter, and
  `_bounded_history` truncated a 100k-char turn at the 32768-char history limit
  with the documented marker. **Pass.**
- **Cache/prefix check:** the explicit summary/rolling sections sit in the
  volatile tail; common prefix between current and summary-injection system
  prompts is 7398–7477 chars for the four queries, so injecting a summary does
  not disturb the stable prompt prefix (consistent with the earlier prompt-cache
  result). Latency medians are affected by condition order/warm-up (current ran
  first per query; first current answer 11.8 s cold), so latency is reported as
  a smoke test, not a ranking.

## Remaining threats

- Synthetic filler is repetitive and the planted gold facts are unusually
  salient; the 4/4 baseline can overstate real-thread recall (the earlier
  `conversation_recall` live probe measured a real retrieval-ranking failure).
  Do not generalize "retrieval always finds old facts" from this run.
- One generation per query/condition, one host; latency order/confound.
- Rolling compaction is one experimental summary generation path; its 35 s
  build time and 648-char output are not a production design estimate.
- Tool-guard verification is a deterministic synthetic check plus code path
  inspection; it does not simulate every possible streaming/backend failure.
- Summary quality depends on the utility model and synthetic wording; a real
  802-episode thread may omit different facts.
