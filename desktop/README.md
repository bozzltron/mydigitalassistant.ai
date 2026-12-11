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

The two modules with logic are tested without Electron: `lib/stack.js` (Docker
health, start, timeout, failure) and `lib/updates.js` (the update state machine,
including "no feed means no request").

## Layout

```
main.js          window, menu, boot sequence, certificate scope
lib/stack.js     Docker lifecycle and backend states
lib/provision.js first-run copy of the bundled stack + .env
lib/ollama.js    host Ollama probe
lib/updates.js   update state machine
assets/          splash and backend-error pages
build/icon.png   app icon source
```
