import { render, screen, waitFor, cleanup } from '@solidjs/testing-library'
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import HtmlPreviewPage from './HtmlPreviewPage'
import * as api from '../../services/api'

const hoisted = vi.hoisted(() => ({
  params: {} as Record<string, string>,
}))

vi.mock('@solidjs/router', () => ({
  useSearchParams: () => [hoisted.params],
}))
vi.mock('../../services/api', () => ({
  api: vi.fn(),
  readRawFile: vi.fn(),
}))

beforeEach(() => vi.clearAllMocks())
afterEach(() => {
  cleanup()
  hoisted.params = {}
})

describe('HtmlPreviewPage', () => {
  it('renders a tracked HTML file in an opaque-origin sandboxed iframe', async () => {
    hoisted.params = { file: '3' }
    vi.mocked(api.api).mockResolvedValue({
      content: '<!DOCTYPE html><html><body><script>parent.document.body.innerHTML="pwned"</script><p>Report</p></body></html>',
      file_name: 'report.html',
      file_ext: 'html',
      path: 'characters/report.html',
    } as never)

    render(() => <HtmlPreviewPage />)

    await waitFor(() =>
      expect(document.querySelector('.html-preview-frame')).not.toBeNull(),
    )
    const frame = document.querySelector('.html-preview-frame') as HTMLIFrameElement
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts')
    expect(frame.getAttribute('sandbox')).not.toContain('allow-same-origin')
    expect(frame.getAttribute('srcdoc')).toContain('Content-Security-Policy')
    expect(frame.getAttribute('srcdoc')).toContain("default-src 'none'")
    expect(frame.getAttribute('srcdoc')).toContain('<p>Report</p>')
    // The payload lives only inside srcdoc, never in the app document.
    expect(document.querySelector('.html-preview-page script')).toBeNull()
    expect(document.querySelector('.html-preview-page p')?.textContent).not.toBe('pwned')
    expect(screen.getByRole('heading', { name: 'report.html' })).toBeInTheDocument()
    expect(screen.getByText('Back to Files').closest('a')?.getAttribute('href')).toBe(
      '/files?file=3',
    )
  })

  it('loads an untracked HTML file by relative path', async () => {
    hoisted.params = { path: 'characters/raw.htm' }
    vi.mocked(api.readRawFile).mockResolvedValue({
      path: 'characters/raw.htm',
      name: 'raw.htm',
      file_name: 'raw.htm',
      file_ext: 'htm',
      file_size: 12,
      content: '<p>raw report</p>',
    } as never)

    render(() => <HtmlPreviewPage />)

    await waitFor(() =>
      expect(document.querySelector('.html-preview-frame')).not.toBeNull(),
    )
    expect(api.readRawFile).toHaveBeenCalledWith('characters/raw.htm')
    expect(api.api).not.toHaveBeenCalled()
    expect(
      document.querySelector('.html-preview-frame')?.getAttribute('srcdoc'),
    ).toContain('<p>raw report</p>')
    expect(screen.getByText('Back to Files').closest('a')?.getAttribute('href')).toBe(
      '/files?path=characters',
    )
  })

  it('refuses a non-HTML file and shows a clean error state', async () => {
    hoisted.params = { path: 'notes.txt' }
    vi.mocked(api.readRawFile).mockResolvedValue({
      path: 'notes.txt',
      name: 'notes.txt',
      file_name: 'notes.txt',
      file_ext: 'txt',
      file_size: 3,
      content: 'hi',
    } as never)

    render(() => <HtmlPreviewPage />)

    await screen.findByText('Only HTML files can be opened in a browser tab.')
    expect(document.querySelector('.html-preview-frame')).toBeNull()
  })

  it('handles a missing file error', async () => {
    hoisted.params = { path: 'gone.html' }
    vi.mocked(api.readRawFile).mockRejectedValue(new Error('File not found'))

    render(() => <HtmlPreviewPage />)

    await screen.findByText('File not found')
    expect(document.querySelector('.html-preview-frame')).toBeNull()
  })
})
