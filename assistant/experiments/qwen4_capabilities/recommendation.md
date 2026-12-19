# Recommendation — Qwen4 capability usage (H7)

**No model tag, config value, prompt, or dependency was changed in this task.**
Everything below is a measured proposal for separate approval; raw evidence is in
`result.json`, with the audit in `result.md` and verification in
`verification.md`.

## Prioritised changes

### P1 — Pass `think=False` explicitly on qwen4 direct calls (start with memory topic summary)

**Finding:** `qwen4` defaults to `thinking="high"` when `think` is omitted.
`main._summarize_memories` (`/memory/search?summary=true`) omits `think` and
sets `num_predict=256`; our high/default-thinking probe needed a median 233
tokens and up to 329 on a short answer. That is a real empty/truncated-summary
risk and 1.55× slower than `think=false` (median 4.154 s vs 2.507 s).

**Proposed change:** pass `think=False` in `_summarize_memories` (and audit any
new qwen4 direct call to require an explicit `think` value, or add a client
guard/test so an omitted `think` cannot silently select the server default).

- **Expected gain:** removes the token-cap failure mode; ~35% lower latency on
  that path.
- **Cost:** one argument + a regression test asserting the call passes
  `think=False` (or client guard test).
- **Falsifier:** on a fixed memory-summary evaluation, if `think=False` loses
  factual coverage that `think=True` keeps, keep thinking on but raise
  `num_predict` to fit it.

### P1 — Do not pay high thinking on every tool round

**Finding:** the tool loop passes the same `think` flag to every round. On one
trivial `list_files` call, `think=true` took **11.108 s** vs **1.380 s** with
`think=false` (both valid tool calls), and tool responses are already expensive
because the prompt carries ~5.7k tokens of system+tools. Deep turns (`max_tool_rounds_deep=16`)
can multiply that cost. Thinking did not improve correctness on our reasoning
set either.

**Proposed change:** use thinking only where it is measured to buy something —
for example keep tool rounds at `think=False` and optionally apply thinking to a
separate final-answer/plan step, or make tool-round thinking a separate
explicit opt-in rather than inheriting the conversation-level flag.

- **Expected gain:** large latency reduction on explicit-reasoning tool turns
  (up to ~8× on the measured trivial round; scales with rounds).
- **Cost:** small loop/orchestrator flag design + tests for the tool loop's
  think argument; verify no loss for tasks that need planning across tools.
- **Falsifier:** on fixed multi-step tool tasks (e.g. read → edit → verify),
  if tool-round thinking raises task success or correctness enough to justify
  the latency, keep it for that class; otherwise ship `think=False` on tool
  rounds.

### P2 — Keep thinking off by default; defer effort levels

**Finding:** `false` was fastest (2.507 s / 129 tokens) and 3/3 correct;
`low`/`high`/`true`/omitted were 3.83–4.24 s / 199–233 tokens / 3/3;
`xhigh` hit the 512-token cap (2/3, one `length`). No effort level improved
correctness on this probe. The model accepts effort strings
(`false/off/low/high/xhigh`) but `OllamaClient` currently exposes only bool.

**Recommendation:** keep `chat_think_default=false` and explicit escalation;
do not expose or default to effort levels yet. If future hard-task measurements
show `low` or `high` wins, add typed effort support then.

- **Expected gain:** avoids paying reasoning latency by default.
- **Cost:** none now.
- **Falsifier:** a larger hard-reasoning set where an effort level beats
  `false` without >1.5× latency, or a product requirement for deeper
  reasoning where the cost is accepted.

### P2 — Keep the current role allocation (do not move small roles to qwen4)

**Finding:** qwen4 extracted 6/8 expected facts on the 3 JSON extraction
prompts vs `qwen3.5:4b`'s **8/8** (qwen4 missed the cats' names); qwen4 was
~41% slower on the one-sentence summary (0.737 s vs 0.523 s) and resides at
**22.22 GB** vs 3.14 GB for utility. Chat and tools already share one qwen4
runner/window, which is why KV reuse works. Existing `business_math/` and
`decision_routing_value/` results still support keeping math on
`qwen3.5:4b` and decision on `tev1:0.8b`.

