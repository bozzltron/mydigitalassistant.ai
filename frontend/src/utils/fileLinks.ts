import type { FileEntry } from '../types'

/**
 * Turn mentions of **known files** into links to the Files page
 * (`/files?file=<frame_id>`), so a filename the agent names is one click from
 * its contents and editor.
 *
 * Only files that exist are linked — a mention is matched against the loaded
 * file list, never by a filename-shaped pattern — so a name that is not a file
 * ("readme.md" you don't have) stays plain text and there are no dead links.
 */

export interface FileLink {
  id: string
  /** Text the message must contain to link this file. */
  name: string
  /** Sandbox-relative path, when the file list supplies one. */
  path?: string
}

/** Names shorter than this are too generic to linkify ("a.txt", "log"). */
const MIN_NAME_LENGTH = 5

/** Never linkify inside a code block, an existing link, or a grounding tooltip. */
const SKIP_SELECTOR = 'pre, a, .confidence-tooltip, .katex'

/** A filename is a whole token: not glued to a word, dash, or underscore. */
const WORDISH = /[A-Za-z0-9_-]/

const toPosix = (value: string): string =>
  value.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')

const basenameOf = (value: string): string =>
  toPosix(value).split('/').filter(Boolean).pop() || ''

/** A file opens in its own folder when linked by path; root files stay simple. */
function fileLinkHref(link: FileLink): string {
  const name = link.path || link.name
  const folder = name.includes('/') ? name.slice(0, name.lastIndexOf('/')) : ''
  if (!folder) return `/files?file=${link.id}`
  return `/files?path=${encodeURIComponent(folder)}&file=${encodeURIComponent(link.id)}`
}

/**
 * Build the link set from the file list.
 *
 * Nested files are matched by their relative path so duplicate basenames in two
 * folders never alias. A bare basename is added only when a single file owns it;
 * an ambiguous bare mention stays plain text rather than linking the wrong file.
 */
export function fileLinksFrom(files: FileEntry[]): FileLink[] {
  const seenEntries = new Set<string>()
  const candidates = files
    .map((file) => {
      const rawPath = (file.path || '').trim()
      const rawName = (file.file_name || file.name || '').trim()
      const explicitPath = toPosix(rawPath)
      const path = explicitPath || toPosix(rawName)
      const base = basenameOf(rawName) || basenameOf(path)
      return { id: file.id, path, explicitPath, base }
    })
    .filter((entry) => {
      if (entry.base.length < MIN_NAME_LENGTH) return false
      // One entry per physical file, even if the list repeats it with a case
      // variant of the same name.
      const identity = (entry.explicitPath || entry.base).toLowerCase()
      if (seenEntries.has(identity)) return false
      seenEntries.add(identity)
      return true
    })

  const baseCounts = new Map<string, number>()
  for (const entry of candidates) {
    const key = entry.base.toLowerCase()
    baseCounts.set(key, (baseCounts.get(key) || 0) + 1)
  }

  const seen = new Set<string>()
  const out: FileLink[] = []
  const add = (link: FileLink) => {
    const key = link.name.toLowerCase()
    if (seen.has(key)) return
    seen.add(key)
    out.push(link)
  }

  for (const entry of candidates) {
    const nested =
      entry.explicitPath.length > 0 &&
      entry.explicitPath.toLowerCase() !== entry.base.toLowerCase()
    if (nested) {
      add({ id: entry.id, name: entry.path, path: entry.path })
    }
    if (baseCounts.get(entry.base.toLowerCase()) === 1) {
      add(
        entry.explicitPath
          ? { id: entry.id, name: entry.base, path: entry.path }
          : { id: entry.id, name: entry.base },
      )
    }
  }
  return out
}

/**
 * Wrap mentions of known files in already-sanitized `html` with an anchor to the
 * Files page. Returns the input unchanged when there is nothing to link (or
 * outside a DOM).
 */
export function linkifyFileMentions(html: string, links: FileLink[]): string {
  if (!html || links.length === 0 || typeof document === 'undefined') return html
  // Longest name first, so a shorter name cannot pre-empt a longer overlapping
  // one (the same ordering rule the grounding annotator uses).
  const usable = links
    .filter((link) => link.name.length >= MIN_NAME_LENGTH)
    .sort((a, b) => b.name.length - a.name.length)
  if (usable.length === 0) return html

  const root = document.createElement('div')
  root.innerHTML = html
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  const textNodes: Text[] = []
  while (walker.nextNode()) {
    const node = walker.currentNode as Text
    if (node.parentElement?.closest(SKIP_SELECTOR)) continue
    textNodes.push(node)
  }
  for (const node of textNodes) linkifyNode(node, usable)
  return root.innerHTML
}

/** True when the match at [index, index+length) is a whole token. */
function isBounded(text: string, index: number, length: number): boolean {
  const before = index > 0 ? (text[index - 1] ?? '') : ''
  const after = index + length < text.length ? (text[index + length] ?? '') : ''
  return !WORDISH.test(before) && !WORDISH.test(after)
}

/** Split one text node around every known-filename mention it contains. */
function linkifyNode(node: Text, links: FileLink[]): void {
  let current: Text | null = node
  while (current) {
    const text: string = current.nodeValue ?? ''
    const lower = text.toLowerCase()
    let best: { index: number; length: number; link: FileLink } | null = null
    for (const link of links) {
      const needle = link.name.toLowerCase()
      let from = 0
      for (;;) {
        const index = lower.indexOf(needle, from)
        if (index === -1) break
        if (isBounded(text, index, link.name.length)) {
          if (
            !best ||
            index < best.index ||
            (index === best.index && link.name.length > best.length)
          ) {
            best = { index, length: link.name.length, link }
          }
          break
        }
        from = index + 1
      }
    }
    if (!best) break

    const before: string = text.slice(0, best.index)
    const matched: string = text.slice(best.index, best.index + best.length)
    const after: string = text.slice(best.index + best.length)
    const parent = current.parentNode
    if (!parent) break

    const anchor = document.createElement('a')
    anchor.className = 'file-mention'
    anchor.setAttribute('href', fileLinkHref(best.link))
    anchor.setAttribute(
      'title',
      `Open /${best.link.path || best.link.name} in Files`,
    )
    anchor.textContent = matched

    if (before) parent.insertBefore(document.createTextNode(before), current)
    parent.insertBefore(anchor, current)
    const afterNode: Text | null = after ? document.createTextNode(after) : null
    if (afterNode) parent.insertBefore(afterNode, current)
    parent.removeChild(current)
    current = afterNode
  }
}
