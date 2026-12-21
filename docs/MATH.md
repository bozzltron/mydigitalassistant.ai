# Math rendering in chat — evaluated recommendation (H6)

**Status:** research/design completed 2026-12-19; approved recommendation
implemented 2026-12-19 — KaTeX 0.19.1 is locally bundled, the currency-safe
`marked` math extension lives in `frontend/src/utils/math.ts`, DOMPurify keeps
MathML semantics/annotation, grounding/file-link walkers skip `.katex`, and the
compact TeX notation rule is in `build_system_prompt`. See "Implementation
record" at the end for what shipped and what still needs a browser-level check.

## Recommendation at a glance

1. **Contract with the model:** ask for TeX only for mathematics — `$…$` inline,
   `$$…$$` display — with plain text/Unicode as fallback; keep currency as plain
   text (`$5`) and never wrap it in math delimiters.
2. **Renderer:** locally bundled **KaTeX** (prefer `output: "htmlAndMathml"`,
   `trust: false`, `throwOnError: false`, bounded `maxExpand`/`maxSize`), behind
   the existing `marked` + DOMPurify pipeline. No CDN, no remote fonts, no
   telemetry. Do not ship MathJax for this use case.
3. **Parser:** accept only paired `$$…$$` display and inline `$…$` where the
   opener is not followed by whitespace and the closer is neither preceded by
   whitespace nor followed by a digit/`$`; ignore escaped `\$`. This keeps
   `$5`, `$5 and $3` and `$8** ($5 + $3)` as currency text. Leave code spans,
   code fences, links and tables untouched.
4. **Streaming:** do not render an unterminated delimiter mid-stream; either
   delay math tokens until the closing delimiter arrives or keep the previous
   completed render and re-render on completion/debounce. Malformed TeX must fall
   back to escaped source text, never raw HTML.
5. **Accessibility/print/theme:** preserve KaTeX's MathML/src text (add
   `<semantics>`/`<annotation>` back to the DOMPurify allowlist; default DOMPurify
   strips them), allow horizontal scroll on display math, use theme text colour
   and no external fonts, and keep print/export plain-text copies.

## What the local model actually does (measured)

Experiment: `assistant/experiments/math_rendering/` — `plan.md` was committed
before data collection; raw responses in `result.json`, verification in
`verification.md`, summary in `result.md`.

- Model: `qwen4:35b-a3b-q4_K_M`, local Ollama, 7 fixed prompts (6 math + 1
  currency), 2 system conditions (`plain` and `tex`), `temperature=0`, seed 42,
  `num_ctx=4096`, `num_predict=512`, `think=false`.
- **Notation:** plain used TeX in 4/6 math prompts; the tex instruction reached
  **6/6 balanced** math answers (display pairs 10 vs 6, inline pairs 27 vs 4),
  adding fractions, sum-with-subscript and derivative notation.
- **Correctness:** **7/7 in both conditions** by manual review; zero truncated
  responses.
- **Latency:** median 2.537 s plain vs 2.873 s tex (**1.132×**, within the
  pre-registered 1.2× bar). One first-call plain outlier (13.48 s) skewed the
  mean; treat latency as a smoke test on one host, not a benchmark.
- **Currency:** both conditions left `$8`/`$5`/`$3` plain. A naive
  whitespace-delimiter rule falsely matched `$8** ($5 + $3)`; the refined
  closer-followed-by-digit rule removed every false match while preserving all
  math pairs.

## Renderer candidates

