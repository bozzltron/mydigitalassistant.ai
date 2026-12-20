/* @refresh reload */
import { createEffect, createSignal, ErrorBoundary, Show } from 'solid-js'
import { render } from 'solid-js/web'
import { MetaProvider } from '@solidjs/meta'
import { Router } from '@solidjs/router'
import { routes } from './routes'
import { fetchUser, setUser, user } from './state/user'
import ExternalLinkGuard from './components/ui/ExternalLinkGuard'
import 'katex/dist/katex.min.css'
import './styles/index.css'
import { startThemeWatcher } from './state/theme'
import { authChecked, authEnabled, authUser, checkAuth } from './state/auth'
import LoginPage from './components/auth/LoginPage'
import { applyAppearance } from './state/appearance'
import { setActingUser } from './services/actingUser'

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

// Auth first, then the account inside that session's brain.
//
// `/users` is served from the signed-in member's own brain, so calling it before
// the session exists is a 401 and leaves no acting account. With auth off it is
// the same call as before.
void (async () => {
  await checkAuth()
  if (!authEnabled() || authUser()) await fetchUser()
  setReady(true)
})()

// A new session needs the account inside **its** brain resolved before a route
// mounts. Clearing the previous account first is what makes signing in as a
// different member safe: the old acting id is not reused for one turn while
// `/users` is in flight. The effect tracks `authUser` only, so the clears it
// performs cannot re-trigger it.
createEffect(() => {
  if (!authUser()) return
  setUser(null)
  setActingUser(null)
  void fetchUser()
})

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
        <Show
          when={!authEnabled() || (authUser() && user())}
          fallback={authUser() ? <div class="app-loading">Loading…</div> : <LoginPage />}
        >
          <Router base="/">
            {routes}
          </Router>
        </Show>
      </Show>
    </ErrorBoundary>
  </MetaProvider>
), document.getElementById('root')!)