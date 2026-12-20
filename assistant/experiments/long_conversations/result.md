# Result — long conversations: compaction and scale review (H11)

Run 2026-12-19 against a temporary synthetic brain with local Ollama
(`qwen4:35b-a3b-q4_K_M` chat, `qwen3.5:4b` summary/rolling, `qwen3-embedding:0.6b`
embeddings). Plan: `plan.md` (`9e82ac8`); verification: `verification.md`;
raw data: `result.json` (primary, isolated per-size accounts) and
`result_shared_user.json` (initial confounded run, preserved for audit).

## Headline

- The current bounded layers (last 6 verbatim messages + retrieval + no explicit
  summary injection) answered **4/4** planted-fact queries on a synthetic
  100-exchange (~200-episode) session in the isolated run — prompt size stayed
  **flat** from 20 → 100 exchanges (**7,887 → 7,866 → 7,941 chars**).
- The background summary **lost early/middle facts on 50- and 100-exchange
  sessions** (first summarize covers only the recent-tail budget, while its
  `turn_count` claims all 200 episodes), and explicit summary injection added
  **no recall**: the summary frame was already auto-retrieved.
- Rolling compaction recovered the planted facts it needed, but against a 4/4
  baseline it added **no recall** and cost **+10.9% prompt-eval tokens** plus
  **35 s** of utility summarization to build. Reject it for this pass.
- Cross-session episode recall already found an earlier session's fact; a
  topic-scoped state artifact is not justified by this probe.
- Prompt bounds and tool-loop compaction guards passed: prompt size is bounded
  by the window, not the turn count; compacting keeps system + latest user turn.

## Synthetic sessions (isolated accounts)

Each exchange = user + assistant episode. The early fact (budget `42,000`),
middle (city `Reykjavik`), late-outside-window (review `Thursday`) and
in-window control (demo room `Cedar`) were planted deterministically.

| Exchanges / episodes | History (verbatim) | Prompt chars (status query) | Summary gold facts | Summary auto-retrieved? |
|---:|---|---:|---|---|
| 20 / 40 | 6 msgs, 453 chars | 7,887 | early ✓ middle ✓ late ✓ control ✓ | yes (20 summary) |
| 50 / 100 | 6 msgs, 453 chars | 7,866 | early ✗ middle ✗ late ✓ control ✓ | yes (50 summary) |
| 100 / 200 | 6 msgs, 453 chars | 7,941 | early ✗ middle ✗ late ✓ control ✓ | yes (100 summary) |

- The 20-turn summary fit the full session in the 4,000-char recent-tail budget
  and covered all facts. The 50- and 100-turn summaries described only logs
  30–49 / recent tail plus the late `Thursday`/`Cedar` facts, yet their
  `turn_count` was 100 / 200 and `date_range` covered the whole session —
  **coverage overstates what was read**.
- Status-query prompts at all sizes had 6 history messages, 5 past-conversation
  digests and 10 recent digests; current retrieval found the early fact in
  `past_conversations`, and the session's summary frame was auto-retrieved as a
  normal memory frame.

## 100-turn answer probe (4 queries × 3 conditions, one generation each)

| Condition | Gold hits | Median prompt-eval tokens | Median prompt chars | Median wall | Notes |
|---|---:|---:|---:|---:|---|
| A — current | **4/4** | 2,145 | 7,939.5 | 3.915 s | early/middle/late/control all hit; one 11.8 s cold-start answer |
| B — explicit summary injection | **4/4** | 2,245 (+4.7%) | 8,510.5 (+7.2%) | 1.417 s¹ | summary frame already auto-retrieved; injected section duplicate |
| C — rolling compaction | **4/4** | 2,378 (+10.9%) | 8,617.5 (+8.5%) | 1.499 s¹ | 10 chunks / 10 utility calls / 35.4 s to build; includes early/middle/late |

¹ Latency is not a fair ranking: conditions ran in fixed order per query and the
first current call was cold/reload-heavy; budget conclusions use exact prompt
counts, not wall time. Explicit/rolling summary text sits in the volatile tail:
common stable prefix with current is 7,398–7,477 chars.

## Cross-session and bounds probes

- **Cross-session topic recall (H4):** user asks about the Atlas budget in
  session B; `past_conversations` returns the session-A budget turns
  (`session_a_budget_retrieved: true`, top 2 hits contain `42,000`).
- **Tool/bounds guard (H5):** `compact_messages` over system + old user +
  assistant + tool + latest user returned `['system', 'user']` with `SYS` and
  `latest user request` preserved; `_bounded_history` over a 100k-char turn
  produced one turn truncated at 32,768 chars with the documented marker.
- **Initial-run confound:** sharing one synthetic user across the 20/50/100
  threads let the complete 20-turn summary frame be retrieved in the 100-turn
  current prompt (`result_shared_user.json`). The isolated primary run gives each
  size its own zero-history account; results above are from that run.

## What this says about scaling forever

A conversation **can scale indefinitely in storage**, and prompt cost stays
bounded by the context budget (history 6 turns / 25% char cap, retrieval digests
capped, tool results collapsed with markers, `compact_messages` fallback). The
remaining scale risk is **fidelity of old context**, not prompt growth: on this
synthetic probe retrieval was sufficient, while the background summary was
demonstrably incomplete for long sessions and would be misleading if treated as
full history. The earlier live `conversation_recall` probe already showed
retrieval misses on a real 802-episode thread, so this synthetic 4/4 should not
be read as proof that current layers always suffice.

## Verdict by hypothesis

- **H1 current recall:** pass on synthetic 100-turn prompt (4/4), with the
  synthetic simplicity caveat above.
- **H2 summary accuracy/injection:** summary accuracy **fails** on long
  sessions; injection **adds no recall** (duplicate of auto-retrieved summary).
- **H3 rolling compaction:** **rejected** — no recall gain over ceiling, +10.9%
  prompt tokens, 35 s build time.
- **H4 topic state:** not needed on this probe (cross-session recall passed).
- **H5 bounds/tool guards:** pass.
