# MyDigitalAssistant.ai

A privacy-first cognitive digital assistant that remembers, learns, and
error-corrects. All inference runs locally through Ollama; nothing leaves your
machine unless you explicitly opt into an external search backend.

**Current alpha: `v0.11.26-alpha`** — what is in it is in
[`docs/RELEASE_NOTES.md`](docs/RELEASE_NOTES.md). Alpha software, built for a
single household, not hardened for untrusted multi-user input or exposure beyond
localhost.

## What it is

Most assistants are stateless: every conversation starts from zero, and the model
weights never change. This one keeps a memory instead. Facts you tell it are
stored as **frames** (entities, concepts, events) with key/value **slots**, a
confidence score, and the episode they came from. It recalls them by semantic
search and by walking a graph of typed associations, and it revises them when you
correct it — keeping the old value in an audit trail rather than overwriting it.

Learning happens entirely in that memory layer. The model weights stay frozen.

- **Remember** — facts persist across sessions and are recalled by meaning, not
  keyword.
- **Learn** — a utility model extracts facts from every turn *before* the answer
  is generated, so the reply can acknowledge what was just stored.
- **Correct** — contradict it and the correction is parsed, validated against
  sources, and applied through a belief-revision ladder.
- **Search locally** — web search defaults to a local SearXNG instance. Results
  are retrieval-only unless they pass extraction as corroborated facts.
- **Read the web** — `fetch_url` fetches and extracts a page, honouring
  `robots.txt`; see [`docs/FETCHING.md`](docs/FETCHING.md).
- **Schedule** — "add an AI briefing to my mornings" creates a real task in
  memory; each daily run's output is ordinary memory you can ask about later.
- **See the calendar** — `/schedule` reads an iCalendar file the agent writes,
  plus the scheduled tasks; see [`docs/CALENDAR.md`](docs/CALENDAR.md).
- **Reach you** — outbound email notifications over SMTP, opt-in; replies are not
  read. See [`docs/EMAIL.md`](docs/EMAIL.md).
- **One brain per person** — household members sign in locally and each account's
  memory is its own database, encrypted with that account's own data key; see
  [`docs/IDENTITY.md`](docs/IDENTITY.md).
- **Talk** — hands-free voice mode with silence detection and local
  transcription.
- **Export** — download any conversation as a plain-text transcript.
- **See it** — a Brain Observatory graph and a trace panel showing what was
  searched, learned, and conflicted.
- **Sit on the desktop** — an Electron app that owns the Docker stack and opens
  the same UI; see [`docs/DESKTOP.md`](docs/DESKTOP.md).

Architecture and the memory model are documented in
[`assistant/AGENTS.md`](assistant/AGENTS.md).

## Privacy — what is actually enforced

A checked-in verifier asserts each of these:

```bash
docker compose exec assistant python -m assistant.scripts.verify_security
```

- **All LLM inference is local** — Ollama on `127.0.0.1:11434`. No cloud LLM
  provider exists in the codebase.
- **Web search goes through local SearXNG.** The local proxy forwards the distilled
  query to the engines enabled in `searxng/settings.yml` (currently Brave, Mojeek,
  Bing, Wikipedia and Startpage), so search queries leave the machine. See
  [`docs/SECURITY.md`](docs/SECURITY.md) for the full egress table.
- **Optional Brave Search API is opt-in** (`BRAVE_ENABLED=true` + `BRAVE_API_KEY`).
  When enabled, sanitized query text and your IP are sent to Brave. Direct
  `fetch_url`/`download_file` calls, `/image-proxy`, `/og-preview`, opt-in maps tiles
  and opt-in SMTP email are the other outbound paths; each is listed in
  [`docs/SECURITY.md`](docs/SECURITY.md).
- **No telemetry, analytics, or phone-home code.** The desktop app makes no
  update request unless you set `UPDATE_FEED_URL`.
- **Every published port binds loopback.** Caddy (`8443` dev, `8444` prod), the
  Vite dev server (`5174`) and SearXNG (`8080` dev, `8081` prod) are all
  `127.0.0.1` only; Caddy is the single surface that serves the app.
