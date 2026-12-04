import { settings, setSettings, saveSettings } from './settings'

/**
 * P2 appearance tokens.
 *
 * Three bounded tokens, not a stylesheet: an accent colour, a font stack chosen
 * from an allowlist, and a corner-radius scale. Every value is applied through
 * `style.setProperty`, so user input is a *value*, never CSS text — a crafted
 * string cannot inject a rule. The font is a key into a fixed map, not a stack
 * the user types, for the same reason.
 */

export const FONT_STACKS = {
  system:
    "system-ui, -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', Roboto, 'Helvetica Neue', sans-serif",
  serif: "Georgia, 'Iowan Old Style', 'Times New Roman', serif",
  mono: "ui-monospace, 'SF Mono', SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace",
} as const

export type FontChoice = keyof typeof FONT_STACKS

const COLOR_RE =
  /^(#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|rgba?\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*(,\s*[\d.]+\s*)?\)|hsla?\(\s*[\d.]+\s*,\s*[\d.]+%\s*,\s*[\d.]+%\s*(,\s*[\d.]+\s*)?\))$/

/** A colour value the CSS parser will accept; anything else is refused. */
export function isValidColor(value: string): boolean {
  return COLOR_RE.test(value.trim())
}

/** The base radius, clamped to a sane range so one setting cannot flatten or round everything. */
export function clampRadius(value: number): number {
  if (!Number.isFinite(value)) return 10
  return Math.min(20, Math.max(0, Math.round(value)))
}

const RADIUS_SCALE: Array<[string, number]> = [
  ['--radius-sm', 0.6],
  ['--radius-md', 1],
  ['--radius-lg', 1.4],
  ['--radius-xl', 1.8],
]

/** Put the saved tokens on the document root; defaults fall back to the stylesheet. */
export function applyAppearance(): void {
  if (typeof document === 'undefined') return
  const root = document.documentElement

  // `--accent2` is the lighter partner used by active toggles, the unread badge
  // and the "For You" button. A custom accent that moved only `--accent` left
  // those surfaces on the shipped teal, which read as "the picker did nothing".
  if (settings.accentColor && isValidColor(settings.accentColor)) {
    root.style.setProperty('--accent', settings.accentColor)
    root.style.setProperty('--accent2', settings.accentColor)
    // The user-message stripe is the "this is yours" marker; it is an accent
    // surface too, and it stayed the shipped teal under a custom accent.
    root.style.setProperty('--user-msg-border', settings.accentColor)
  } else {
    root.style.removeProperty('--accent')
    root.style.removeProperty('--accent2')
    root.style.removeProperty('--user-msg-border')
  }

  const stack = FONT_STACKS[settings.fontChoice] ?? FONT_STACKS.system
  root.style.setProperty('--font', stack)

  const base = clampRadius(settings.radius)
  for (const [token, factor] of RADIUS_SCALE) {
    root.style.setProperty(token, `${Math.round(base * factor)}px`)
  }
}

/** Returns false when the value is not a colour; nothing is written in that case. */
export function setAccentColor(value: string | null): boolean {
  if (value !== null && !isValidColor(value)) return false
  setSettings('accentColor', value)
  saveSettings()
  applyAppearance()
  return true
}

export function setFontChoice(choice: FontChoice): void {
  if (!(choice in FONT_STACKS)) return
  setSettings('fontChoice', choice)
  saveSettings()
  applyAppearance()
}

export function setRadius(value: number): void {
  setSettings('radius', clampRadius(value))
  saveSettings()
  applyAppearance()
}

export function resetAppearance(): void {
  setSettings({ accentColor: null, fontChoice: 'system', radius: 10 })
  saveSettings()
  applyAppearance()
}
