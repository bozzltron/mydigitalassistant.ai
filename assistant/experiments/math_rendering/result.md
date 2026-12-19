# Result: TeX notation contract for chat math (H6)

Run 2026-12-19 on the local Ollama endpoint, model `qwen4:35b-a3b-q4_K_M`
(digest `2590105c…d397cd`), `temperature=0`, seed 42, `num_ctx=4096`,
`num_predict=512`, `think=false`. Raw data: `result.json`; verification:
`verification.md` (written before this file).

## Model notation probe

| Prompt | plain TeX? | tex TeX? | plain correct | tex correct |
|---|---:|---:|---:|---:|
| Add 1/3 + 1/2 | no (ASCII fractions) | balanced, display+inline | yes | yes |
| Solve x² − 5x + 6 = 0 | balanced display+inline | balanced display+inline | yes | yes |
| Sum of first n integers | balanced display | balanced display+inline (adds sum + subscript) | yes | yes |
| Quadratic formula + discriminant | balanced display | balanced display+inline | yes | yes |
| 2×2 matrix product | balanced display | balanced display+inline | yes | yes |
| Derivative of sin(x²) | no (Unicode `x²`/`cos`) | balanced display+inline | yes | yes |
| Coffee $5 + pastry $3 | plain currency | plain currency | yes | yes |

Summary (7 responses per condition; currency excluded from "math"):

| Metric | plain | tex |
|---|---:|---:|
| Correct (manual, 7 prompts) | 7/7 | 7/7 |
| Math prompts using TeX | 4/6 | **6/6** |
| Math prompts balanced under refined rule | 4/6 (2 had no TeX) | **6/6** |
| Display `$$…$$` pairs (math prompts) | 6 | **10** |
| Inline `$…$` pairs (math prompts) | 4 | **27** |
| Truncated responses | 0 | 0 |
| Median total response time | 2.537 s | 2.873 s (**1.132×**) |
| Mean total response time | 3.577 s | 2.350 s |
| Max total response time | 13.477 s | 4.256 s |
| Median first visible token | 0.232 s | 0.353 s |
| Total eval tokens | 763 | 881 |

### What the numbers say

- **The contract works when asked.** All six math answers used balanced TeX
  delimiters in the tex condition, covering fractions, powers/subscripts,
  square roots, Δ/Greek, sums and matrices.
- **The model is already partially TeX-trained.** Plain used TeX on 4/6 math
  prompts even with no notation instruction; the instruction's real gain is
  consistency (6/6) and better use for fractions/derivatives and sum
  notation. H1's "plain much lower" expectation was too strong; the result is
  recorded as partial support, not a clean win.
- **No correctness loss.** Both conditions answered all seven prompts
  correctly by manual review. No response was truncated.
- **Cost is modest.** Median latency ratio 1.132 (within the pre-registered
  1.2× bar); median token count rose only as the answers used more notation.
  The 13.5 s first plain call is a warm-up/model-state outlier; treat latency
  as a smoke test, not a benchmark.
- **Currency is safe at the model level, but the parser rule had to be
  tightened.** Both answers kept `$8`/`$5`/`$3` as plain currency and emitted no
  math delimiters around them. The first simple whitespace rule still matched a
  false inline span in `$8** ($5 + $3)`; requiring the closing `$` not followed
  by a digit/`$` (and ignoring escaped `\$`) eliminated it while preserving every
  math delimiter. This rule is part of the recommendation.
- **Renderer metadata (measured, no dependency installed).** KaTeX 0.19.1 (MIT)
  packed 4.4 MB unpacked: 267 KB minified JS, 24 KB CSS, 1.1 MB local fonts (60
  files); six target constructs rendered in 0.029–0.150 ms per expression with
  `<math>` + `<annotation>`. MathJax 4.1.3 is 19.97 MB unpacked and
  `mathjax-full` 3.2.2 is 34.30 MB. DOMPurify's default keeps KaTeX's MathML
  shell but drops `<semantics>`/`<annotation>`, so preserving the accessible
  semantics needs an explicit allowlist entry (tested; XSS payloads still
  stripped).

## Recommendation

Adopt the TeX notation contract **for math in chat and markdown surfaces**, with
**KaTeX rendered locally** (`output: "htmlAndMathml"`, `trust: false`,
`throwOnError: false`, bounded `maxExpand`/`maxSize`) and the currency-safe
delimiter rules above. Keep plain text/Unicode as the fallback and leave raw
copies/transcripts as text. Do **not** install a dependency or change prompts as
part of this research task — `docs/MATH.md` records the implementation plan and
test matrix for a separate approval.
