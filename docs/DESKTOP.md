# Desktop packaging (P6a)

**Question.** Which packaging gives a double-clickable app on macOS, Windows and
Linux, keeps all inference local, and does not fight the Docker backend that
already exists?

**Answer.** **Electron** (owner's decision, 2026-12-10). Both candidates load the
existing SPA unchanged and both can own the backend's lifecycle. The update path
decided it: electron-updater's differential downloads, staged rollouts and
provider ecosystem were worth more to the owner than the footprint, for a
launcher that updates rarely. The measurements below are unchanged — Tauri is
still the smaller option at **11 MB / ~150 MB RAM** against Electron's
**275 MB / ~500 MB RAM**, at the same start time.

The numbers below were measured on this host on 2026-12-10 against the running
prod stack (`https://localhost:8444`). Bars and falsifiers were pre-registered in
`plans/2026-12-10-p6a-desktop.md` before any of it was built.

## Measurements

| | Electron 40 | Tauri 2 | PWA | Install script + browser (today) |
|---|---|---|---|---|
| **Loads the app** | Yes. Loaded, then one cookie sign-in and the chat UI rendered (`header: Carl`, composer present, no login form). | Yes: `PageLoadEvent::Finished` fired on the remote URL with the self-signed cert. Sign-in not driven — the shell exposes no automatable handle. | **No.** Chrome reports `no-manifest`: the SPA has no manifest and no service worker, so it is not installable. | Yes. |
| **Cold start** (process start → page loaded, median of 3, first discarded) | **318 ms** | **~340 ms** (317, 400) | — | **288 ms** (Chrome 159, fresh profile) |
| **Footprint** | **275 MB** (`Electron.app`) | **11 MB** binary (uses the system WebKit) | 0 — a browser tab | 0 |
| **Memory with the app open** | **498 MB** across 7 processes | **112 MB** + ~35 MB WebKit web-content | one browser tab | one browser tab |
| **Owns the backend** (`docker compose up`, wait for health, surface failure) | **Yes**, measured: started a stopped Compose project and reported `healthy` in **1.5 s**, reading Docker's own healthcheck so no TLS is involved. | Assessed, not measured: `std::process::Command` does the same; nothing about it is Tauri-specific. | **No** — a page cannot start a local process. | Manual: a terminal and `docker compose up -d`. |
| **Self-signed Caddy cert** | Loads, with an 8-line `certificate-error` handler scoped to `localhost`. | Loads with no extra code — its macOS webview accepts the server trust. | Browser warning (the cert is untrusted: `curl` without `-k` fails). | Browser warning. |
| **Update path** | `electron-updater` → a remote feed. Must stay opt-in under the no-phone-home rule. | `tauri-plugin-updater` → a remote feed, same rule. | Browser-managed. | None. |
| **Cross-platform** | macOS measured here. Windows/Linux need CI runners with their SDKs. | Same. Rust toolchain added to the build path. | — | — |

## Why Electron (the decision)

The spike recommended Tauri on footprint. The owner chose Electron on **updates**:

- `electron-updater` does differential downloads and staged rollouts and speaks
  to any provider (a static file on our own domain is enough). Tauri's updater is
  first-party and adequate, but younger and with fewer of those controls.
- The shell is updated rarely — the UI ships in the Docker image — so the cost of
  a heavier shell is paid once at install, while the update path is used for the
  life of the app.
- The footprint cost is real and accepted: ~275 MB installed and ~500 MB RSS with
  the window open, measured.

What this commits P6b to:

- `electron-builder` in the build path, producing `latest-mac.yml` / `latest.yml` /
  `latest-linux.yml` next to the artifacts.
- The feed stays **self-hosted and off by default**: with `UPDATE_FEED_URL` unset
  the app makes no update request at all.
- Unsigned macOS builds cannot silently auto-install reliably; the shipped
  behaviour is check → notify → download → open the installer, which works
  signed or unsigned and upgrades to auto-install when a Developer ID exists.

## Why Tauri was the spike's recommendation

- **The shell is thin.** It shows a local web UI that already exists. Neither
  runtime is doing work the app needs, so the 264 MB and ~350 MB of RAM that
  Electron adds buy nothing here.
- **Same start time.** 318 ms vs ~340 ms is noise; cold start does not
  discriminate, so it should not decide either.
- **The cost is build plumbing, not runtime.** Tauri needs `rustup` and the
  platform SDKs in CI. That is a one-time setup, and it is the honest price.

Electron would be the right answer if the updater or a Node-ecosystem plugin
were load-bearing. They are not: the shell has no Node code beyond spawning
`docker`.

## Prerequisites this measurement found (independent of the shell)

1. **Trust the local certificate once.** Today the cert is untrusted: `curl`
   without `-k` fails and every browser warns. Electron needed a scoped override;
   Tauri happened to accept it. A trusted local cert (mkcert, or `caddy trust`)
   removes the warning for the browser path *and* the per-shell overrides. This is
   the highest-value fix whichever packaging wins.
2. **The shell must own Docker.** The backend is a Compose project; measured
   cold start is 1.2 s from container start to `Assistant started`, and a shell
   can wait on Docker's healthcheck rather than polling the app. A missing Docker
   must be a visible message, not a blank window.
3. **Signing is still out of reach** (no Developer ID). Distribution is
   right-click-open on macOS and a SmartScreen warning on Windows until that
   changes. Notarized installers are P6b's blocker, not the shell's.

## Limits

- **One host:** macOS 26 arm64. Windows and Linux are *not* measured; their
  column is what CI would need, not a run.
- **No signing**, so the first-run experience on another machine is documented
  from platform rules, not observed.
- **PWA** was measured by Chrome's installability check, not by installing it.
  The blocker is structural: a page cannot start the Docker stack.
- **Tauri sign-in/chat not driven** — no CDP-equivalent handle. Its webview fired
  the load-finished event on the app URL, which is what "it renders" rests on.
- Footprint compares a Tauri single binary with Electron's `dist` directory; a
  packaged Tauri `.app` adds its icon and `Info.plist`, a packaged Electron app
  is comparable to the `dist` figure.

## Method

- Electron: `BrowserWindow` + scoped `certificate-error` handler; cold start from
  `process.uptime()` at `did-finish-load`; memory summed over its process tree.
- Tauri: `build.frontendDist` pointing at `https://localhost:8444/`, cold start
  from `Instant` in `main()` to `PageLoadEvent::Finished`; memory = binary RSS +
  the WebKit web-content delta.
- Incumbent: headless Chrome with a fresh profile, process start → `readyState
  === 'complete'`.
- Backend lifecycle: a throwaway Compose project with a healthcheck, so measuring
  it did not stop the stack the owner was using.

## P6b — the shell (shipped 2026-12-10)

`desktop/` is the Electron app. It owns the window, the Docker lifecycle and the
update check; the assistant itself is unchanged behind it.

- **Window** on `https://localhost:8444/` (prod). `APP_URL` overrides it.
- **Docker**: reads the engine through its API (`dockerode`), not by parsing CLI
  text, and runs `docker compose up -d` when the container is not healthy. The
  states live in one table (`healthy`, `starting`, `unhealthy`, `missing`,
  `docker-unavailable`, `failed`, `timeout`) that the splash, the error page and
  the tray all read. A bounded (`40`-line) tail of Docker's own output travels
  with the failure, so a broken pull explains itself without a terminal. The
  error page offers the three installers and a **Check again** button; the app
  never installs Docker itself. Quitting leaves the stack running, because the
  browser path shares it; `File → Stop Backend…` and the tray are the deliberate
  stop.
- **Updates**: `electron-updater` against `UPDATE_FEED_URL`. Unset — the default —
  means the app makes no update request at all, and the menu says so. Set, it
  checks once at launch and from the menu, then: available → prompt → download
  with progress → "Restart and install". If the install cannot run (unsigned
  macOS), the download is revealed in Finder instead of failing silently.
- **Menu**: Reload, Open in Browser, Stop Backend, the standard edit roles (the
  webview needs them for copy/paste), and Check for Updates.
- **Tray**: the backend's state and a details dialog (state, container, compose
  path, Docker's output), Check for updates, Stop backend, Show window. The stack
  outlives the window, so its status needs a surface that is not a window.
- **Preload**: one narrow bridge (`retry`, `openExternal`, `target`) used only by
  the two local pages. The SPA loaded over HTTPS gets nothing from it.

Measured artifacts from `npm run dist:mac` on this host:

| artifact | size |
|---|---|
| `MyDigitalAssistant.app` (installed) | 277 MB |
| `.dmg` | 108 MB |
| `.zip` (what the updater downloads) | 105 MB |

Tests: 17 `node --test` cases over the two modules with logic — Docker health
and start/timeout/failure, and the update state machine including "no feed means
no request". They run in `scripts/agent-gates.sh --desktop` and in `--full`.

### Standalone install (shipped 2026-12-10)

The `.dmg` no longer needs a checkout:

- `.github/workflows/desktop-images.yml` publishes the backend image to GHCR
  (`ghcr.io/bozzltron/mydigitalassistant.ai`) on a `v*` tag.
- the app carries its own stack (`desktop/resources/stack`: image-based compose
  file, `Caddyfile`, the two SearXNG config files) as `extraResources`, **outside
  the asar**, and copies it into `userData/backend/` on first run;
- the copy keeps the **project name `mydigitalassistantai`**, so the existing
  `assistant-data` volume — the brain — resolves instead of looking empty;
- the bundled `Caddyfile` uses `tls internal`, so there are no certificate files
  to generate on the machine;
- `.env` is written once, with a generated `SEARXNG_SECRET`, and **never
  overwritten** — it holds `DB_KEY`;
- if a brain volume already exists and no `DB_KEY` is available, the app
  **refuses to start** and names the file to edit, rather than creating a second,
  empty brain beside the real one;
- `.github/workflows/desktop-release.yml` builds mac/win/linux on a `desktop-v*`
  tag, fails if electron-builder produced no `latest*.yml`, and attaches the
  artifacts to the release with `gh`;

### Ollama

The container can be healthy while Ollama is down, so the shell probes
`127.0.0.1:11434/api/tags` after the window loads and says what to start. A
reachable Ollama with zero models is reported as its own case.

### Shipping it

1. `git push` — the workflows only exist on the pushed branch.
2. Publish the image: **Actions → desktop-images → Run workflow** with the app
   version (a `v*` tag does the same). The first push creates the GHCR package
   **private**, so an installer pulling it unauthenticated fails; make it public
   once (Packages → the image → Package settings → Change visibility) or the
   first-run pull needs a `docker login ghcr.io`.
3. Tag the installer: `git tag desktop-v0.1.0 && git push origin desktop-v0.1.0`.
   The matrix builds mac/win/linux, refuses a build with no `latest*.yml`, and
   attaches the artifacts to a GitHub Release.

First-run cost, measured: the image is **1.81 GB**, so a fresh install waits for
that pull once. Pin a version by setting `ASSISTANT_IMAGE` in
`userData/backend/.env` instead of following `:latest`.

Not done in P6b:

- **Signing/notarization** — no Developer ID, so silent macOS auto-install is
  unproven; the shipped path reveals the download instead. The CI sets
  `CSC_IDENTITY_AUTO_DISCOVERY=false` so an unsigned build stays reproducible.
- **Feed hosting** — the build now emits `latest-mac.yml` (version, sizes,
  sha512, relative URLs) next to the zip, so the feed is a static directory:
  upload both, point `UPDATE_FEED_URL` at it. Where that directory lives is a
  deployment decision, not a code one.
- **Windows/Linux builds** — the configs exist (`nsis`, `AppImage`) and the
  release workflow builds them on their own runners; only macOS was built and
  run here. One Windows caveat: the sandbox default is `$HOME/Documents/Agent/…`,
  and Compose on Windows has `USERPROFILE`, not `HOME`, so a Windows install
  should set `SANDBOX_DIR_PROD` in `userData/backend/.env`.
- **Packaged compose path** — a packaged build has no checkout beside it, so
  `COMPOSE_FILE` must point at one (documented in `desktop/README.md`).

## Next

Pick Tauri 2; move the three prerequisites into the build; make the updater
opt-in and documented; then decide the signing story before calling it
distributable.
