import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import {
  ACCEPT_ATTR,
  ALL_UPLOAD_EXTS,
  IMAGE_UPLOAD_EXTS,
  SUPPORTED_UPLOAD_EXTS,
  isImageUploadExt,
  isSupportedUploadExt,
} from './uploadFormats'

// Vitest runs with the frontend directory as cwd, so the repo root is one level
// up. Reading the backend source directly is what makes this a real contract
// test rather than two copies of a list that drift together.
const repoFile = (rel: string) => resolve(process.cwd(), rel)

/**
 * The formats the backend accepts, read from its source rather than restated
 * here.
 *
 * This is the guard for the bug it fixes: `UploadZone` offered the full set
 * while `InputBar` offered six, so the attach button silently refused PDFs and
 * Office documents the assistant supports. A second hardcoded copy in this test
 * would drift the same way, so the backend file is parsed directly — if either
 * side changes without the other, this fails.
 */
function backendExts(name: string): string[] {
  const source = readFileSync(
    repoFile('../assistant/backend/pipeline/files.py'),
    'utf8',
  )
  const block = source.match(
    new RegExp(`${name}\\s*=\\s*frozenset\\(\\s*\\{([^}]*)\\}`),
  )
  if (!block) {
    throw new Error(`could not find ${name} in the backend source`)
  }
  return [...block[1].matchAll(/"([a-z0-9]+)"/g)].map((m) => m[1]).sort()
}

describe('upload formats mirror the backend', () => {
  it('offers exactly the extensions the backend accepts', () => {
    const docs = backendExts('SUPPORTED_UPLOAD_EXTS')
    const images = backendExts('IMAGE_UPLOAD_EXTS')
    expect([...SUPPORTED_UPLOAD_EXTS].sort()).toEqual(docs)
    expect([...IMAGE_UPLOAD_EXTS].sort()).toEqual(images)
    expect([...ALL_UPLOAD_EXTS].sort()).toEqual([...docs, ...images].sort())
  })

  it('builds the accept attribute from the same list', () => {
    expect(ACCEPT_ATTR).toBe(ALL_UPLOAD_EXTS.map((e) => `.${e}`).join(','))
  })

  it('includes the formats the assistant supports', () => {
    // The specific regression: these were in UploadZone's accept but not
    // InputBar's, so attaching them from chat did nothing. The set is now the
    // agreed 13; see assistant/experiments/file_write_parity/.
    for (const ext of ['txt', 'md', 'html', 'csv', 'json', 'ics', 'pdf', 'docx', 'odt', 'xlsx', 'xls', 'ods', 'pptx', 'odp']) {
      expect(isSupportedUploadExt(ext)).toBe(true)
    }
  })

  it('does not advertise formats dropped from upload', () => {
    // rtf/eml/tsv/xml are no longer accepted for new uploads (they remain
    // readable for files already on disk, but must not be offered here).
    for (const ext of ['rtf', 'eml', 'tsv', 'xml']) {
      expect(isSupportedUploadExt(ext)).toBe(false)
    }
  })

  it('does not advertise the legacy binaries the backend rejects', () => {
    // .doc/.ppt have no offline reader; the backend asks the user to re-save.
    // Offering them in accept would accept a file that then fails.
    expect(isSupportedUploadExt('doc')).toBe(false)
    expect(isSupportedUploadExt('ppt')).toBe(false)
  })

  it('is case-insensitive', () => {
    expect(isSupportedUploadExt('PDF')).toBe(true)
    expect(isSupportedUploadExt('DocX')).toBe(true)
    expect(isSupportedUploadExt('PNG')).toBe(true)
  })

  it('accepts local images for vision but not as text/document uploads', () => {
    for (const ext of ['png', 'jpg', 'jpeg', 'webp']) {
      expect(isSupportedUploadExt(ext)).toBe(true)
      expect(isImageUploadExt(ext)).toBe(true)
    }
    expect(isImageUploadExt('pdf')).toBe(false)
    expect(isImageUploadExt('txt')).toBe(false)
  })
})

describe('no component hardcodes its own accept list', () => {
  it('InputBar and UploadZone both derive it', () => {
    const files = [
      'src/components/chat/InputBar.tsx',
      'src/components/files/UploadZone.tsx',
    ]
    for (const rel of files) {
      const source = readFileSync(repoFile(rel), 'utf8')
      expect(source).toContain('ACCEPT_ATTR')
      // A literal `.pdf,.docx,...` string would be a second source of truth.
      expect(source).not.toMatch(/accept="\.\w+,/)
    }
  })
})
