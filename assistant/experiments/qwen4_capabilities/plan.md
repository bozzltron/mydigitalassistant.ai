# Experiment: Qwen4 capabilities audit and usage recommendations (H7)

## Status

**PRE-REGISTERED. No probe responses collected yet. No result may be written
until this document is committed.**

Read-only analysis: local Ollama only, no model downloads/tag changes, no app
config/prompt changes, no dependency added.

## Question

The installed chat/tools model is `qwen4:35b-a3b-q4_K_M` (`CHAT_MODEL` and
`TOOLS_MODEL` both point at it; `MAX_MODEL` is empty; `UTILITY_MODEL` is
`qwen3.5:4b`, `EMBEDDING_MODEL` is `qwen3-embedding:0.6b`, `DECISION_MODEL` is
`tev1:0.8b`, `MATH_MODEL` is `qwen3.5:4b` in the running dev settings). Are we
leaving declared capabilities or quality on the table — tools, structured
output, thinking effort, vision, long context/prompt cache, sampling, prompt
quirks, or role allocation?

## What the code already asks qwen4 to do (to verify, not assume)

- Chat answer / no-tool path: `llm_client.chat_stream` on `chat_model`, default
  temperature 0.7, `think` chosen by `_select_generation` (default false;
  explicit reasoning cue or partial-correction escalation true), no tools.
- Tool loop: `stream_tool_loop` uses blocking `llm_client.chat` with the actual
  `builtin_tools()` schemas, `tools_model` (= qwen4), temperature 0.3, `think`
  from `_select_generation`, `num_predict = think_num_predict_cap` when thinking.
  Each round can iterate multiple `tool_calls`.
- Corrections, scheduled-task management acknowledgement, memory-topic summary
  (`/memory/search?summary=true`), and MAX fallback (MAX_MODEL empty) call
  `chat_model` directly; some pass `think=False`, the memory summary omits
  `think`.
- Reasoner is deterministic rules (no llm call) and sets `think`/`max_intelligence`;
  `chat_think_default=false`, `think_num_predict_cap=4096`, `chat_num_ctx=32768`,
  `ollama_keep_alive=-1`.
- Utility roles (extraction, task routing, search query work, prompt critic,
  summarizer) use `qwen3.5:4b`; decision uses `tev1:0.8b` (typed API); embeddings
  use `qwen3-embedding:0.6b`; math uses `qwen3.5:4b` with Python-code tool calls.
- `llm_client.chat/chat_stream` currently sends only temperature (plus
  num_predict/num_ctx/format string/tools/think bool) — no top_p/top_k/min_p/
  seed and no JSON-schema `format` object.

## Hypotheses and bars/falsifiers

- **H1 — Native tools.** With the current 21-tool schema set, qwen4 makes valid
  known-tool calls on at least 7/8 unambiguous single-action prompts, and emits
  more than one tool call in the same response on at least 1/3 explicitly
  multi-action prompts. Falsifier: fewer valid calls, or no multi-call output
  (then the loop's multi-call handling is untested in practice; the prompt
  contract should ask one action per call). Also record args validity, latency,
  schema size and duplicate/repeated calls.
- **H2 — Structured output.** On 3 fixed extraction prompts, Ollama
  `format: "json"` yields parseable JSON on 3/3, and a JSON-schema object
  `format` yields parseable and schema-compliant output on 3/3 with median
  latency <= 1.5× JSON mode. Falsifier: schema mode fails validation or is
  >1.5× slower (then keep free-text/JSON-string handling; qwen4 structured
  output is not a quick win).
- **H3 — Thinking effort.** Probe declared/default (`think` omitted),
  `think=false`, `think=true`, and the model's effort values (`low`, `high`,
  `xhigh`) on 3 fixed hard reasoning prompts with known answers. Expected:
  `false` is fastest/cheapest; thinking raises tokens and latency. Adopt a
  thinking-effort split only if an effort level improves correctness over
  `false` on this set without >1.5× median latency versus `false`; otherwise
  keep explicit escalation only and report effort levels as unused/available.
  Also record whether `message.thinking` is separated from content, whether an
  omitted `think` behaves like default `high`, and whether thinking + tools still
  emits a valid tool call.