| Candidate | Measured/packaged size | Coverage & accessibility | Local/privacy fit | Verdict |
|---|---|---|---|---|
| **KaTeX 0.19.1** (MIT) | 4,045,207 B unpacked (`npm view`); packed extract 4.4 MB: `katex.min.js` 267 KB, `katex.min.css` 24 KB, fonts 1.1 MB / 60 files | Fractions, powers, sqrt, Greek, sums, matrices all rendered in 0.029–0.150 ms/expr (100 iterations, Node); default `htmlAndMathml` emits `<math>` + `<annotation>` | Fonts ship in the package and are served from the app origin; no network; `trust:false` disables unsafe commands; MIT | **Recommended** |
| MathJax 4.1.3 / mathjax-full 3.2.2 | 19.97 MB / 34.30 MB unpacked (`npm view`) | Excellent TeX coverage; larger API/asset surface; can emit assistive MathML with extra setup | Can run locally, but 5–8× package footprint for constructs the chat needs rarely | Not for this pass |
| Server-side / markdown-it renderer | Extra backend/Node build path; would need a new service or Python TeX stack | Could centralize rendering but adds latency/process and a second renderer to keep secure | Must still bundle KaTeX/fonts or ship HTML; more surface | Not needed |
| Deliberately limited Unicode/SVG | No runtime dependency | Cheap for fractions/superscripts/Greek, but matrices, roots, big operators and arbitrary TeX are poor; SVG text needs custom accessibility | Safest/smallest | Keep as the **fallback** when KaTeX is unavailable or fails |

Measured caveats for the implementation decision:

- `marked-katex-extension@5.1.13` declares peer `katex >=0.16 <0.19` and would
  conflict with KaTeX 0.19.1; either pin a compatible KaTeX/extension pair or
  write a small local `marked` tokenizer/renderer adapter around KaTeX. The
  adapter also owns our currency rules, code-span skipping and error spans, so
  a local adapter is the better fit.
- DOMPurify in the current frontend **keeps the `<math>/<mrow>/<mi>` shell** from
  KaTeX but **drops `<semantics>`/`<annotation>`** by default. Configure
  `ADD_TAGS: ['semantics', 'annotation']` (and keep the existing HTML/SVG rules)
  and test that XSS payloads are still stripped. Also test that the MathML
  `annotation` text cannot be linkified/grounded.
- A stale `.msg-assistant .content .katex-display` rule already exists in
  `frontend/src/styles/markdown.css` but does not match the current
  `.msg-markdown` container; add the real display-overflow rule and remove or
  align the stale selector.
- Re-measure the built frontend bundle and real browser streaming/font loading
  after installing; the package metadata above is a sizing guide, not a bundle
  measurement.

## Security and privacy constraints for the implementation

- Rendering untrusted model output: KaTeX converts TeX to a restricted HTML/MathML
  tree; run the **existing DOMPurify sanitize** after the markdown renderer.
  Use `trust: false` (no `\href`, `\url`, `\htmlClass`, raw HTML commands),
  `throwOnError: false` (a visible error span, never a throw that blanks the
  message), and bounded `maxExpand`/`maxSize` to stop macro/expansion blow-ups.
- Never allow model-authored raw HTML to pass through; keep the existing
  DOMPurify tests and add math-specific XSS cases.
- KaTeX fonts/CSS are bundled from the package through Vite; no CDN, no Google
  Fonts, no external stylesheet, no telemetry, no new network request. Verify
  the built assets contain no external URL.
- Preserve `ExternalLinkGuard` and `/image-proxy` behavior for markdown links and
  images. `enforceImageSources` operates on `<img>` tags; test that math output
  neither creates bypassing images nor loses the image proxy rewrite.
- Grounding (`utils/grounding.ts`) and file-link walkers (`utils/fileLinks.ts`)
  operate on DOM text nodes after sanitize; add `.katex` (and MathML containers)
  to their `SKIP_SELECTOR` so numbers/names/symbols inside math are never
  underlined or linkified.

## Integration points and test matrix

