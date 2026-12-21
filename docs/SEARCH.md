# Search — architecture and contracts

How the assistant identifies a search target, retrieves it, learns from it, and
renders its imagery. Search is one of the project's **two sources** (the user and
the internet); this file is the map so the plumbing is maintained, not
rediscovered. Read it before changing anything on the search path.

## The pipeline

```
user turn
  → Router        task_router.route → classify_with_llm (utility model)
                  → task_type, wants_search, search_query
  → Reasoner      reasoner.classify_intent (heuristic, no LLM) → plan.search_needed
  → Veto / force  storage-style turns veto search; force_search (scheduled) overrides;
                  user-supplied content de-prioritises search
  → QUERY         classification.search_query  OR  distill_search_query(message)
                  (skip the search entirely when the distiller declines)
  → Backend       WebSearchTool → SearXNGBackend (default) | BraveBackend (opt-in)
                  web results + videos (+ Brave image index)
  → Filter        filter_relevant (embedding-distance gate)
  → Extract       snippets (+ Brave full-page fetch) → slots/associations → memory
  → Prompt        results + "Facts you just stored this turn" → system prompt
  → Media         search_info.image_results → media.ts → the message hero
```

Each stage's home:

| Stage | File |
|---|---|
| Router | `pipeline/task_router.py` (`classify_with_llm`, `ClassificationResult`) |
| Reasoner | `pipeline/reasoner.py` (`classify_intent`, `Plan.search_needed`) |
| Query selection + orchestration | `pipeline/orchestrator.py` (`_run_turn`, "7b. Execute search") |
| Query distillation / sanitising | `pipeline/search.py` (`distill_search_query`, `sanitize_query`) |
| Backends | `pipeline/search.py` (`SearXNGBackend`, `BraveBackend`, `WebSearchTool`) |
| Relevance gate | `pipeline/search.py` (`filter_relevant`) |
| Extraction | `pipeline/extractor.py` (`extract_facts_from_search`, `extract_facts_from_document`) |
| Media selection | `frontend/src/utils/media.ts` (`searchMedia`, `getHeroMedia`) |
| Image proxy / OG preview | `backend/main.py` (`/image-proxy`, `/og-preview`) |

## 1. The query is distilled, never the raw message

**This is the rule that makes search find the target.** The query that leaves is:

```python
query = classification.search_query or await distill_search_query(request.message, llm)
if not query:
    plan.search_needed = False   # no concrete external target: do not search
```

- The **router** emits `search_query` when it wants search — a short keyword query.
- When the router produced none (forced/scheduled search, `skip_route`, a vetoed
  router), **`distill_search_query`** turns the request into a focused query with
  the utility model, **or returns `None`** when there is no concrete external
  target ("prices for these items", "findings first") — and the turn does not
  search at all.
- **Do not fall back to `sanitize_query(request.message)`.** `sanitize_query` only
  strips conversational filler; it cannot turn an instruction into a target. That
  fallback is how the engine came to search the assistant's *own task scripts*
  ("Monitor and alert for Mozilla release dates…") and return "how to search"
  results. `sanitize_query` is still applied to whatever leaves (filler, length
  cap) — it is the last step, not the fallback.

Distiller prompt contract (`_DISTILL_PROMPT` in `search.py`): one query, concrete
subject, instruction words dropped, `NONE` when there is no concrete target.

## 2. When search runs (and when it does not)

