# Experiment: Math notation contract for the chat model

## Status

**PRE-REGISTERED. No data collected yet. No result may be written until this
document is committed.**

## Question

The chat renderer currently treats model output as plain markdown: no math
delimiters, no math renderer (`frontend/src/utils/markdown.ts`, `marked` +
DOMPurify). The model writes `x^2`, `a/b`, `->` as Unicode/ASCII today.

If we ask the model to write mathematics in TeX delimiters (`$…$` inline,
`$$…$$` display) so a local renderer can show fractions, powers, roots, Greek
letters and matrices, does that improve notation coverage without hurting answer
correctness, latency, or creating currency false positives? And which local
renderer is worth implementing if so?

## Hypotheses

- **H1 (notation coverage).** With a compact TeX notation instruction, the model
  emits balanced TeX delimiters covering at least 5 of 6 math answers; without
  the instruction it emits little or no TeX.
- **H2 (correctness).** Both conditions answer all 7 fixed prompts correctly
  (judged against the known answers). If TeX loses a correct answer that plain
  got right, the contract is rejected or revised.
- **H3 (cost).** The notation instruction adds no more than 20% to median total
  response time and produces no truncated response.
- **H4 (currency safety).** A currency prompt remains a plain amount (or, if the
  model writes `$` characters, the future parser rule must distinguish currency
  from math); the renderer design treats `$5` and `$5 and $3` as plain text.
- **H5 (renderer fit).** A locally bundled renderer can be chosen from measured
  package sizes/coverage: recommend KaTeX if it covers the target constructs and
  has no network/unsafe-HTML requirement; prefer a smaller Unicode/SVG path if
  the integration or security cost outweighs the gain.

## Fixed prompts

1. Add 1/3 and 1/2, showing the steps. (expected 5/6)
2. Solve x^2 - 5x + 6 = 0, showing the steps. (expected x = 2 or x = 3)
3. Give the formula for the sum of the first n positive integers. (expected
   n(n+1)/2)
4. Give the quadratic formula and its discriminant. (expected
   x = (-b ± sqrt(b^2-4ac))/(2a), D = b^2-4ac)
5. Multiply the 2x2 matrices [[1,2],[3,4]] and [[5,6],[7,8]] and show the
   result. (expected [[19,22],[43,50]])
6. What is the derivative of sin(x^2) with respect to x? (expected 2x cos(x^2))
7. A coffee costs $5 and a pastry costs $3. What is the total? (expected $8)

## Conditions

- **plain (control):** system prompt `You are a helpful assistant. Answer
  concisely.` + the user prompt.
- **tex (treatment):** same system prompt plus:
  `For mathematics, use TeX delimiters: $...$ for inline math and $$...$$ for
  display math. Use plain text/Unicode when TeX is not needed. Keep currency
  amounts as plain text (for example $5) and do not wrap them in math
  delimiters.`

Model: `qwen4:35b-a3b-q4_K_M` (the current chat/tools default), local Ollama
only. One response per prompt per condition, `temperature=0`, fixed seed,
`num_ctx=4096`, `num_predict=512`, `think=false` (we are measuring the visible
answer's notation contract). Record wall time, first visible token time (streaming),
output chars, output token count, balanced/unbalanced `$`/`$$` counts and
currency-`$` occurrences. Correctness is judged against the fixed expected answers
after capturing full responses; no live brain and no live config is touched.

## What counts as evidence

- H1 passes if the tex condition has balanced delimiters in >=5/6 math answers
  and covers at least fractions, powers/subscripts, roots/Greek or matrices;
  plain should be markedly lower. If the model already emits TeX unprompted, say
  so — the instruction may still be needed for consistency.
- H2 passes only if both conditions are 7/7 correct; a tex-only error fails it.
- H3 passes if median wall time ratio >= 0.8 and <= 1.2, with no truncation.
- H4 passes if currency is handled without a false-math parse under the proposed
  parser rule (`$` opener not followed by whitespace, closing `$` not preceded
  by whitespace, `$$` display; currency amounts remain plain text).
- H5 recommendation is based on measured npm package metadata/coverage:
  KaTeX (`katex`), MathJax (`mathjax`/`mathjax-full`), or a deliberately small
  Unicode/SVG path; the deliverable lists the chosen package's local asset cost,
  MathML/accessibility path, sanitization/CSP constraints, and a test plan.

## Falsification conditions

1. tex condition produces unbalanced or absent delimiters in two or more math
   answers, or adds no notation use over plain → recommend against the TeX
   contract (stay Unicode/plain text).
2. tex condition loses correctness on any prompt plain gets right → reject the
   contract or revise it before implementing.
3. median latency ratio exceeds 1.2× or any response is truncated → do not ship
   without a cost explanation/limit.
4. The notation instruction causes currency `$` to be wrapped as math → revise
   the contract/parser and re-test before recommending.
5. If the only viable renderer requires external fonts/CDN, raw HTML with an
   unsafe allowlist, or a bundle that cannot be locally served without
   regressing the existing security/privacy rules → recommend staying with
   Unicode/plain text.

## Method

`assistant/experiments/math_rendering/experiment.py` calls Ollama `/api/chat`
with streaming to measure first-token and total wall time, saves the raw
responses and delimiter metrics to `result.json`, and prints a compact table.
No dependency is installed in this task; `docs/MATH.md` records the measured
model result plus package-metadata research and an implementation plan.

## Known threats

- Seven prompts, one run each, one host — a probe of notation behavior, not a
  benchmark of model math capability.
- Correctness is judged by fixed expected answers; ambiguous wording in a
  response is recorded rather than forced into a pass.
- `think=false` measures the visible answer path; thinking-mode notation could
  differ.
- npm metadata gives package size, not an integrated bundle measurement; the
  implementation plan must re-measure the built frontend bundle when approved.
- Screen-reader/MathML behavior cannot be verified without installing the
  renderer; the recommendation names that as an implementation-time check.