- **The brain is a local SQLite database.** A brain is encrypted when it has a
  key: each household member's brain uses that member's own data key, and one
  member's key cannot open another's. `DB_KEY` is the legacy key for an install
  without accounts, and still works.
- **Secrets live in `.env`** (gitignored); only `.env.example` is committed.

## Requirements

- Docker and Docker Compose
- **Docker Desktop with 8 GB of memory** (Settings → Resources → Memory).
  Ollama runs on the **host**, not in a container, so the Docker VM's memory is
  memory the models cannot use — and Docker Desktop's 16 GB default is more than
  this stack needs. The assistant's containers use ~0.6 GB steady and a
  `docker build` peaks ~2–3 GB. On the 48 GB reference box, 16 GB starved the
  models: loading the 27B left 283 MB free and 31.9 GB of swap in use. 8 GB is the
  working figure; if you build images while another project's ~5 GB stack is in the
  same VM, stop that stack for the build or raise the limit to 10 GB. A change here
  restarts the VM, and every container with it.
- Ollama running on the **host** (not in a container), with these models pulled:

  ```bash
  # Required — the minimum fleet (~41 GB on disk):
  ollama pull qwen4:35b-a3b-q4_K_M  # chat + tools (35B MoE, 3B active)
  ollama pull qwen3.5:4b            # extraction + routing + compute
  ollama pull qwen3-embedding:0.6b  # embeddings
  ollama pull tev1:0.8b             # decision model: "does this need an action?"

  # Optional tiers — opt-in, each adds a model load:
  ollama pull nimble                # the completion nudge (off by default)
  ollama pull qwen3.8:27b           # MAX escalation (off by default)
  ```

  Emptying a role's model disables its feature cleanly rather than failing — see
  `docs/MODEL_SELECTION.md` for the minimum fleet and what each tier buys. The desktop
  app's setup page checks Docker and these model names on first run, links the
  installers, and offers a Pull button for missing required models.

- Recommended host environment so large models stay resident between turns —
  reloading a 27B model costs tens of seconds. **The host daemon also caps how many
  models stay loaded at once (default 3), and the warm set already fills that** — a
  fourth model evicts a warm one, so the next normal turn pays a reload:

  ```bash
  # macOS — the Ollama.app daemon reads these at launch:
  launchctl setenv OLLAMA_KEEP_ALIVE -1
  launchctl setenv OLLAMA_MAX_LOADED_MODELS 4
  # ...then quit and reopen Ollama.app for them to take effect.

  # Linux / a manually-run `ollama serve`: put them in the service environment
  # (or `export` them before starting it).
  ```

  `4` = the warm set (chat/tools, utility, embedding, decision) plus one on-demand
  tier. The cap defaults to 3, and a fourth model evicts a warm one, so it is
  already the smallest number that keeps the warm set intact.

  **A fifth slot does not buy coexistence on a 48 GB host.** Measured 2026-10-24
  with Docker capped at 8 GB and the cap raised to 5: after a normal turn all four
  warm models were resident, and the very next Max turn left **only the 27B** —
  the memory wasn't there, so Ollama evicted them regardless of the slot budget.
  If you do have the headroom (≥64 GB, or a host without a 6.5 GB editor and a
  Supabase stack running), 5 keeps the 27B next to the warm set. Otherwise budget
  the chat model's reload (~20–30 s) after a Max turn. See
  `docs/MODEL_SELECTION.md` for the measurements.

## Install

Two ways in. Both need the requirements above; the desktop app needs no checkout.

### Desktop app