- **H4 — Long context and cache.** Record declared model context
  (`qwen4exp.context_length`), Ollama serving context and loaded `num_ctx`.
  Send one ~24k-token needle prompt at the configured 32k window (needle at
  start/middle/end, question about it); pass if the answer recovers the needle
  with `done_reason != "length"` and reported `prompt_eval_count` is consistent
  with a long prompt. Send two requests sharing a ~4k-token system prefix with
  different short user turns; record `prompt_eval_count`,
  `prompt_eval_duration` and wall time. Cache pass if the second call's prefill
  cost/time is materially lower (reported duration or first-token wall <= 50%
  of the first call's prefill signal); if Ollama reports no signal, mark cache
  reuse unverified rather than claiming a win.
- **H5 — Sampling.** On 3 extraction prompts (3 repeats each, no fixed seed) at
  temperature 0 vs 0.7, compare schema-valid rate and exact extraction
  consistency; pass for the current default if temp 0 is at least as consistent
  and both are schema-valid. On 3 constraint-following chat prompts compare
  temperature 0.3 (tool loop) vs 0.7 (no-tools stream) and top_p default 0.95
  vs 0.8 at temp 0.7; if no material difference, do not add sampling overrides.
- **H6 — Vision.** qwen4 declares vision; send a tiny locally generated PNG
  (colored shapes, no external image) with a question about what it shows. Pass
  if the model's answer is correct and latency is recorded; report vision as
  unused by the current app (no image input path) rather than proposing an
  upload feature without approval.
- **H7 — Role allocation.** Compare qwen4 vs current `qwen3.5:4b` on the same
  3 extraction prompts (JSON) and one short summary prompt, measuring latency,
  answer quality/schema validity, and resident memory from `/api/ps`. Do not
  propose replacing a small role if qwen4 is slower >25% median or uses
  materially more resident memory without a clear accuracy win on this probe;
  decision (`tev1`) and math (`qwen3.5:4b`) stay unless measured otherwise
  (existing `decision_routing_value/` and `business_math/` results may be cited).
- **H8 — Template/API quirks.** From `/api/show` + probes, record renderer,
  parser, template, model parameters, parameter defaults the app overrides or
  leaves alone, thinking field/tag shape, whether `think` omitted means a
  reasoning pass, and any prompt/tool formatting issue the generic loop may not
  exploit. Conclusions are recorded; no template/prompt change is made here.

## Fixed probes (implemented in `probe.py`)

- Model: `qwen4:35b-a3b-q4_K_M`, local Ollama only.
- Thinking/tool/JSON probes: `num_ctx=8192`, `temperature=0`, `seed=42` unless
  the sampling probe requires another value, `num_predict=512`, `think=false`
  unless probing thinking; wall time and Ollama eval counts recorded.
- Long-context needle prompt: generated deterministically in-script at ~24k
  tokens (repeated sentence with unique needle `Q4-NEEDLE-7319` at start/middle/
  end); `num_ctx=32768`, `think=false`, `num_predict=64`.
- Cache prompt pair: ~4k-token shared system prefix, two short distinct user
  turns; `num_ctx=8192`, `think=false`, `num_predict=32`.
- Vision image: generated locally in-script as a small PNG (two shapes/colors),
  base64 in Ollama chat `images`; `num_predict=128`, no `think`.
- Sampling probes: extraction 3 prompts × 3 repeats per temperature (0, 0.7),
  no fixed seed; chat 3 prompts × 2 repeats at temp 0.3 vs 0.7, and temp 0.7
  top_p 0.8 vs default 0.95 (fixed seed 42). Output tokens recorded.
- Role allocation: same extraction prompts against qwen3.5:4b JSON mode and one
  summary prompt each for qwen3.5:4b vs qwen4; model inventory/ps sizes recorded
  before/after.

## What counts as evidence

Each hypothesis has its pre-registered bar/falsifier above. Results are reported
as pass/fail/partial with raw counts, latency medians and limitations; negative
or null findings are stated as such. No model tag, config value, prompt or
dependency is changed in this task — `recommendation.md` lists prioritised
changes with expected gain, cost and falsifier for separate approval.

## Known threats

- Small fixed prompt sets and one host; latency is a smoke test, not a
  benchmark. Warm/cold residency and Docker/host scheduling affect wall times.
- Long-context prefill at ~24k tokens is slow and tested at the app's 32k
  setting, not at the model's declared 1,048,576 maximum; the larger window is
  metadata, not a measured quality/cost tradeoff.
- Ollama's prompt-cache accounting may not distinguish cached tokens in a way
  this probe can observe; a null result is "unverified," not proof of no cache.
- qwen4 exposes vision/tools/thinking capability flags; whether a capability is
  *useful to the product* is a separate product decision.
- No live brain, user memory, or cloud service is contacted by `probe.py`.
