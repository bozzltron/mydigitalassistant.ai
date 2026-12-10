import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

// The calendar page's layout is CSS, and jsdom computes no layout, so the two
// defects found on 2026-12-10 can only be pinned by reading the stylesheet.
// Both were visible in a real WebKit render and invisible to the component
// tests:
//
// 1. The page was a `max-width: 1200px` column with no height. `body` is
//    `overflow: hidden`, so anything past the fold — the whole agenda — was
//    clipped and unreachable. Every other page owns the viewport.
// 2. A `<caption>` on the month table, positioned absolutely so it would not
//    print twice, made WebKit reserve a ~300px caption slot: the first week
//    started a third of the way down the grid. `aria-label` names the table
//    with no slot.

const CSS = readFileSync(join(__dirname, 'CalendarPage.module.css'), 'utf8')
const LAYOUT = readFileSync(join(__dirname, '../../styles/layout.css'), 'utf8')
const TSX = readFileSync(join(__dirname, 'CalendarPage.tsx'), 'utf8')
// Comments name the element they removed; match code only.
const TSX_CODE = TSX.replace(/\/\*[\s\S]*?\*\//g, '')

function rule(selector: string): string {
  const match = CSS.match(new RegExp(`\\${selector} \\{([^}]*)\\}`, 's'))
  if (!match) throw new Error(`no rule for ${selector}`)
  return match[1]
}

describe('calendar page layout', () => {
  it('fills the viewport through the shared page shell', () => {
    // The page used to be a `max-width: 1200px` column with no height, and
    // `body { overflow: hidden }` clipped the agenda below the fold.
    expect(TSX_CODE).toContain('class="page-shell"')
    const shell = LAYOUT.match(/\.page-shell \{([^}]*)\}/s)
    expect(shell).not.toBeNull()
    expect(shell![1]).toMatch(/height:\s*100vh/)
    expect(shell![1]).toMatch(/display:\s*flex/)
    expect(CSS).not.toMatch(/max-width:\s*1200px/)
  })

  it('stretches the month table over the remaining height', () => {
    expect(rule('.month')).toMatch(/flex:\s*1/)
    expect(rule('.table')).toMatch(/height:\s*100%/)
  })

  it('pins the weekday band to 16px', () => {
    // Left to padding + line-height it measured 28px, then 22px; both read as a
    // second header under the page bar. 1rem minus the row's 1px border is 16px
    // total, measured in Chrome and WebKit.
    expect(rule('.weekday')).toMatch(/height:\s*calc\(1rem - 1px\)/)
  })

  it('names the month table without a caption (a caption slot broke WebKit)', () => {
    expect(TSX_CODE).toContain('aria-label={monthLabel(month())}')
    expect(TSX_CODE).not.toContain('<caption')
  })
})
