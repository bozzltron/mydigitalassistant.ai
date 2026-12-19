# Result — Qwen4 capabilities audit (H7)

Run 2026-12-19 against local Ollama 0.40.22; raw data in `result.json`,
verification in `verification.md` (written before this file), plan in
`plan.md` (committed before probing).

## Model actually installed

- **Tag:** `qwen4:35b-a3b-q4_K_M`, digest
  `2590105c1e3ff8b0af8a47323af2ad954b1d4d547ff93b56ec765f9967d397cd`,
  modified 2026-12-12, 36,981,025,364 bytes on disk; 22.22 GB resident in
  VRAM while probed (`/api/ps`).
- **Details:** `qwen4exp` family, Q4_K_M, size label `35B-A3B`, actual
  `parameter_count` 56,376,690,560; 256 experts with 8 used per token; 41
  blocks; 1,048,576 context metadata; 2048 embedding length; vision projector
  `qwen3vl_merger` (768px images).
- **Declared capabilities:** `completion`, `vision`, `tools`, `thinking`.
- **Thinking:** values `[false, "off", "low", "high", "xhigh"]`, default
  **`"high"`**; omitted `think` ran the high reasoning channel in every probe.
- **API shape:** renderer `qwen4`, parser `qwen4`, template `{{ .Prompt }}`
  (`template_source: renderer_parser`); Ollama's renderer owns chat/tool
  formatting. `message.thinking` is returned as a separate field; content had
  no `<think>` tags. `serving_context_length` is 8192 when unset; the app
  requests 32768 for chat/tools.
- **Model parameters saved in the Modelfile:** `temperature 1`, `top_p 0.95`,
  `top_k 20`, `min_p 0`, `repeat_penalty 1`, `presence_penalty 0`,
  `draft_num_predict 4`. The app sends only `options.temperature` (plus
  num_predict/num_ctx when set) and leaves those other sampling defaults in
  place.

## H1 — Native tool calling: works, including multiple calls

Using the app's real `builtin_tools()` definitions (`WebSearchTool(enabled=True)`):
**22 tools, 21,345 schema characters**, ~5,700 prompt tokens per call.

| Probe | Result |
|---|---|
| 8 unambiguous single-action prompts | **8/8** valid known-tool call, **8/8** expected tool; 1.40–1.76 s each |
| 3 explicit multi-action prompts (`read_file` ×2, `write_file` ×2, `web_search` ×2) | **3/3 emitted two valid tool calls in one response**, 2.0–2.3 s each |
| Arguments | valid dicts and expected tool names in all probes |

**Verdict: pass and already well exploited.** Native tools and the loop's
multi-call iteration are real, not theoretical. The cost visible here is the
fixed ~5.7k-token system+tool-schema prompt per tool round; the loop currently
uses blocking `llm_client.chat` per round with temperature 0.3.

## H2 — Structured output (`json` and JSON-schema `format`): works, no need yet

3 fixed extraction prompts per mode, `think=false`, temperature 0, seed 42.

| Mode | Parse OK | Schema OK | Fact hits | Median wall |
|---|---:|---:|---:|---:|
| `format: "json"` | 3/3 | 3/3 | 6/8 | 1.169 s |
| `format: {JSON schema object}` | 3/3 | 3/3 | 6/8 | 0.934 s |

**Verdict: pass for format/schema support (schema was not slower).** The
semantic miss was shared by both modes: on "two cats, Miso and Nori" the model
returned `people: []` and `numbers: [2]`, missing the cat names. Schema mode
guarantees shape, not extraction quality. Current qwen4 call paths never use
`format`; the utility model (`qwen3.5:4b`) does the JSON work, and
`llm_client` types `format` as `str | None` rather than accepting a schema
object.

## H3 — Thinking / effort: works, but default-on thinking is a cost trap

3 hard reasoning prompts (snail/wall, seating order, sequence), temperature 0,
seed 42, `num_predict=512`, `num_ctx=8192`.

| Condition | Correct | Truncated | Thinking present | Median wall | Median eval tokens |
|---|---:|---:|---:|---:|---:|
| `think=false` | 3/3 | 0 | 0/3 | **2.507 s** | **129** |
| `think=true` | 3/3 | 0 | 3/3 | 3.889 s | 233 |
| `think="high"` | 3/3 | 0 | 3/3 | 3.883 s | 233 |
| `think` omitted (model default `high`) | 3/3 | 0 | 3/3 | 4.154 s | 233 |
| `think="low"` | 3/3 | 0 | 3/3 | 4.242 s | 199 |
| `think="xhigh"` | 2/3 | 1 (`length`) | 3/3 | 5.98 s | 362 |