| Surface | Change needed | Tests |
|---|---|---|
| `frontend/src/utils/markdown.ts` | Local marked math tokenizer/renderer adapter (parse `$$…$$` and currency-safe `$…$`, skip code/links/tables); KaTeX import/CSS; sanitize with MathML allowlist | Inline/display/fraction/power/sum/Greek/matrix rendering; `$5`, `$5 and $3`, `$8** ($5 + $3)` stay plain; code fences/inline code untouched; malformed `\frac{1}{` falls back safely; `<script>`/`onerror`/`javascript:` stripped; `\href` disabled |
| `frontend/src/components/chat/MessageContent.tsx` | Stream/final path uses the shared renderer; avoid rendering incomplete math during streaming; keep raw copy/sources behavior | Streaming partial delimiter does not inject broken HTML; final render matches; link/image/grounding passes still work; math text not annotated by `fileLinks`/`grounding` |
| `FileViewer.tsx`, `TaskForm.tsx` | Automatically inherit the shared renderer; display math scrolls horizontally; print/theme colours | `.md` with math previews; print has no clipped wide equations; dark/light contrast |
| `assistant/backend/pipeline/transcript.py` | Keep plain-text transcript/export as the raw TeX/Unicode source (no renderer) | Transcript contains original math text, not HTML |
| `static`/styles | Bundle KaTeX CSS/fonts locally; `.msg-markdown .katex-display { overflow-x: auto; }`; theme variables; reduced-motion none needed | No external font/CDN URLs in built output; light/dark/print check; no layout jump |
| Prompt contract (shipped 2026-12-19) | Compact math notation rule in `build_system_prompt` | `test_llm_client.py` pins the rule; re-run the 7-prompt probe with the real prompt if changing it; falsifier: currency `$` wrapped as math or correctness regression |

Suggested end-to-end verification before shipping: `npm run check`, the
7-prompt probe with the actual prompt contract, an XSS/DoMPurify suite,
link/image/grounding regression tests, print/theme checks and a built-bundle
size/net-URL inspection.

## Implementation record (shipped 2026-12-19)

- **Dependency:** `katex@0.19.1` added to `frontend/package.json` /
  `package-lock.json`; its CSS/fonts are imported locally via
  `katex/dist/katex.min.css` (no CDN or external font request).
- **Parser:** `utils/math.ts` registers a `marked` inline extension for
  `$...$` inline and `$$...$$` display math with the currency-safe rule: opener
  not followed by whitespace/`$`, closer not preceded by whitespace/`$` and not
  followed by a digit/`$`; escaped `\$` is ignored; code spans/fences, links and
  escaped dollars are left to marked. `throwOnError: false`, `trust: false`,
  bounded `maxExpand`/`maxSize`; malformed complete TeX becomes a safe
  `katex-error` span, incomplete/streaming delimiters stay plain text until
  closed. `markdown.ts` keeps KaTeX's `<semantics>`/`<annotation>` through
  DOMPurify (`ADD_TAGS`/`ADD_ATTR`).
- **Consumers:** `MessageContent`, `FileViewer` and `TaskForm` inherit the one
  `renderMarkdown`; grounding and file-link walkers skip `.katex` nodes;
  transcript/export stays raw text. `styles/markdown.css` gives display math
  horizontal overflow and inherits theme text colour; the stale
  `.msg-assistant .content .katex-display` selector was replaced.
- **Prompt contract:** `build_system_prompt` includes the compact `$...$` /
  `$$...$$` rule with plain-text/Unicode fallback and plain-text currency.
- **Tests:** `frontend/src/utils/math.test.ts` covers fractions/powers/sum/
  Greek/matrix rendering, MathML/annotation survival, chained currency
  (`$8** ($5 + $3)`), code/link/escaped-dollar isolation, image-proxy
  coexistence, malformed/partial TeX, and XSS payloads; grounding/fileLinks
  tests pin `.katex` skipping; `test_llm_client.py` pins the prompt rule.
- **Still to verify in a browser when deployed:** built bundle/font loading,
  screen-reader output, print styling and streaming reflow of a live answer; the
  generated probe in `assistant/experiments/math_rendering/` can re-run after
  deployment to confirm the prompt contract in the real system prompt.

## Implementation plan (original approval plan)

1. **Approve** adding KaTeX (locally bundled, no other dependency) and write a
   small `marked` adapter with the currency-safe delimiter rule; do not rely on
   the incompatible extension version.
2. Add `math.test.ts` (parser/delimiters/XSS/currency/code/malformed) and extend
   `markdown.test.ts`; update `grounding`/`fileLinks` skip selectors with tests.
3. Wire `MessageContent` streaming (render completed blocks only), CSS/theme/
   print, DOMPurify MathML tags; check `FileViewer`/`TaskForm`/transcript.
4. Add the compact math notation instruction to the prompt in a separately
   approved prompt change; re-run `assistant/experiments/math_rendering/` with
   the real prompt and require the bar in `plan.md` (including currency safety)
   before enabling by default. Keep plain-text/Unicode fallback everywhere.