- **Expected gain:** preserves latency, RAM, and the small-role warm set.
- **Cost:** none.
- **Falsifier:** a dedicated real-corpus extraction/summary experiment where
  qwen4 beats `qwen3.5:4b` on accuracy enough to justify the latency/memory
  difference (with the numeric/categorical facts checked, not just format).

### P3 — Add JSON-schema `format` support to `OllamaClient` only if a structured qwen4 path is adopted

**Finding:** qwen4 accepts a JSON-schema object for `format`; both `json`
string and schema object were 3/3 parse/schema-valid with 6/8 facts, and schema
median was 0.934 s vs 1.169 s (no penalty). Current `format` is typed
`str | None` and qwen4's active paths do not use structured output; the
utility model already does the JSON work.

- **Expected gain:** future-proof client capability if qwen4 is used for a
  structured role; no current hot-path gain.
- **Cost:** widen the type/payload to `str | dict` + tests; avoid adding a call
  site without a role decision.
- **Falsifier:** if no approved call site adopts schema mode, leave the client
  unchanged (an unused type widening is not worth the surface).

### P3 — Vision is functional locally; treat as a separate product feature

**Finding:** a local 279-byte PNG got the correct answer ("two red squares on
a white background") in 0.965 s / 11 tokens with no cloud call. The app has no
image input path today (upload allowlist is document/text formats; chat messages
have no `images` field).

**Recommendation:** do not implement now. If image chat is desired, design a
local-only image upload path (allowlist, size handling, privacy copy, tests)
and measure real screenshots/photos before enabling; no dependency is required
for Ollama image payloads.

- **Expected gain:** new capability only if product wants images.
- **Cost:** upload/UI/context-budget/privacy tests and larger prompt tokens.
- **Falsifier:** real screenshot accuracy/latency worse than the synthetic
  probe, or context cost breaks normal chat budgets.

### P4 — Keep 32k context and prompt-cache discipline; do not chase 1M context yet

**Finding:** at `num_ctx=32768`, a 17,214-token needle prompt answered exactly
(`Q4-NEEDLE-7319`, `done_reason=stop`) in 39.4 s (32.4 s prefill), while the
model metadata declares 1,048,576 context. A repeated 5,008-token system
prefix dropped prefill duration from 8,694 ms to 966 ms (**89% lower**; second
wall 1.03 s). Stable-first/volatile-last prompt ordering is validated.

- **Recommendation:** keep `chat_num_ctx=32768`, keep chat and tools on the
  same qwen4 runner/window, and preserve stable prompt/tool prefixes. Raising
  context toward the declared 1M needs a separate KV-memory/cost/latency
  experiment; no current workload justified it in this probe.
- **Falsifier for raising context:** a real workload requiring >32k that
  shows measured retrieval/answer gains after paying prefill/KV costs.

## Template/API quirks to preserve or document

- qwen4 uses Ollama's native `qwen4` renderer/parser and `{{ .Prompt }}`
  template; system/tool formatting worked, no stop-token or think-tag
  incompatibility was observed. `message.thinking` is separate; no `<think>`
  tags polluted content, and `split_thinking` remains a safe fallback.
- `think` omitted means **high** thinking (measured); pass explicit `false`
  unless reasoning is intended.
- Saved model parameters: `temperature 1, top_p 0.95, top_k 20, min_p 0`.
  The app overrides temperature only; the sampling probe found no reason to
  add top_p/top_k overrides (keep per-role temps: 0 for extraction/routing,
  0.3 tool loop, 0.7 no-tools chat; 0.6/0.7 acknowledgements).
- Native tool calls, including two calls in one response, are real and
  already handled by `stream_tool_loop`; the real schema set is 22 tools /
  21,345 chars / ~5.7k prompt tokens, so future tool-list growth is a
  measurable prompt cost.
- No model download, tag change, dependency, config change, or cloud call was
  made by this audit.
