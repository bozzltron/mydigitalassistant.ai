import { settings, updateSetting } from './settings'

export type ThemeChoice = 'system' | 'light' | 'dark'
export type ResolvedTheme = 'light' | 'dark'

const DARK_QUERY = '(prefers-color-scheme: dark)'

/** The OS preference, defaulting to dark where matchMedia does not exist (tests aside). */
export function prefersDark(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return true
  return window.matchMedia(DARK_QUERY).matches
}

/**
 * `system` resolves from the OS; light/dark are explicit overrides.
 *
 * Pure, so a test can pin the mapping without touching the DOM.
 */
export function resolveTheme(choice: ThemeChoice, dark: boolean = prefersDark()): ResolvedTheme {
  if (choice === 'system') return dark ? 'dark' : 'light'
  return choice
}

/** Apply the resolved theme to the document root (the CSS reads `data-theme`). */
export function applyTheme(choice: ThemeChoice): void {
  if (typeof document === 'undefined') return
  document.documentElement.dataset.theme = resolveTheme(choice)
}

/** Persist a choice and apply it immediately. */
export function setTheme(choice: ThemeChoice): void {
  updateSetting('theme', choice)
  applyTheme(choice)
}

let stopWatching: (() => void) | null = null

/**
 * Apply the saved choice and, while it is `system`, follow OS changes live.
 *
 * The inline script in `index.html` does the same resolution before first paint;
 * this is the reactive half (and re-applies in case the store was loaded after).
 */
export function startThemeWatcher(): void {
  applyTheme(settings.theme)
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return
  const media = window.matchMedia(DARK_QUERY)
  const onChange = () => {
    if (settings.theme === 'system') applyTheme('system')
  }
  media.addEventListener?.('change', onChange)
  stopWatching = () => media.removeEventListener?.('change', onChange)
}

export function stopThemeWatcher(): void {
  stopWatching?.()
  stopWatching = null
}
