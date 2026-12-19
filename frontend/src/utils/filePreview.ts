/**
 * Helpers for opening sandbox files in a browser tab.
 *
 * The page route (`/html-preview`) is deliberately not under `/files/`, which
 * is the backend API prefix (see docs/DEPLOYMENT_MODES.md). The preview tab
 * renders the file in the existing opaque-origin sandboxed iframe — never as a
 * top-level same-origin document.
 */
export function isHtmlFile(
  ext?: string | null,
  name?: string | null,
): boolean {
  const normalized = (ext || '').toLowerCase().replace(/^\./, '')
  if (normalized) return normalized === 'html' || normalized === 'htm'
  const lower = (name || '').toLowerCase()
  return lower.endsWith('.html') || lower.endsWith('.htm')
}

export function htmlPreviewUrl(
  fileId?: string | number | null,
  path?: string | null,
): string {
  const params = new URLSearchParams()
  if (fileId != null && String(fileId) !== '') {
    params.set('file', String(fileId))
  }
  if (path) params.set('path', path)
  const query = params.toString()
  return query ? `/html-preview?${query}` : '/html-preview'
}
