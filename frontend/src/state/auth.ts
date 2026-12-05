import { createSignal } from 'solid-js'

export interface AuthUser {
  id: number
  name: string
  display_name: string
  role: string
}

export const [authEnabled, setAuthEnabled] = createSignal(false)
export const [authUser, setAuthUser] = createSignal<AuthUser | null>(null)
export const [authChecked, setAuthChecked] = createSignal(false)

/**
 * Ask the server who we are.
 *
 * `/auth/me` is the single source of truth: with auth off it says so (the app
 * stays open), and with auth on it returns the session's user or null. The SPA
 * never decides on its own that someone is signed in.
 */
export async function checkAuth(): Promise<void> {
  try {
    const res = await fetch('/auth/me', { credentials: 'include' })
    const data = await res.json()
    setAuthEnabled(Boolean(data.auth_enabled))
    setAuthUser(data.user ?? null)
  } catch {
    // An unreachable auth endpoint must not blank the app: treat it as off.
    setAuthEnabled(false)
    setAuthUser(null)
  } finally {
    setAuthChecked(true)
  }
}

export async function login(
  name: string,
  password: string,
  remember: boolean
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch('/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({ name, password, remember }),
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    return { ok: false, error: data.detail || 'Could not sign in.' }
  }
  setAuthUser(data.user ?? null)
  return { ok: true }
}

export async function logout(): Promise<void> {
  await fetch('/auth/logout', { method: 'POST', credentials: 'include' })
  setAuthUser(null)
}

export async function recover(
  name: string,
  recoveryKey: string,
  newPassword: string
): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch('/auth/recover', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({
      name,
      recovery_key: recoveryKey,
      new_password: newPassword,
    }),
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) return { ok: false, error: data.detail || 'Could not reset.' }
  return { ok: true }
}
