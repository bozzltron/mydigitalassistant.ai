# Verification — math notation probe (H6)

Written before `result.md`, per the experiment workflow.

## What was checked

- `result.json` contains 14 captured responses (7 prompts × 2 conditions) from
  `qwen4:35b-a3b-q4_K_M`, digest `2590105c…d397cd`, Ollama 0.40.22, with the
  pre-registered options (`temperature=0`, `seed=42`, `num_ctx=4096`,
  `num_predict=512`, `think=false`). No response had `done_reason == "length"`.
- Pre-registered H1–H4 rules were applied to the captured text:
  - **H1:** tex has balanced math delimiters in 6/6 math prompts and uses TeX in
    6/6; plain already used TeX in 4/6 (fraction and derivative had none), so the
    "plain is markedly lower" half of the expectation was too strong — recorded
    as a partial/negative finding, not silently reframed as a pass.
  - **H2:** manual review against the fixed expected answers found **7/7 correct
    in both conditions** (the script's `auto_correct_hint` is an all-regex-hits
    hint and is not the correctness judgment; the fraction/sum checks listed
    alternatives as if both were required).
  - **H3:** median wall time plain **2.537 s**, tex **2.873 s** → ratio **1.132**
    (+13.2%, under the 1.2× pre-registered bar). Mean is confounded by the first
    plain call's 13.48 s (11.6 s to first token) — likely a warm-up/model-state
    effect; recorded as a threat. No truncations.
  - **H4:** both currency responses kept `$8`/`$5`/`$3` as plain text, with zero
    model-generated math delimiters around currency. Under the initial
    "opening `$` not followed by whitespace, closing `$` not preceded by
    whitespace" rule, the plain response `$8** ($5 + $3)` still yielded a false
    inline span, so the rule was **not** sufficient. A refined rule (also require
    the closing `$` not followed by a digit or `$`, and ignore escaped `\$`) was
    applied to the captured responses: 0 inline/display matches in both currency
    responses and same math pair counts in every math response. This is a
    parser-design correction, not a model change.
- Renderer facts measured locally without adding a dependency: packed
  `katex@0.19.1` in a scratch directory (4.4 MB unpacked; `katex.min.js` 267 KB,
  `katex.min.css` 24 KB, fonts 1.1 MB/60 files); rendered all six target
  constructs 100× each in Node (0.029–0.150 ms/expression) with `<math>` and
  `<annotation>` present; malformed `\frac{1}{` throws with `throwOnError:true`
  and returns a `katex-error` span with `false`. `npm view` reports MathJax
  `4.1.3` unpacked 19.97 MB and `mathjax-full` `3.2.2` 34.30 MB.
- DOMPurify check in the existing frontend environment: default sanitization
  keeps KaTeX's `<math>/<mrow>/<mi>` shell but drops `<semantics>` and
  `<annotation>`; adding those tags via `ADD_TAGS` preserves the MathML
  semantics/TeX annotation, and script/event/javascript-URL payloads are still
  stripped.

## Remaining threats

- Seven prompts, one response each, one host; the latency numbers are a smoke
  test, not a benchmark. The first-call 13.5 s outlier makes mean latency a poor
  statistic; the median ratio is the one used.
- `think=false` measures the visible answer path only.
- No renderer was integrated or installed, so bundle-time impact, real browser
  font loading, streaming DOM cost and screen-reader behavior remain
  implementation-time measurements.
- Correctness was judged by a human against the fixed expected answers; a single
  ambiguous response could move the count.