Download the latest installer from the
[releases page](https://github.com/bozzltron/mydigitalassistant.ai/releases):
`.dmg` (Apple Silicon), `.exe` (Windows) or `.AppImage` (Linux).

The build is **unsigned** — no Developer ID — so the first launch is
right-click → Open on macOS, and a SmartScreen warning on Windows. On first run
the app copies its bundled Compose stack into its application-data directory,
shows a setup checklist, starts the stack, waits for the container's healthcheck,
checks Ollama and the required models, then opens the UI at `https://localhost:8444`.

- The setup checklist checks Docker (not installed, not running, socket permission,
  or Compose plugin missing are separate states), the backend container, and
  Ollama. It never installs Docker or Ollama: each missing item links the
  installers and offers **Check again**; missing required models are listed with a
  **Pull** button (they total about 41 GB) and Docker memory under 8 GB is shown as
  a warning. The first backend pull can take a few minutes and is not counted
  against the health timeout. Help → Setup… and the tray reopen the checklist.
- Backend images come from `ghcr.io/bozzltron/mydigitalassistant.ai`.
- `UPDATE_FEED_URL` is unset by default, so no update request is made. Point it at
  a directory hosting `latest-mac.yml` / `latest.yml` / `latest-linux.yml` to turn
  checks on.
- Quitting leaves the backend running (the browser path shares it); **Stop
  Backend** in the menu and the tray stop it deliberately.

Operator detail, including the first-run `.env` and the brain-volume guard, is in
[`docs/DESKTOP.md`](docs/DESKTOP.md).

### From source

1. **Create your config** and set at least your timezone (inside Docker an unset
   `TZ` means UTC, so "9am" would not be your morning):

   ```bash
   cp .env.example .env
   # edit .env: set TZ=America/Chicago (or your zone)
   # required: set SEARXNG_SECRET=$(openssl rand -base64 32)
   # optional: set DB_KEY=$(openssl rand -hex 32) to encrypt the brain at rest
   ```

2. **Start the services** — the development stack, which is what `docker compose`
   means by default here:

   ```bash
   docker compose up -d
   ```

   The production stack is `docker compose -f docker-compose.prod.yml up -d`
   and serves `https://localhost:8444`; the difference matters for page and API
   paths and for which session cookie you get. See
   [`docs/DEPLOYMENT_MODES.md`](docs/DEPLOYMENT_MODES.md).

3. **Open the assistant:** https://localhost:8443

   Run `./scripts/local-cert.sh` once per machine (it uses `mkcert`, already
   installed on this host): it issues a certificate signed by a local CA and
   trusts that CA, so the browser loads `https://localhost:8443` with no warning.
   Without it the old self-signed cert is untrusted and the browser warns.

4. **Check health:**

   ```bash
   curl -k https://localhost:8443/health   # via Caddy
   curl http://127.0.0.1:8000/health       # backend directly, bare-metal only
   ```

5. **Create a household member** (the CLI runs in a container — no host Python
   needed), then sign in as them in the browser:

   ```bash
   ./assistant/bin/assistant users add alice
   ./assistant/bin/assistant chat
   ```

Useful CLI commands:

```bash
./assistant/bin/assistant status
./assistant/bin/assistant memory list
./assistant/bin/assistant db backup
./assistant/bin/assistant db restore <backup-file>
```

## Configuration

Everything is set in `.env`; `.env.example` documents each option with its
default. The ones you are most likely to touch:

| Setting | Purpose | Default |
|---|---|---|
| `TZ` | Your local zone — makes the daily task clock mean your morning | host-local |
| `DB_KEY` | The legacy shared key: encrypts a single-brain install, and is the fallback when no account key is passed | unset |
| `CHAT_MODEL` / `UTILITY_MODEL` / `EMBEDDING_MODEL` | The role-based model fleet | `qwen4:35b-a3b-q4_K_M` / `qwen3.5:4b` / `qwen3-embedding:0.6b` |
| `DAILY_TASKS_TIME` | When the scheduled-task clock fires | `09:00` |
| `BRAVE_ENABLED` + `BRAVE_API_KEY` | Opt into the external Brave search backend | off |
| `SEARCH_BASE_URL` | SearXNG endpoint (Compose points it at the `searxng` service) | `http://127.0.0.1:8080` |
| `EMAIL_ENABLED` + `SMTP_*` / `EMAIL_TO` | Outbound notifications | off |
| `MAPS_ENABLED` | Basemap tiles, fetched from OpenFreeMap | off |

The desktop app reads its own variables, documented in
[`desktop/README.md`](desktop/README.md): `APP_URL`, `COMPOSE_FILE`,
`BACKEND_CONTAINER`, `UPDATE_FEED_URL`.

Model selection rationale lives in [`docs/MODEL_SELECTION.md`](docs/MODEL_SELECTION.md).

## Development

**Backend** — tests and lint run in the built image:

```bash
docker run -it --rm -v $(pwd):/app -w /app assistant ruff check .
docker run -it --rm -v $(pwd):/app -v assistant-test-data:/app/data -w /app -e DATABASE_PATH=/app/data/assistant-test.db assistant pytest assistant/tests/ --timeout=20
```

**Frontend** — the SolidJS dev server hot-reloads on `http://localhost:5174` (the
container listens on 5173 and is published on 5174):

```bash
cd frontend && npm run check   # lint + typecheck + tests
```

**Desktop shell** — plain Node, no Electron needed for the logic:

```bash
cd desktop && npm test              # node --test lib/*.test.js
cd desktop && npm start             # run the shell against the repo's stack
cd desktop && npm run dist:mac      # build an installer
```

**Full gate** — the one gate that runs before a commit. The steps live in the
script, not in this file:

```bash
scripts/agent-gates.sh --full
```

It runs evidence hygiene (`pii-guard.sh`), the ledger audit, the desktop shell's
tests, `run_ci.sh` (dead-code check, frontend lint/test/build, critical-path
tests, then the full backend suite in **plain and encrypted** DB modes), the
security check, and finally stamps the tree it certified — the stamp
`.githooks/pre-push` requires. That list is a reading aid: the script is the gate,
so change it rather than a copy of it.

**Security verification** on its own:

```bash
docker compose exec assistant python -m assistant.scripts.verify_security
```

Guide for contributors (and agents): [`RUNBOOK.md`](RUNBOOK.md). Design
principles and conventions: [`AGENTS.md`](AGENTS.md) and
[`assistant/AGENTS.md`](assistant/AGENTS.md). Agent runbooks and model
assignment: [`docs/AGENTIC_WORKFLOW.md`](docs/AGENTIC_WORKFLOW.md).

## Documentation

- [`docs/RELEASE_NOTES.md`](docs/RELEASE_NOTES.md) — what is in each release
- [`docs/TODO.md`](docs/TODO.md) — open known issues (not fixed in this alpha)
- [`docs/TESTING.md`](docs/TESTING.md) — testing strategy
- [`docs/SECURITY.md`](docs/SECURITY.md) — security model and verification
- [`docs/IDENTITY.md`](docs/IDENTITY.md) — household sign-in, per-account brains, keys
- [`docs/DESKTOP.md`](docs/DESKTOP.md) — the desktop app, packaging and updates
- [`docs/CALENDAR.md`](docs/CALENDAR.md) — the calendar page and its ICS contract
- [`docs/EMAIL.md`](docs/EMAIL.md) — outbound notifications
- [`docs/SEARCH.md`](docs/SEARCH.md) — router, backends, relevance gate, extraction
- [`docs/FETCHING.md`](docs/FETCHING.md) — `fetch_url` and robots policy
- [`docs/MAPS.md`](docs/MAPS.md) — map files and tile fetching
- [`docs/FILES.md`](docs/FILES.md) — file sandbox and document handling
- [`docs/MODEL_SELECTION.md`](docs/MODEL_SELECTION.md) — model fleet rationale
- [`docs/DEPLOYMENT_MODES.md`](docs/DEPLOYMENT_MODES.md) — dev vs prod compose
- [`docs/AGENTIC_WORKFLOW.md`](docs/AGENTIC_WORKFLOW.md) — agent runbooks (`ship-feature`, `self-improve`) and per-agent models

## What this alpha is not

- Not multi-user hardened — it is one household's app. Accounts are per-person
  with their own brains, but there is no admin UI, no roles, and no defence
  against a member who is hostile to the machine.
- Not feature-frozen — interfaces and data shapes may change between alphas.
- Not signed. Desktop builds open with right-click → Open on macOS until a
  Developer ID exists, and silent auto-install is therefore unproven.
- Updates are implemented but off: nothing is checked until you host a feed and
  set `UPDATE_FEED_URL`.
- The default tool path does not stream the answer token-by-token; you see
  progress stages, then the complete answer.

## License

See [`LICENSE`](LICENSE).
