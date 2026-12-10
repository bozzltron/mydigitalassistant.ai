# Desktop packaging (P6a)

**Question.** Which packaging gives a double-clickable app on macOS, Windows and
Linux, keeps all inference local, and does not fight the Docker backend that
already exists?

**Answer.** **Tauri 2** for the build (P6b), unless the update ecosystem is
decisive — then Electron. Both load the existing SPA unchanged and both can own
the backend's lifecycle. Tauri does it in **11 MB / ~150 MB RAM**; Electron in
**275 MB / ~500 MB RAM**, for the same start time.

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

## Why Tauri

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

## Next (P6b, if approved)

Pick Tauri 2; move the three prerequisites into the build; make the updater
opt-in and documented; then decide the signing story before calling it
distributable.
