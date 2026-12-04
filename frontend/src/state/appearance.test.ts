import { describe, it, expect, beforeEach } from 'vitest'
import {
  applyAppearance,
  clampRadius,
  isValidColor,
  resetAppearance,
  setAccentColor,
  setFontChoice,
  setRadius,
} from './appearance'
import { setSettings } from './settings'

const DEFAULTS = {
  accentColor: null as string | null,
  fontChoice: 'system' as const,
  radius: 10,
}

describe('appearance', () => {
  beforeEach(() => {
    localStorage.clear()
    setSettings(DEFAULTS)
    const root = document.documentElement
    root.style.removeProperty('--accent')
    root.style.removeProperty('--accent2')
    root.style.removeProperty('--user-msg-border')
    root.style.removeProperty('--font')
    root.style.removeProperty('--radius-sm')
    root.style.removeProperty('--radius-md')
    root.style.removeProperty('--radius-lg')
    root.style.removeProperty('--radius-xl')
  })

  it('accepts colour syntaxes CSS will parse and refuses everything else', () => {
    for (const value of [
      '#fff',
      '#0f766e',
      '#0f766e80',
      'rgb(15, 118, 110)',
      'rgba(15, 118, 110, 0.5)',
      'hsl(174, 78%, 25%)',
      'hsla(174, 78%, 25%, 0.5)',
    ]) {
      expect(isValidColor(value), value).toBe(true)
    }
    for (const value of ['red', 'url(https://example.com/x.png)', '#12345', 'rgb(1,2)', '', 'javascript:alert(1)']) {
      expect(isValidColor(value), value).toBe(false)
    }
  })

  it('clamps the base radius to 0-20 and falls back for non-numbers', () => {
    expect(clampRadius(0)).toBe(0)
    expect(clampRadius(10)).toBe(10)
    expect(clampRadius(25)).toBe(20)
    expect(clampRadius(-5)).toBe(0)
    expect(clampRadius(Number.NaN)).toBe(10)
  })

  it('applies accent, font and the derived radius scale to the root', () => {
    setSettings({ accentColor: '#ff0000', fontChoice: 'serif', radius: 14 })
    applyAppearance()

    const root = document.documentElement
    expect(root.style.getPropertyValue('--accent')).toBe('#ff0000')
    // The active-state partner (alerts button, unread badge) follows the accent.
    expect(root.style.getPropertyValue('--accent2')).toBe('#ff0000')
    expect(root.style.getPropertyValue('--user-msg-border')).toBe('#ff0000')
    expect(root.style.getPropertyValue('--font')).toContain('Georgia')
    expect(root.style.getPropertyValue('--radius-sm')).toBe('8px') // 14 * 0.6
    expect(root.style.getPropertyValue('--radius-md')).toBe('14px')
    expect(root.style.getPropertyValue('--radius-lg')).toBe('20px') // 14 * 1.4
    expect(root.style.getPropertyValue('--radius-xl')).toBe('25px') // 14 * 1.8
  })

  it('refuses an invalid colour and leaves the previous token in place', () => {
    expect(setAccentColor('#0f766e')).toBe(true)
    expect(document.documentElement.style.getPropertyValue('--accent')).toBe('#0f766e')

    expect(setAccentColor('url(https://evil.example/x.png)')).toBe(false)
    expect(document.documentElement.style.getPropertyValue('--accent')).toBe('#0f766e')
  })

  it('persists a change and survives a reload of the stored settings', () => {
    setFontChoice('mono')
    setRadius(4)
    const saved = JSON.parse(localStorage.getItem('assistant_settings')!)
    expect(saved.fontChoice).toBe('mono')
    expect(saved.radius).toBe(4)
  })

  it('reset returns every token to the shipped default', () => {
    setAccentColor('#ff0000')
    setFontChoice('serif')
    setRadius(20)

    resetAppearance()

    const root = document.documentElement
    expect(root.style.getPropertyValue('--accent')).toBe('')
    expect(root.style.getPropertyValue('--accent2')).toBe('')
    expect(root.style.getPropertyValue('--user-msg-border')).toBe('')
    expect(root.style.getPropertyValue('--radius-md')).toBe('10px')
    expect(root.style.getPropertyValue('--font')).toContain('system-ui')
  })
})
