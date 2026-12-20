import katex from 'katex'
import type { TokenizerAndRendererExtension } from 'marked'

export interface MathToken {
  type: 'math'
  raw: string
  text: string
  displayMode: boolean
}

function isEscaped(src: string, index: number): boolean {
  let slashes = 0
  for (let i = index - 1; i >= 0 && src[i] === '\\'; i -= 1) slashes += 1
  return slashes % 2 === 1
}

function findClosingDisplay(src: string, from: number): number {
  for (let i = from; i < src.length - 1; i += 1) {
    if (src[i] === '$' && src[i + 1] === '$' && !isEscaped(src, i)) return i
  }
  return -1
}

// Currency-safe inline closer: not preceded by whitespace, not followed by a
// digit or another `$`, and no newline inside. This keeps `$5`, `$5 and $3` and
// `$8** ($5 + $3)` plain text.
function findClosingInline(src: string, from: number): number {
  for (let i = from; i < src.length; i += 1) {
    const ch = src[i]
    if (ch === '\n') return -1
    if (ch !== '$' || isEscaped(src, i)) continue
    const before = src[i - 1] ?? ''
    const after = src[i + 1] ?? ''
    if (before === '' || /\s/.test(before)) return -1
    if (before === '$') continue
    if (after !== '' && (/\d/.test(after) || after === '$')) continue
    return i
  }
  return -1
}

export function renderLatex(text: string, displayMode: boolean): string {
  try {
    return katex.renderToString(text, {
      displayMode,
      throwOnError: false,
      trust: false,
      strict: 'ignore',
      output: 'htmlAndMathml',
      maxExpand: 1000,
      maxSize: 20,
    })
  } catch {
    return `<span class="math-error">${escapeHtml(text)}</span>`
  }
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

/** Marked inline extension: `$…$` inline and `$$…$$` display math via KaTeX. */
export const mathExtension: TokenizerAndRendererExtension = {
  name: 'math',
  level: 'inline',
  start(src: string) {
    let index = src.indexOf('$')
    while (index !== -1) {
      if (!isEscaped(src, index)) return index
      index = src.indexOf('$', index + 1)
    }
    return undefined
  },
  tokenizer(src: string) {
    if (src.startsWith('$$')) {
      const close = findClosingDisplay(src, 2)
      if (close === -1) return undefined
      const text = src.slice(2, close)
      if (!text.trim()) return undefined
      return {
        type: 'math',
        raw: src.slice(0, close + 2),
        text,
        displayMode: true,
      } satisfies MathToken
    }
    if (!src.startsWith('$')) return undefined
    const next = src[1] ?? ''
    if (!next || /\s/.test(next) || next === '$') return undefined
    const close = findClosingInline(src, 2)
    if (close === -1) return undefined
    const text = src.slice(1, close)
    if (!text.trim()) return undefined
    return {
      type: 'math',
      raw: src.slice(0, close + 1),
      text,
      displayMode: false,
    } satisfies MathToken
  },
  renderer(token) {
    const math = token as unknown as MathToken
    return renderLatex(math.text, math.displayMode)
  },
}
