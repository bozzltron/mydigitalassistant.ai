/* @refresh reload */
import { createSignal, ErrorBoundary, Show } from 'solid-js'
import { render } from 'solid-js/web'
import { MetaProvider } from '@solidjs/meta'
import { Router } from '@solidjs/router'
import { routes } from './routes'
import { fetchUser } from './state/user'
import ExternalLinkGuard from './components/ui/ExternalLinkGuard'
import './styles/index.css'
import { startThemeWatcher } from './state/theme'
import { authChecked, authEnabled, authUser, checkAuth } from './state/auth'
import LoginPage from './components/auth/LoginPage'
import { applyAppearance } from './state/appearance'

// Resolve the account **before any route renders**.
//
// Every page's data is user-scoped, and `actingUser()` throws rather than guessing a
// default — so a page that mounts first fails its first read. That is what a full
// refresh at /tasks did (the tasks were gone), at /files (an error toast and an empty
// list), and at /brain (it looked fine only because it fell back to a hardcoded id).
//
// `App`'s `useAppInit` awaited this too, but `App` is only the `/` route, so a refresh
// on any other route never ran it at all. One gate, at the entry, covers every route.
// The inline script in index.html applied the theme before first paint; this
// adds the live OS listener for `system` and re-applies the saved choice.
startThemeWatcher()
// The saved appearance tokens (accent / font / radius) are values on the root;
// applying them here keeps a reload identical to the live state.
applyAppearance()

const [ready, setReady] = createSignal(false)
void fetchUser().finally(() => setReady(true))
// Ask the server whether auth is on and who the session belongs to. This is
// additive: with AUTH_ENABLED=false it reports off and the app renders as before.
void checkAuth()

render(() => (
  <MetaProvider>
    <ErrorBoundary
      fallback={(err, reset) => (
        <div class="app-error" role="alert">
          <h2>Something went wrong</h2>
          <p class="app-error-detail">{String(err)}</p>
          <button class="btn-primary" onClick={() => reset()}>Try again</button>
        </div>
      )}
    >
      <ExternalLinkGuard />
      <Show when={ready() && authChecked()} fallback={<div class="app-loading">Loading…</div>}>
        <Show when={!authEnabled() || authUser()} fallback={<LoginPage />}>
          <Router base="/">
            {routes}
          </Router>
        </Show>
      </Show>
    </ErrorBoundary>
  </MetaProvider>
), document.getElementById('root')!)