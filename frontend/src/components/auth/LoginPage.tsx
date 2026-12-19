import { createSignal, Show } from 'solid-js'
import { login, recover } from '../../state/auth'

/**
 * The login gate, shown only when `AUTH_ENABLED=true`.
 *
 * A recovery key is the only alternative to the password (per-user encryption has
 * no escrow); the form says so rather than hiding the consequence.
 */
export default function LoginPage() {
  const [name, setName] = createSignal('')
  const [password, setPassword] = createSignal('')
  const [remember, setRemember] = createSignal(true)
  const [busy, setBusy] = createSignal(false)
  const [error, setError] = createSignal('')
  const [notice, setNotice] = createSignal('')
  const [mode, setMode] = createSignal<'login' | 'recover'>('login')
  const [recoveryKey, setRecoveryKey] = createSignal('')
  const [newPassword, setNewPassword] = createSignal('')

  const submit = async (event: Event) => {
    event.preventDefault()
    if (busy()) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      if (mode() === 'login') {
        const result = await login(name(), password(), remember())
        if (!result.ok) setError(result.error || 'Could not sign in.')
        // On success the auth gate re-renders into the app.
      } else {
        const result = await recover(name(), recoveryKey(), newPassword())
        if (result.ok) {
          setMode('login')
          setPassword(newPassword())
          setRecoveryKey('')
          setNewPassword('')
          setNotice('Password reset. Sign in with the new password.')
        } else {
          setError(result.error || 'Could not reset the password.')
        }
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <div class="login-page">
      <form class="login-card" onSubmit={submit}>
        <h1>MyDigitalAssistant.ai</h1>
        <p class="login-subtitle">
          {mode() === 'login'
            ? 'Sign in to your household.'
            : 'Reset your password with the recovery key you saved at registration.'}
        </p>

        <label for="login-name">Name</label>
        <input
          id="login-name"
          autocomplete="username"
          spellcheck="false"
          value={name()}
          onInput={(e) => setName(e.currentTarget.value)}
          required
        />

        <Show when={mode() === 'login'}>
          <label for="login-password">Password</label>
          <input
            id="login-password"
            type="password"
            autocomplete="current-password"
            value={password()}
            onInput={(e) => setPassword(e.currentTarget.value)}
            required
          />
          <label class="login-remember">
            <input
              type="checkbox"
              checked={remember()}
              onChange={(e) => setRemember(e.currentTarget.checked)}
            />
            Keep me signed in for 30 days
          </label>
        </Show>

        <Show when={mode() === 'recover'}>
          <label for="login-recovery">Recovery key</label>
          <input
            id="login-recovery"
            spellcheck="false"
            value={recoveryKey()}
            onInput={(e) => setRecoveryKey(e.currentTarget.value)}
            required
          />
          <label for="login-new-password">New password</label>
          <input
            id="login-new-password"
            type="password"
            autocomplete="new-password"
            value={newPassword()}
            onInput={(e) => setNewPassword(e.currentTarget.value)}
            required
          />
        </Show>

        <Show when={error()}>
          <p class="login-error" role="alert">
            {error()}
          </p>
        </Show>
        <Show when={notice()}>
          <p class="login-notice">{notice()}</p>
        </Show>

        <button class="login-submit" type="submit" disabled={busy()}>
          {busy() ? 'Working…' : mode() === 'login' ? 'Sign in' : 'Reset password'}
        </button>

        <button
          class="login-switch"
          type="button"
          onClick={() => {
            setMode(mode() === 'login' ? 'recover' : 'login')
            setError('')
            setNotice('')
          }}
        >
          {mode() === 'login'
            ? 'Forgot your password? Use the recovery key'
            : 'Back to sign in'}
        </button>
      </form>
    </div>
  )
}
