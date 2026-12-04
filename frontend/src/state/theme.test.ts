import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import {
  resolveTheme,
  applyTheme,
  setTheme,
  startThemeWatcher,
  stopThemeWatcher,
  type ThemeChoice,
} from './theme'
import { setSettings } from './settings'

/**
 * matchMedia is not implemented by jsdom, so each test installs a controllable
 * one. `setMatches` also fires the registered `change` listeners, which is what
 * the live OS-follow case depends on.
 */
function installMatchMedia(initial: boolean) {
  const listeners = new Set<() => void>()
  const media = {
    matches: initial,
    media: '(prefers-color-scheme: dark)',
    addEventListener: (_event: string, cb: () => void) => listeners.add(cb),
    removeEventListener: (_event: string, cb: () => void) => listeners.delete(cb),
  }
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    configurable: true,
    value: vi.fn(() => media),
  })
  return {
    setMatches(value: boolean) {
      media.matches = value
      listeners.forEach((cb) => cb())
    },
  }
}

describe('theme', () => {
  beforeEach(() => {
    localStorage.clear()
    setSettings('theme', 'system')
    stopThemeWatcher()
  })

  afterEach(() => {
    stopThemeWatcher()
  })

  it('resolves system from the OS preference and passes overrides through', () => {
    expect(resolveTheme('system', true)).toBe('dark')
    expect(resolveTheme('system', false)).toBe('light')
    expect(resolveTheme('light', true)).toBe('light')
    expect(resolveTheme('dark', false)).toBe('dark')
  })

  it('writes the resolved theme to the document root and persists the choice', () => {
    installMatchMedia(true)
    setTheme('light')
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(JSON.parse(localStorage.getItem('assistant_settings')!).theme).toBe('light')

    setTheme('system')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })

  it('follows an OS change while the choice is system', () => {
    const mm = installMatchMedia(false)
    setSettings('theme', 'system')
    startThemeWatcher()
    expect(document.documentElement.dataset.theme).toBe('light')

    mm.setMatches(true)
    expect(document.documentElement.dataset.theme).toBe('dark')
  })

  it('does not follow an OS change after an explicit light choice', () => {
    const mm = installMatchMedia(true)
    setTheme('light')
    startThemeWatcher()

    mm.setMatches(false)
    expect(document.documentElement.dataset.theme).toBe('light')
  })

  it('applies a choice directly without a watcher', () => {
    installMatchMedia(true)
    const choices: ThemeChoice[] = ['light', 'dark', 'system']
    choices.forEach((choice) => {
      applyTheme(choice)
      expect(document.documentElement.dataset.theme).toBe(
        resolveTheme(choice, true)
      )
    })
  })
})
