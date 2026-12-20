import { describe, it, expect } from 'vitest'
import { fileLinksFrom, linkifyFileMentions } from './fileLinks'
import type { FileEntry } from '../types'

// A filename the agent mentions should be one click from its contents — but only
// when it names a file that exists. A mention is matched against the loaded file
// list, never a filename-shaped pattern, so there are no dead links.

const entry = (id: string, name: string, path?: string): FileEntry => ({
  id,
  name,
  ...(path ? { path } : {}),
  file_name: name,
  file_ext: name.split('.').pop(),
  file_size: 10,
  type: 'file',
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
})

const links = fileLinksFrom([
  entry('7', 'report.md'),
  entry('9', 'subscribers_active.csv'),
])

describe('fileLinksFrom', () => {
  it('ignores names too short to link safely', () => {
    expect(fileLinksFrom([entry('1', 'a.md')])).toEqual([])
  })

  it('uses the display name and dedupes', () => {
    const l = fileLinksFrom([entry('7', 'report.md'), entry('8', 'Report.md')])
    expect(l).toEqual([{ id: '7', name: 'report.md' }])
  })

  it('keeps duplicate basenames in different folders distinct by relative path', () => {
    const l = fileLinksFrom([
      entry('1', 'hero.md', 'characters/hero.md'),
      entry('2', 'hero.md', 'research/hero.md'),
    ])
    expect(l).toEqual([
      { id: '1', name: 'characters/hero.md', path: 'characters/hero.md' },
      { id: '2', name: 'research/hero.md', path: 'research/hero.md' },
    ])
  })

  it('adds a bare basename only when the name is unambiguous', () => {
    const l = fileLinksFrom([entry('1', 'hero.md', 'characters/hero.md')])
    expect(l).toEqual([
      { id: '1', name: 'characters/hero.md', path: 'characters/hero.md' },
      { id: '1', name: 'hero.md', path: 'characters/hero.md' },
    ])
  })
})

describe('linkifyFileMentions', () => {
  it('links a mention of a known file to its Files-page deep link', () => {
    const html = linkifyFileMentions('<p>I updated report.md for you.</p>', links)
    expect(html).toContain('href="/files?file=7"')
    expect(html).toContain('>report.md</a>')
  })

  it('leaves a filename that is not a known file as plain text', () => {
    const html = linkifyFileMentions('<p>see notes.md</p>', links)
    expect(html).not.toContain('<a')
    expect(html).toContain('notes.md')
  })

  it('does not linkify a name glued to a larger word', () => {
    const html = linkifyFileMentions('<p>myreport.md then report.md</p>', links)
    expect(html.match(/<a /g)?.length).toBe(1)
  })

  it('linkifies inside inline code, but not a code block or an existing link', () => {
    expect(linkifyFileMentions('<p><code>report.md</code></p>', links)).toContain(
      'href="/files?file=7"'
    )
    expect(linkifyFileMentions('<pre>report.md</pre>', links)).not.toContain('<a')
    const existing = linkifyFileMentions(
      '<a href="https://x">report.md</a>',
      links
    )
    expect(existing.match(/<a /g)?.length).toBe(1)
  })

  it('returns the html unchanged when there are no files', () => {
    const html = '<p>report.md</p>'
    expect(linkifyFileMentions(html, [])).toBe(html)
  })

  it('does not linkify inside rendered math', () => {
    const html = linkifyFileMentions(
      '<p><span class="katex"><span class="katex-mathml"><math><annotation>report.md</annotation></math></span></span></p>',
      links,
    )
    expect(html).not.toContain('<a href')
  })
})

describe('path-aware file mentions', () => {
  it('links full relative paths to the right folder and rejects ambiguous bare names', () => {
    const mentionLinks = fileLinksFrom([
      entry('1', 'hero.md', 'characters/hero.md'),
      entry('2', 'hero.md', 'research/hero.md'),
    ])
    const html = linkifyFileMentions(
      '<p>Updated characters/hero.md and research/hero.md; not hero.md.</p>',
      mentionLinks,
    )
    const anchors = Array.from(html.matchAll(/<a [^>]*>([^<]*)<\/a>/g))
    expect(anchors).toHaveLength(2)
    expect(anchors[0][0]).toContain('href="/files?path=characters&amp;file=1"')
    expect(anchors[0][1]).toBe('characters/hero.md')
    expect(anchors[1][0]).toContain('href="/files?path=research&amp;file=2"')
    expect(anchors[1][1]).toBe('research/hero.md')
  })

  it('links a unique nested basename with a path-aware title and URL', () => {
    const mentionLinks = fileLinksFrom([entry('1', 'hero.md', 'characters/hero.md')])
    const full = linkifyFileMentions('<p>See characters/hero.md.</p>', mentionLinks)
    expect(full).toContain('href="/files?path=characters&amp;file=1"')
    expect(full).toContain('title="Open /characters/hero.md in Files"')
    expect(full).toContain('>characters/hero.md</a>')

    const bare = linkifyFileMentions('<p>See hero.md.</p>', mentionLinks)
    expect(bare).toContain('href="/files?path=characters&amp;file=1"')
    expect(bare).toContain('>hero.md</a>')
  })
})
