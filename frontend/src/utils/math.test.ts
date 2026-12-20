import { describe, expect, it } from 'vitest'
import { renderMarkdown } from './markdown'

describe('KaTeX math rendering in markdown', () => {
  it('renders inline and display TeX with MathML semantics preserved', () => {
    const html = renderMarkdown(
      'Add $\\frac{1}{3} + \\frac{1}{2} = \\frac{5}{6}$.\n\n$$\\sum_{k=1}^{n} k = \\frac{n(n+1)}{2}$$',
    )
    expect(html).toContain('class="katex"')
    expect(html).toContain('class="katex-display"')
    expect(html).toContain('<math')
    expect(html).toContain('<semantics>')
    expect(html).toContain('<annotation encoding="application/x-tex">')
    expect(html).toContain('<mfrac>')
    expect(html).toContain('class="katex"')
  })

  it('renders matrices and Greek letters', () => {
    const matrix = renderMarkdown(
      '$$\\begin{bmatrix} 19 & 22 \\\\ 43 & 50 \\end{bmatrix}$$',
    )
    expect(matrix).toMatch(/<mtable\b/)
    expect(matrix).toContain('katex-display')
    const greek = renderMarkdown('The discriminant is $\\Delta = b^2 - 4ac$.')
    expect(greek).toContain('katex')
    expect(greek).toContain('<annotation encoding="application/x-tex">' +
      '\\Delta = b^2 - 4ac</annotation>')
  })

  it('leaves currency as plain text, including chained amounts', () => {
    for (const text of [
      'It costs $5.',
      'A coffee costs $5 and a pastry costs $3.',
      'The total is **$8** ($5 + $3).',
      'Range $5-$10',
    ]) {
      const html = renderMarkdown(text)
      expect(html, text).not.toContain('class="katex"')
      expect(html, text).not.toContain('katex-error')
      expect(html, text).toContain('$')
    }
  })

  it('does not touch code fences, inline code, links or escaped dollars', () => {
    const fenced = renderMarkdown('```\n$x^2$\n```')
    expect(fenced).not.toContain('class="katex"')
    expect(fenced).toContain('$x^2$')

    const inline = renderMarkdown('Use `$x^2$` literally')
    expect(inline).not.toContain('class="katex"')
    expect(inline).toContain('$x^2$')

    const escaped = renderMarkdown('Price is \\$5 and math is \\$x$')
    expect(escaped).not.toContain('class="katex"')

    const linked = renderMarkdown('[math](https://example.com/$x$) and $y$')
    expect(linked).toContain('href="https://example.com/$x$"')
    expect(linked.match(/class="katex"/g)?.length).toBe(1)
  })

  it('keeps the image proxy and masked-source rules for markdown images', () => {
    const html = renderMarkdown('![a ship](https://cdn.example/ship.jpg) and $x$')
    expect(html).toContain('src="/image-proxy?url=https%3A%2F%2Fcdn.example%2Fship.jpg"')
    expect(html).toContain('class="katex"')
  })

  it('falls back safely for malformed or partial TeX without throwing', () => {
    expect(() => renderMarkdown('The answer is $\\frac{1}{$')).not.toThrow()
    const malformed = renderMarkdown('$$\\frac{1}{$$')
    expect(malformed).toContain('katex-error')
    expect(malformed).not.toContain('<script')
    // During streaming an unclosed delimiter stays plain text, not broken HTML.
    const partial = renderMarkdown('Working on $\\frac{1}{')
    expect(partial).not.toContain('class="katex"')
    expect(partial).toContain('$\\frac{1}{')
  })

  it('strips XSS payloads from math and raw HTML, with trust disabled', () => {
    const html = renderMarkdown(
      '$\\href{javascript:alert(1)}{click}$ <script>alert(2)</script> ' +
        '$<img src=x onerror=alert(3)>$',
    )
    expect(html).not.toContain('<script')
    expect(html).not.toContain('<img')
    expect(html).not.toContain('href="')
  })
})