`plan.search_needed` is set by the reasoner (`task_type == "search"`, or memory
sufficiency `NONE` on an info-seeking query) and forced for scheduled tasks
(`force_search`, because a standing task must not answer from yesterday's frames).
It is **suppressed** by:

- the **router veto** for storage-style turns (`wants_search is False`),
- **user-supplied content** — a turn that transforms content the user pasted
  answers from that content; search must not become the subject.

**The trigger (measured, `assistant/experiments/search_trigger*/`):** the router's
`wants_search` decides. Measured across three classes, unambiguous external was
sound (8/8) and stable knowledge was quiet (8/8), but **borderline** recall
(recommendation / "recent research") was only **3/10**. The fix has two parts, both
in the decision path: the router prompt now treats a current source that answers
*better* as a reason to search (recommendations, "recent research", freshness
cues), and the router's explicit `wants_search=True` now **forces** search —
symmetric with its veto — when memory is empty, overriding the reasoner's coarse
length heuristic. All four numbers are now **100%**. The router's judgment wins in
both directions; a stored answer is never overridden (the force requires
`sufficiency == NONE`).

## 3. Backends

| | Default | Opt-in |
|---|---|---|
| Web | **SearXNG** (`SEARCH_BASE_URL`, local) | **Brave** (`BRAVE_ENABLED` + `BRAVE_API_KEY`) |
| Images | — | **Brave image index** (`search_images`) |
| Videos | SearXNG video results | Brave `videos` section (free) |

`WebSearchTool` picks the backend from config; `SearchBackend` is the ABC. A new
backend implements `search()`; `search_images()` defaults to `[]` so a backend
without an image index needs no change.

### Egress: SearXNG is a local proxy

The default backend is a **local SearXNG endpoint**, not an offline index. Each query
is forwarded by SearXNG to the upstream engines enabled in `searxng/settings.yml`;
currently that roster is **Brave, Mojeek, Bing, Wikipedia and Startpage**. Those
requests leave the machine even when the optional direct Brave backend is off.
SearXNG's image proxy may also fetch result images.

The full outbound-egress table — including optional Brave, `fetch_url`/`download_file`,
`/image-proxy`, `/og-preview`, opt-in maps tiles and opt-in SMTP email — lives in
[`docs/SECURITY.md`](SECURITY.md). Do not describe default search as on-device.

**A Brave turn spends one request when LLM Context drives it, two on the
`/web/search` fallback** (web + images; image API limits are in §6), so quota is
the binding constraint for opt-in Brave. Measured
(`assistant/experiments/search_query_reuse/`), a **query-keyed response cache is
not worth building**: 39% of queries repeat, but the repeats are **scheduled
tasks** (interactive repeat rate 1%, scheduled 76%) — and those run with
`force_search=True` because a standing task must see new information, so caching
them would serve stale results. The quota driver is scheduled-task *volume* (51%
of search turns from 18 recurring queries); the lever is task cadence, or routing
tasks to the free local SearXNG, not a cache.

**The trace names the endpoint.** `SearchInfo.endpoint` (`llm_context` | `web`)
rides the trace and the persisted episode, and the badge reads *Searched via
Brave · LLM Context*, so the two — which return different kinds of result — are
distinguishable after the fact.

### Local recall (geo) — deliberately not built

The LLM Context endpoint can return `grounding.poi` and `grounding.map[]` (place
name, URL, snippets) for location-aware queries — but **only if we send a
location**. `enable_local` alone does nothing: Brave's docs say local recall is
used "if a location is provided (`X-Loc-Lat`/`X-Loc-Long`, or `X-Loc-City`)", and
`grounding.map` comes back empty otherwise (confirmed on live calls). So it is a
**disclosure decision, not a feature toggle**:

- **The API does not infer location, and has no anonymous mode.** Brave's own
  consumer "near me" uses the device IP, generalised and never stored — that is
  **not** available through the API. Via the API, "near me" means handing Brave a
  location.
- **Brave retains what we send for up to 90 days.** Per Brave's Search API Privacy
  Notice, queries — and anything attached to them — are kept up to 90 days for
  billing and troubleshooting; Zero Data Retention is Enterprise-only. Brave does
  not profile or sell, but a city attached to a query is still a city on their side
  for 90 days.
- **Most queries carry their own place.** "venues in Austin", "coffee downtown" —
  the location is already in the query, so ordinary search answers them with **no
  extra disclosure**. The only genuinely new capability is a *placeless* "near
  me", which is exactly the case that requires giving up a location.

**Decision: not built.** If ever revisited, the bar is a place the *user* stated
(memory or `.env`), city-level only, opt-in, sent only for a placeless location
query — **never coordinates, never a default location on every search.** Recorded
here so it is not rediscovered as an idea without the reason.

**Brave is the only permitted direct non-local search backend** (it does not profile
users or sell query data); SearXNG's upstream engines are a separate, configured egress
path documented in [`docs/SECURITY.md`](SECURITY.md). A **sensitive query is gated by
consent** *before* it is sent to Brave (`classify_query_sensitivity` →
`consent_required`); the search does not execute until the user consents. This is a
hard privacy rule — see the root `AGENTS.md`.

**Brave's LLM Context endpoint** (`/res/v1/llm/context`) returns pre-extracted,
relevance-ranked content chunks per URL (text, tables, code) instead of the single
`description` of `/web/search` — the channel Brave's docs recommend for agents.

- **LLM Context is the default, and it drives the whole turn.**
  `BRAVE_LLM_CONTEXT=true` (on by default) makes `BraveBackend.search()` use
  `/llm/context` *instead of* `/web/search`; the orchestrator skips its own
  page-fetch, **and the image index is not called** — `sources[].thumbnail`
  carries the imagery. So a Brave turn is **one request**. `snippet` = first
  chunk, the rest ride in `extra_snippets`, so the extraction path (§5) needs no
  change. Two consequences, accepted on the live dev→prod swap: **videos are
  lost** (the endpoint has no `videos` section) and result images are OG-class
  (`sources[].thumbnail`) rather than the 500px image index. The trade and the
  alternative shapes are in `assistant/experiments/brave_llm_context/plan.md`.
- **Fallback:** `BRAVE_LLM_CONTEXT=false` restores `/web/search` **plus** the image
  index (two requests); `/web/search` requests `extra_snippets=true` and folds the
  extras into extraction input (§5).

## 4. The relevance gate

`filter_relevant` drops results whose embedding sits below the threshold
(`SEARCH_MIN_RELEVANCE` 0.30 for SearXNG, `BRAVE_SEARCH_MIN_RELEVANCE` 0.20 for
Brave). It is **graceful by design**: if the embedder fails, all results pass, so a
dead embedder never blinds search. Brave extracts more aggressively (larger budget,
lower threshold, optional full-page fetch) because its index is cleaner.

## 5. Learning from the target (extraction and corroboration)

Search-derived facts enter memory only when they are accurate and useful:

1. **Extract from snippets first** (`extract_facts_from_search`). Brave's content
   is already in the snippets — the LLM Context chunks (default) or the
   `/web/search` `extra_snippets` — folded into the extraction input, bounded per
   result (`_SEARCH_RESULT_TEXT_CHARS`); `snippet` stays lean for the prompt and
   the relevance gate. On the `/web/search` fallback the top pages are then
   **fetched** and extracted from full content (`extract_facts_from_document`);
   the LLM Context path skips that fetch — the chunks *are* the content.
   The page date (`sources[].age` → `SearchResult.published`) rides into both the
   prompt and the extraction input, so freshness is visible rather than assumed.
   Two further levers are deliberately **not** pursued — recorded here so they are
   not rediscovered as ideas without the reason: rebalancing the per-result text
   budget (`_SEARCH_RESULT_TEXT_CHARS` discards a rich URL's lower-ranked chunks,
   but the first 1000 chars are the best of them, so the gain is marginal against
   the hand-audited ground truth it would take to measure), and the `freshness`
   request parameter (the page date already lets the model weigh freshness, and
   pre-filtering by age risks cutting the pages that answer a *stable* query).
2. **Corroborate** — a fact from multiple independent domains gets a
   source-reliability bonus; high-stakes facts require ≥2 domains or are flagged.
3. **Dedup** against conversational slots by `(frame_name, value)`.
4. **Conflict and audit** — the confidence ladder auto-resolves; `slot_history` and
   the `conflicts` table preserve both sides.
5. **Per-slot provenance** — every slot carries `source_urls` and `source_domains`.
6. **The sources footer reflects what the turn used.** `_citations_from_search`
   prefers the URLs the extraction drew facts from (`source_urls`) over every
   result, falling back to the result URLs when it drew none. URLs are normalised
   (`normalize_url`), so near-duplicates such as `.../3.11//whatsnew/...` collapse
   instead of appearing twice.

## 6. Imagery

Search is the **only** source of imagery; nothing is rendered from memory.
Sources feed the hero, in order:

1. **Brave image index** (`image_results`) — images that match the *query*, with a
   reliable ~500px Brave-CDN copy (`thumbnail.src`) and the source image
   (`properties.url`). Preferred — but **only on the `/web/search` fallback**: the
   LLM Context default does not call it, so there is no `image_results`.
2. **Result thumbnails** — on the LLM Context default, `sources[].thumbnail`
   (OG-class, ~200px, often site chrome); on the fallback, web results' og:image.
   Logo/junk-filtered.

`media.ts`: `searchMedia` builds the list (image index first), `getHeroMedia`
**prefers a distinct full-resolution image** (a ~200px preview upscaled to the
message width is blurry). A preview-only hero gets `is-low-res` and renders near
its natural size rather than being stretched.

Measured (`assistant/experiments/image_quality/`): web-result previews are always
~200px; ~76% of web results carry a distinct full image at 1200–2048px; only ~9%
of full images are hotlink-blocked. Brave image thumbnails are 500px and reliable.

**Inline images are chosen by the model.** After the search results, the prompt
carries up to six candidates (`_format_image_candidates`) with their page titles,
and the rule: at most two, placed where they illustrate the point, using only
those URLs. The model has **not seen** the images, so its caption must be the
candidate's title — never a description of the picture. A live turn labelled
NASA's stock Apollo photo "An Anticrepuscular Rainbow Fan" because it trusted the
page's stale `og:image`; the caption rule turns that into an honest
"Image of the Day - NASA" instead of a confident wrong description.

Two defects are cleaned before a candidate is offered, both measured live
(`clean_image_url`): HTML entities are decoded (`&amp;` in a query string 400s),
and a joined URL is rejected — a page whose broken `og:image` is its own URL glued
onto an absolute one (`https://www.imaios.comhttps://cdn1.imaios.com/x.png`).
Logo/default-card filenames are filtered as site furniture. The UI enforces the
same set: `enforceImageSources` drops an inline image whose URL the turn's search
did not return, so the prompt's "only these URLs" is a rule, not a request.

**Known limit:** a candidate can still *be* the wrong picture — `og:image` is
chosen for social sharing and is sometimes stale or site chrome. Nothing here can
verify that an image depicts what the candidate title claims; the remote hero
(`getHeroMedia`) and this inline path share that exposure.

**Brave image API limits (read before raising `count` or the per-turn call count):**

- **Quota is shared with web search.** The image endpoint is part of the Search
  plan — one request per call, counted against the same pool ($5 / 1,000
  requests; **$5 free credits/month ≈ 1,000 free requests**, and the old free
  tier is gone). A Brave turn makes **two** requests (web + images), so the free
  ceiling is ~500 search turns/month. Capacity is **50 req/s**.
- **`count` is 1–200, default 50.** We send `min(num_results, 20)` (8 from the
  extraction budget). Image search is **not paginated** (no `offset`) — raise
  `count` to get more, not a page parameter.
- **`safesearch` accepts only `off` | `strict`** (default `strict`). `moderate`
  — valid for web — returns **422** here.
- **`q` is capped at 400 chars / 50 words.** Thumbnails are Brave-CDN, **500px
  wide**; `properties.url` is the source image and may be hotlink-blocked.
- **Errors:** `401` auth, `422` bad params, `429` rate limit, `404`.

## 7. Config (`.env`)

`SEARCH_BASE_URL`, `SEARCH_TIMEOUT`, `SEARCH_LANGUAGE`, `SEARCH_SAFESEARCH`,
`SEARCH_MIN_RELEVANCE`; `BRAVE_ENABLED`, `BRAVE_API_KEY`,
`BRAVE_SEARCH_MIN_RELEVANCE`. See `.env.example`.

## 8. Measuring (do this before changing the trigger or the gate)

- **Search-trigger rate** — measured across three classes
  (`assistant/experiments/search_trigger/` and `..._borderline/`): unambiguous
  external, stable knowledge, and borderline (recommendation / "recent research").
  All at 100% after the router-prompt + router-force fix. **Re-run both
  experiments after touching the router prompt or the search decision path.**
- **Corroboration** — from live searches, the share of extracted slots with ≥2
  independent `source_domains`; single-source facts are claims, not knowledge.
- The query that actually left is logged: `Reasoner triggered search for: …`, and
  `Search extraction: N slots, M assocs`. Read these before and after a change.

## Related

- `docs/FETCHING.md` — `fetch_url` and robots.txt policy.
- Root `AGENTS.md` (Web search) and `assistant/AGENTS.md` (Search Learning).
- `docs/MODEL_SELECTION.md` — the model behind extraction.