- All declared effort strings are accepted by Ollama; `message.thinking` is a
  separate channel (no inline tags); content stayed clean.
- `omitted`, `true` and `high` produced the same thinking/token profile — the
  model's default really is high reasoning.
- **No effort level improved correctness over `false`** on this set; high/true
  cost ~1.55× wall time and ~1.8× tokens. `xhigh` lost a case by hitting the
  512-token probe cap. Per the pre-registered bar, keep thinking off except
  explicit escalation; effort levels are unused and not recommended yet.
- **Thinking on a tool round is expensive:** a trivial `list_files` call took
  **1.380 s with thinking off vs 11.108 s with thinking on** (same valid
  call, `list_files`; the thinking response carried a short reasoning field).
  The current tool loop passes the same `think` flag to every tool round.
- **Code risk surfaced:** `llm_client` types `think` as `bool | None`; several
  qwen4 call sites pass no `think`, most visibly
  `main._summarize_memories` (`temperature=0.3`, `num_predict=256`, no
  `think`) — so that path gets default high thinking under a 256-token cap
  that our high-thinking answers already crossed (233 median, 329 on snail).
  The deterministic `reasoner` itself makes no LLM call; it sets `plan.think`
  only for explicit reasoning cues/ambiguous corrections, and `max_model` is
  empty so MAX escalation falls back to qwen4 with `think=True`.

## H4 — Long context and prompt cache: both pass; cache is real

- Configured window: **32,768** (`chat_num_ctx` / `tools_num_ctx`; chat and
  tools share qwen4 and its runner). Model metadata declares **1,048,576**
  context; `serving_context_length` is 8192 when unset.
- Needle probe: 55,157-character prompt = **17,214 prompt tokens** at
  `num_ctx=32768`, unique code planted at start/middle/end. Answer:
  `Q4-NEEDLE-7319` exactly; `done_reason=stop`; wall 39.396 s = 6.649 s load
  + 32.447 s prefill (~531 tok/s) + 12 eval tokens. Long-context retrieval
  within the configured window works; the 1M declared window is unused
  headroom and unmeasured for quality/KV cost.
- Cache pair with the same 5,008-token system prefix and two short distinct
  user turns: first call prefill **8,694.3 ms** (wall 15.311 s including a
  6.542 s context reload), second call prefill **965.7 ms** (wall 1.030 s) —
  **11.1% of first-call prefill time (89% reduction)**; `prompt_eval_count`
  stayed 5,008, so the duration is the cache signal. The stable-prefix prompt
  ordering is doing real work; keep it.

## H5 — Sampling: current settings are safe; no reason to add overrides

- Extraction (3 prompts × 3 repeats, `format=json`, qwen4): temperature 0 →
  9/9 parse, 9/9 schema, 18/24 facts, **one unique output per prompt**;
  temperature 0.7 → 9/9 parse, 9/9 schema, 18/24 facts, **2/1/3 unique
  outputs per prompt**. Temperature 0 is more deterministic; the current
  utility/extraction roles already use temperature 0 (on qwen3.5:4b).
- Chat constraint prompts (3 prompts × 2 repeats): temperature 0.3 → 6/6,
  temperature 0.7 → 6/6, temperature 0.7 + `top_p=0.8` → 6/6; no material
  correctness difference on this small set. Do not add top_p/top_k/min_p
  overrides on this evidence; the model defaults are already sane, and the app
  intentionally chooses per-role temperatures (0.3 tool loop, 0.7 no-tools
  stream, 0.6/0.7 acknowledgements).

## H6 — Vision: works locally, unused by the product

A locally generated 279-byte PNG (two red squares on white) sent as an Ollama
`images` base64 payload produced: **"There are two red squares on a white
background."** in **0.965 s**, 11 eval tokens, no cloud call. The app has no
image input path today (upload allowlist is document/text formats; chat
messages have no `images` field), so this is a confirmed capability, not an
active feature. It is a candidate future feature (screenshots/photos), subject
to a local-only upload/privacy design and approval.

## H7 — Role allocation: do not swap any small role to qwen4

