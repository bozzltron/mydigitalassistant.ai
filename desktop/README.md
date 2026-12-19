# Desktop shell

An Electron window on the assistant that already runs in the browser. It owns
three things and nothing else:

1. **The window** — loads `https://localhost:8444/` (prod) over Caddy, trusting
   the self-signed certificate for loopback only.
2. **The backend's lifecycle** — reads Docker's healthcheck, runs
   `docker compose up -d` when it is down, and shows a real message when Docker
   is missing instead of a blank window.
3. **The update check** — `electron-updater` against a feed you host, off unless
   `UPDATE_FEED_URL` is set.

Inference, memory and search stay where they were: in Ollama and the containers.
This process never talks to a model.

## Run

```bash
cd desktop
npm install
npm start
```

## Build

```bash
npm run dist:mac     # dmg + zip (signed only if a Developer ID is available)
npm run dist:win     # NSIS installer — needs a Windows runner
npm run dist:linux   # AppImage — needs a Linux runner
```

Artifacts land in `desktop/dist/`. Unsigned macOS builds open with a
right-click → Open; see `docs/DESKTOP.md`.

## First-run setup

The window opens on a local setup page (`assets/setup.html`) until the prerequisites
are ready. The main process checks, and the page shows:

- **Docker** — `lib/setup.js` distinguishes missing CLI, Compose plugin missing,
  daemon stopped, socket permission denied, and ready; it also reports Docker memory
  below the README's 8 GB recommendation as a warning. The CLI is resolved from PATH
  plus well-known install locations on every check (`/usr/local/bin`,
  `/opt/homebrew/bin`, Docker Desktop's bundled bin) because a Finder-launched app has
  a minimal PATH and `spawn('docker')` would otherwise fail with ENOENT. Installer
  links (Docker Desktop, Docker Engine) are opened in the real browser.
- **Backend** — the bundled stack is provisioned only after Docker is ready; the
  compose output tail and first-pull status are shown on the same page.
- **DB_KEY** — if a brain volume exists without a key, provisioning writes `.env`
  with `DB_KEY=` blank and the page names the file; **Check again** re-runs
  provisioning once the key is added.
- **Ollama** — `lib/ollama.js` checks reachability and compares `/api/tags` against
  the required model names, not just the model count. Missing models can be pulled
  one at a time through Ollama's own `/api/pull` API with progress (no shell
  invocation); the page links the Ollama download for a missing install.

When all checks pass the page opens the assistant. **Help → Setup…** in the app menu
and the tray's **Setup…** item reopen it; **File → Reload** re-runs the whole check.
The preload bridge exposes only `getState`, `run`, `openApp`, `pullModel`,
`openExternal`, `target` and `onUpdate` to this local page — the HTTPS SPA gets no
bridge.

## Configuration

| variable | default | meaning |
|---|---|---|
| `APP_URL` | `https://localhost:8444/` | what the window loads (dev: `https://localhost:8443/`) |
| `COMPOSE_FILE` | unset | compose file to use; unset means a checkout's prod file, or the bundled stack when packaged |
| `BACKEND_CONTAINER` | `assistant-backend` | container whose healthcheck it reads |
| `UPDATE_FEED_URL` | unset | static directory with `latest-mac.yml`; unset = no update request ever |

An installed build carries its own stack in `resources/stack` and provisions it
into `userData/backend/` on first run: compose file, `Caddyfile`, SearXNG config,
and a `.env` with a generated `SEARXNG_SECRET`. That `.env` is never rewritten —
it holds `DB_KEY` — and if a brain volume exists without a key the app refuses to
start rather than create a second, empty brain.

Set `ASSISTANT_IMAGE` to override the image the bundled stack pulls
(`ghcr.io/bozzltron/mydigitalassistant.ai:latest` by default).

## Tests

```bash
npm test          # node --test lib/*.test.js
```

The modules with logic are tested without Electron: `lib/setup.js` (Docker
missing/stopped/permission/compose/memory), `lib/stack.js` (Docker health, start,
timeout, failure), `lib/ollama.js` (required model names and pull progress),
`lib/provision.js` (`.env` and the brain-volume guard) and `lib/updates.js` (the
update state machine, including "no feed means no request").

## Layout

```
main.js           window, menu, boot sequence, setup-state machine
preload.js        the narrow bridge for the local setup page
lib/setup.js      Docker CLI/daemon/Compose/memory readiness checks
lib/stack.js      Docker lifecycle and backend states
lib/provision.js  first-run copy of the bundled stack + .env
lib/ollama.js     host Ollama probe (required model names) + /api/pull
lib/updates.js    update state machine
assets/setup.html local readiness/onboarding page
resources/icon.png app icon
resources/stack/  the bundled Compose stack carried by the installer
```
