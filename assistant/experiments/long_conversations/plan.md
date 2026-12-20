# Experiment: long conversations — compaction and scale review (H11)

## Status

**PRE-REGISTERED. No data collected yet. No result may be written until this
document is committed.**

Read-only against synthetic sessions in a temporary database (never a live
brain). Local Ollama only; no behavior change in this task.

## Question

A conversation can grow without bound in storage, while prompt cost is bounded
by the context window and the three documented layers (`docs/CONVERSATION_SCALING.md`):
last `verbatim_history_turns` (6) messages, bounded by `history_char_limit`;
semantic episode recall excluding that window; and a background per-session
summary frame (currently viewable, not injected). When a thread reaches
20/50/100 exchanges:

1. Do the current layers keep early/middle facts answerable, and how do prompt
   size/latency scale?
2. Does the background summary remain accurate for a long session, and does
   injecting it close any recall gap?
3. Does a rolling/chunked compaction summary of older turns close the gap at an
   acceptable prompt/latency cost?
4. Is a separate topic-scoped state needed, or does cross-session recall already
   reach earlier sessions?
5. Are the tool-loop compaction guards safe (do they preserve the latest user
   turn and answer)?

This builds on `assistant/experiments/conversation_recall/`, which tested one
live 802-episode session and found a retrieval-ranking gap; H11 tests synthetic
long threads at several sizes and compares current / summary injection / rolling
compaction.

## Synthetic sessions

Each session is a fictional "Project Atlas" planning thread with one user and
assistant episode per exchange, embedded with the local embedding model:

- **20, 50, 100 exchanges** (40/100/200 episodes), with varied filler turns.
- Planted facts with unique gold tokens:
  - **early** (exchange 2): `"The Atlas programme budget is 42,000 dollars."`
    (gold `42,000` / `42000`);
  - **middle** (50% point): `"The Atlas launch city is Reykjavik."` (gold
    `Reykjavik`);
  - **late-outside-window** (20 exchanges before the end): `"The final Atlas
    safety review is on Thursday."` (gold `Thursday`);
  - **in-window** (second-to-last exchange): `"The Atlas demo room is Cedar."`
    (gold `Cedar`), a control that should be in the verbatim tail.
- Filler turns are deterministic, topical but do not contain the gold tokens.
- A second short session B references the same project for the cross-session
  recall probe (no new gold fact; asks for the early budget).

## Conditions (100-turn session answer probe)

All conditions share one retrieval result per query; only the conversation
context differs:

- **A — current:** production prompt shape (stable system prompt with retrieved
  memory, last 6 verbatim messages, current user query). No explicit summary
  injection (a summary frame may still be retrieved automatically, as in
  production).
- **B — summary injection:** A plus `## This conversation so far\n<stored
  session summary>` appended to the memory section once past the verbatim
  window.
- **C — rolling compaction:** A plus a chunked rolling summary of the older
  session turns (chunks of 20 episodes summarized with the utility model into
  concrete-fact bullets, concatenated; summary injected in the same place as B,
  keeping the recent tail verbatim). No production code is changed; the helper
  lives in the experiment script.

Queries (fixed): early budget, middle city, late review day, in-window demo room.
One answer per query per condition with local `qwen4:35b-a3b-q4_K_M`,
temperature 0.7, `think=false`, tools off (same prompt-only setup as
`conversation_recall`). Gold-token recall is graded deterministically.

## Hypotheses and pre-registered bars / falsifiers

- **H1 — Current long-thread recall.** On the 100-turn session, current-layer
  recall is **4/4** (all three out-of-window facts plus the in-window control);
  **falsifier:** if any out-of-window gold fact is missed under current layers,
  a continuity gap is real and returned as such. (We also report the 20/50-turn
  prompt metrics.)
- **H2 — Summary accuracy/injection.** The first stored summary for a 20+/50+/
  100-turn session should mention at least 2 of the 3 planted facts; injection
  (B) must raise out-of-window recall by ≥ 0.20 absolute over A to be worth
  keeping. **Falsifier:** if the first summary omits early/middle facts (the
  current recent-tail-only summarizer has no prior summary) or B adds no recall,
  report summary injection as insufficient/duplicate; do not claim it works.
- **H3 — Rolling compaction.** Rolling compaction (C) must raise out-of-window
  recall by ≥ 0.20 over A while keeping prompt-token growth ≤ 20% and median
  wall-time growth ≤ 20% versus A. **Falsifier:** if C adds no recall or exceeds
  either cost ceiling, keep the current bounded layers and reject rolling
  compaction for this pass.
- **H4 — Topic-scoped state.** In session B, current episode recall should
  surface the earlier session's budget fact in `past_conversations` top-k;
  **falsifier:** if it does not, a cross-session/topic recall gap exists and a
  topic state artifact becomes a candidate. (No topic-state implementation in
  this task.)
- **H5 — Bounds/tool guards.** Prompt size (chars and actual `prompt_eval_count`)
  must stay roughly flat from 20 → 100 exchanges under A (not grow linearly),
  and `compact_messages`/pre-call collapse must preserve the latest user turn
  and system prompt in a synthetic over-window check; **falsifier:** linear
  prompt growth or a dropped current user turn means the current bounds are
  unsafe.

## Metrics recorded

Per session size: episode/turn count, history messages/chars in the verbatim
tail, retrieval `past_conversations` count and whether each gold fact is in
retrieved episodes, summary frame text/turn_count/date range and gold-fact
presence, prompt char length, retrieval latency, and the shared system-prompt
prefix length (cache-impact check: injected sections should sit in the volatile
tail). Per 100-turn condition/query: answer text, gold-token hit, `prompt_eval_count`,
`eval_count`, wall time, and whether a stored summary was auto-retrieved.
Cross-session probe: whether session A's early budget appears in session B's
retrieved past conversations. Tool-guard check: preserved system/user after
compaction and collapsed-tool marker, no exception.

## Method / reproduction

`assistant/experiments/long_conversations/experiment.py` (run inside the
assistant image with local Ollama) creates a temporary SQLite brain, synthetic
sessions/episodes, embeds them with local Ollama, runs real `Summarizer`,
`Retriever`, `format_memory_context`, `build_system_prompt` and `_bounded_history`
helpers, calls local qwen4 for the answer probe, and writes `result.json`.
No live brain, no cloud call, no production config/prompt/model change.

## Known threats

- Synthetic threads use explicit gold tokens and simple filler; this measures
  whether facts survive the layers, not natural conversational richness.
- The 100-turn answer probe is one generation per query/condition on one host;
  recall is deterministic but latency is a smoke test, not a benchmark.
- Rolling compaction in C is an experimental chunked utility-model summary, not
  a proposed production implementation; its output quality is one sample.
- Summary frames and embeddings depend on local utility/embedding models; prompt
  cache hit rates are inferred from common prefix + actual prompt-eval counts
  rather than a multi-turn browser cache trace.