| Role probe | `qwen3.5:4b` (current) | `qwen4` |
|---|---|---|
| Extraction JSON, 3 prompts | parse 3/3, schema 3/3, **facts 8/8** | parse 3/3, schema 3/3, facts 6/8 |
| Extraction latency | 4.276 s cold; 1.287/1.283 s warm (median 1.287 s) | 1.169 s median (JSON mode) |
| One-sentence summary | 0.523 s, correct keywords | 0.737 s, correct keywords |
| Resident memory (`/api/ps`) | 3.14 GB | 22.22 GB (already warm for chat) |

Qwen4 did **not** win accuracy on extraction (it missed the cats), was 41%
slower on the summary prompt, and is 7× larger resident (though already warm).
Keep utility/math on `qwen3.5:4b`, decision on `tev1:0.8b` (typed 70 ms in the
existing decision experiment), embeddings on `qwen3-embedding:0.6b`; keep chat
and tools sharing qwen4 (one runner/window is the reason KV reuse works).
Existing `business_math/` and `decision_routing_value/` results still apply.

## Current qwen4 call shapes (verified in code)

| Path | Model | Options / context | Thinking | Notes |
|---|---|---|---|---|
| No-tools chat stream (`orchestrator.chat_stream` → `llm_client.chat_stream`) | qwen4 | temp default 0.7, ctx 32768, streaming; no tools | bool from `_select_generation` | `chat_think_default=false`; explicit reasoning cue/partial correction sets true; no-tools path streams; default thinking when `think` omitted is high |
| Tool loop (`stream_tool_loop` → `llm_client.chat`) | qwen4 (same runner as chat) | temp 0.3, ctx 32768, actual tool schemas, blocking per round; `num_predict=4096` when think | same bool passed to every round | Multi-call responses supported; blocking means tool turns emit finalize not token deltas (existing TTFT note) |
| Correction acknowledgement (`orchestrator._acknowledge_correction`) | qwen4 | temp 0.6, no tools | false | Direct `chat_model` |
| Unparsed-correction fallback (`orchestrator`) | qwen4 | temp 0.7 | **true** | No num_predict cap; thinking on a clarification-style turn |
| Submit-correction endpoint (`main.submit_correction`) | qwen4 | temp 0.7 | false | Primary + fallback both false |
| Scheduled-task management response (`orchestrator`) | qwen4 | temp default 0.7 | false | Direct `chat_model` |
| Memory topic summary (`main._summarize_memories`, `/memory/search?summary=true`) | qwen4 | temp 0.3, `num_predict=256` | **omitted** → default high | Only qwen4 call found omitting `think`; token-cap risk |
| MAX/explicit reasoning escalation (`_select_generation`) | qwen4 (MAX empty) | same chat/tools paths | true | `max_model=""` falls back to chat model thinking; deep tool ceiling 16 |
| Extraction/task router/search sensitivity/searches/prompt critic/session summarizer | **qwen3.5:4b** | mostly JSON format, temp 0/0.2; utility ctx 4096 | false | Not qwen4; formats are free-text/`"json"`; no schema object |
| Decision model | `tev1:0.8b` | `/v1/systemone` typed API | n/a | Not qwen4 |
| Embeddings | `qwen3-embedding:0.6b` | `/api/embeddings` | n/a | Not qwen4 |
| Math compute tool | `qwen3.5:4b` | Python tool, ctx 4096, temp 0 | false | Not qwen4; existing business-math probe supports |

`llm_client.chat/chat_stream` currently send `options.temperature` plus
`num_predict`/`num_ctx` when supplied; they do **not** send top_p/top_k/min_p/
seed, support only bool `think`, and accept only `str | None` for `format`.
`model_capabilities` caches the declared list and exposes only
`supports_thinking` / `supports_tools` booleans; vision and effort levels are
not consumed anywhere.

## What is already exploited vs unused/low-value

- **Exploited well:** native tools (8/8 + 3/3 multi-call), stable-prefix
  prompt cache (89% lower prefill), long-context within the configured 32k
  window, role separation keeping small warm models, capability-gated thinking
  and tools.
- **Unused / needs attention:** explicit `think=False` on the memory-summary
  call; avoiding thinking on tool rounds; JSON-schema support in the client
  (useful only if qwen4/utility future use wants it); vision (capability
  confirmed, no product input path); effort levels (`low`/`high`/`xhigh` — no
  measured quality win over `false` in this probe; `xhigh` can truncate).
- **Do not change without new evidence:** model tag/quant, role allocation,
  32k context window (1M is declared but unmeasured for cost/quality),
  sampling defaults, prompt/tool formatting (native qwen4 renderer/parser is
  working; no stop-token or think-tag incompatibility observed).
