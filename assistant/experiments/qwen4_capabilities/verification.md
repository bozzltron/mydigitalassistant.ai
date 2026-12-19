# Verification — Qwen4 capabilities audit (H7)

Written before `result.md` and `recommendation.md`, per the experiment workflow.

## What was checked

- Pre-registration `plan.md` was committed (`b34f4e1`) before the probe run. The
  first script invocation stopped on a local script bug (`required` list vs set in
  `_schema_valid`) before writing `result.json`; the bug was fixed and the full
  probe was re-run from the beginning. No output from the failed invocation was
  used.
- `result.json` records model metadata from `/api/tags`, `/api/show`, `/api/ps`
  and the safe app settings from the assistant container; `probe.py` ran inside
  the assistant image and used the real `builtin_tools()` definitions (22 tools,
  21,345 schema chars).
- H1–H8 bars were applied to the saved output:
  - **H1 tools:** 8/8 single prompts valid **and** expected first tool (bar
    >=7/8), 3/3 multi-action prompts emitted two valid tool calls (bar >=1/3).
    Actual tool count was 22, not the 21 assumed in the plan note; recorded.
  - **H2 structured:** json parse/schema 3/3, schema-object parse/schema 3/3;
    median wall schema 0.934 s vs json 1.169 s (0.80×, under 1.5× bar). Fact
    hits were 6/8 in both: the `cats` prompt omitted Miso/Nori from `people`
    (semantic extraction miss, not a format failure).
  - **H3 thinking:** all effort values accepted (`omitted/false/true/low/high/xhigh`);
    `false` 3/3 correct, 2.507 s median, 129 tokens; `omitted`, `true`, `high`
    all ~3.88–4.15 s / 233 tokens / 3/3; `low` 4.242 s / 199 tokens / 3/3;
    `xhigh` 5.98 s / 362 tokens / 2/3 with one `done_reason=length` at the
    512-token probe cap. No effort beat `false` on this set, so the bar keeps
    thinking off by default. Omitted `think` produced the same 451/142/451-char
    thinking channel and token counts as `true`/`high` — i.e. the model's
    declared default `high` runs when the field is omitted. `message.thinking`
    is a separate field with no `<think>` tags in content. Thinking + one tool
    call: valid both ways, wall 11.108 s (true) vs 1.380 s (false), 8× slower
    on a simple `list_files` probe.
  - **H4 long context/cache:** 55,157-char (~17,214 prompt-token) needle prompt
    at `num_ctx=32768` answered `Q4-NEEDLE-7319` exactly, `done_reason=stop`,
    wall 39.396 s (6.649 s load + 32.447 s prefill), 12 eval tokens. Cache pair
    (same 5,008-token system prefix): first wall 15.311 s with prefill
    8,694.3 ms (incl. 6.542 s reload), second wall 1.030 s with prefill
    965.7 ms (ratio **0.111**, 89% lower); `prompt_eval_count` stayed 5,008 on
    both, so duration not count shows the cache hit.
  - **H5 sampling:** extraction 3 prompts × 3 repeats: both temps 9/9 parse and
    schema valid, facts 18/24; temp 0 unique outputs per prompt {1,1,1}, temp
    0.7 {2,1,3}; medians 1.189 s vs 0.955 s. Chat constraints: temp 0.3, temp
    0.7, and temp 0.7/top_p 0.8 all passed 6/6.
  - **H6 vision:** local 279-byte generated PNG answered exactly "There are two
    red squares on a white background." in 0.965 s / 11 tokens.
  - **H7 role allocation:** qwen3.5:4b extraction parsed/schema 3/3 and
    extracted 8/8 expected facts (qwen4 json/schema 6/8); first utility call
    4.276 s included its load, warm calls 1.287/1.283 s (median 1.287 s) vs
    qwen4 json median 1.169 s. Summary: utility 0.523 s vs qwen4 0.737 s, both
    included Ana/Lisbon/Trek. Resident `/api/ps`: qwen4 22.22 GB, utility
    3.14 GB. No swap supported.
  - **H8 quirks:** metadata captured: capabilities `completion, vision, tools,
    thinking`; thinking values `[false, off, low, high, xhigh]`, default
    `high`; renderer/parser `qwen4`; template `{{ .Prompt }}`; parameters
    `temperature 1, top_p 0.95, top_k 20, min_p 0, repeat_penalty 1,
    presence_penalty 0`; context metadata `qwen4exp.context_length=1048576`,
    `serving_context_length=8192`; details `56.4B`/`Q4_K_M`, 256 experts /
    8 used, vision projector present (`qwen3vl_merger`, image 768). App settings
    from the running container match the plan's baseline (chat/tools qwen4,
    utility qwen3.5:4b, max empty, chat_num_ctx 32768, chat_think_default
    false, think cap 4096, keep_alive -1).
- Model context was restored to the app's 32k window at the end of the probe;
  no model tag, download, config value, prompt, or dependency was changed. A
  brain was never opened and no cloud endpoint was contacted.

## Remaining threats

- Fixed small prompt sets, one host, one run per prompt for H1–H4/H6/H7;
  latency is a smoke test, not a benchmark. `think=false` probes measure the
  visible-answer path.
- The long-context prompt was 17,214 tokens (not the ~24k target estimate) and
  was tested at the configured 32k window, not at the model's declared 1M max;
  no claim is made about 32k+ quality or KV cost.
- The vision probe used a tiny synthetic image; real screenshots/photos may
  differ. The structured/role probe's schema is a test schema, and qwen4's
  missing cat names are one small semantic sample.
- Prompt-cache measurement is one pair; the ratio includes context-reload
  effects in wall time, though the prefill-duration ratio isolates the hit.
- Role-allocation utility latency includes cold load in the first of three
  calls; qwen4 was already warm. Summary comparison is one prompt.
