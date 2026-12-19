import { render, screen, fireEvent } from '@solidjs/testing-library'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { FileViewer } from './FileViewer'
import * as api from '../../services/api'

vi.mock('../../services/api', () => ({
  api: vi.fn(),
  renameFile: vi.fn(),
  saveFileContent: vi.fn(),
  movePath: vi.fn(),
  readRawFile: vi.fn(),
  rawFileDownloadUrl: (path: string, inline = false) =>
    `/files/raw/download?path=${encodeURIComponent(path)}${inline ? '&inline=true' : ''}`,
}))

const content = (over: Record<string, unknown>) => ({
  frame_id: 1,
  frame_name: 'file',
  content: '',
  file_name: 'file',
  file_ext: 'txt',
  file_size: 10,
  ...over,
})

describe('FileViewer', () => {
  beforeEach(() => vi.clearAllMocks())

  it('previews a docx from the server-rendered HTML and prints it', async () => {
    const print = vi.spyOn(window, 'print').mockImplementation(() => {})
    vi.mocked(api.api).mockResolvedValue(
      content({
        content: '<h1>Quarterly report</h1><p>Revenue grew.</p>',
        content_format: 'html',
        file_name: 'report.docx',
        file_ext: 'docx',
      }) as never,
    )
    render(() => <FileViewer fileId="9" />)

    await vi.waitFor(() =>
      expect(document.querySelector('.file-content-docx h1')?.textContent).toBe(
        'Quarterly report',
      ),
    )
    // The print path covers it like any other previewable document.
    fireEvent.click(screen.getByRole('button', { name: 'Print' }))
    expect(print).toHaveBeenCalled()
  })

  it('renders markdown as HTML (not raw text)', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: '# Title\n\nbody', file_name: 'notes.md', file_ext: 'md' }) as never,
    )
    render(() => <FileViewer fileId="1" />)

    await vi.waitFor(() => {
      const heading = document.querySelector('.file-content-markdown h1')
      expect(heading?.textContent).toBe('Title')
    })
    // The raw markdown is not shown as text.
    expect(document.querySelector('.file-content-text')).toBeNull()
  })

  it('renders .html in a sandboxed iframe, not as raw markup', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({
        content: '<!DOCTYPE html><h1>Report</h1>',
        file_name: 'report.html',
        file_ext: 'html',
      }) as never,
    )
    render(() => <FileViewer fileId="3" />)

    await vi.waitFor(() =>
      expect(document.querySelector('.file-content-html')).not.toBeNull(),
    )
    const frame = document.querySelector('.file-content-html') as HTMLIFrameElement
    // Scripts run (interactive reports), but never with the app's origin: that
    // is what keeps the unauthenticated memory API out of reach.
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts')
    expect(frame.getAttribute('sandbox')).not.toContain('allow-same-origin')
    expect(frame.getAttribute('srcdoc')).toContain('Content-Security-Policy')
    // And the source is not also dumped as text.
    expect(document.querySelector('.file-content-text')).toBeNull()
    // It is text, so it stays editable.
    expect(screen.queryByText('Edit')).not.toBeNull()
    // And there is a one-click browser-tab launch that uses the sandboxed route.
    const open = screen.getByText('Open in browser').closest('a')
    expect(open?.getAttribute('href')).toBe('/html-preview?file=3')
    expect(open?.getAttribute('target')).toBe('_blank')
    expect(open?.getAttribute('rel')).toBe('noopener noreferrer')
  })

  it('offers to open a PDF in a new tab instead of "no preview"', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: '%PDF-1.4 binary', file_name: 'report.pdf', file_ext: 'pdf' }) as never,
    )
    render(() => <FileViewer fileId="9" />)

    await screen.findByText('PDF document')
    const link = screen.getByText('Open in new tab').closest('a')
    // Served inline so the browser renders it rather than saving it.
    expect(link?.getAttribute('href')).toBe('/files/9/download?inline=true')
    expect(link?.getAttribute('target')).toBe('_blank')
  })

  it('does not preview a binary document', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'PK binary', file_name: 'report.docx', file_ext: 'docx' }) as never,
    )
    render(() => <FileViewer fileId="1" />)

    await screen.findByText('No preview for this file type')
    expect(document.querySelector('.file-content-text')).toBeNull()
  })

  it('previews a text file as plain text', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'hello world', file_name: 'notes.txt', file_ext: 'txt' }) as never,
    )
    render(() => <FileViewer fileId="1" />)

    await screen.findByText('hello world')
    expect(document.querySelector('.file-content-text')).not.toBeNull()
  })

  it('offers a download link for the selected file', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'hi', file_name: 'notes.txt', file_ext: 'txt' }) as never,
    )
    render(() => <FileViewer fileId="7" />)

    await screen.findByText('Download')
    expect(screen.getByText('Download').closest('a')?.getAttribute('href')).toBe('/files/7/download')
  })

  it('copies the display name to the clipboard', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'hi', file_name: 'notes.txt', file_ext: 'txt' }) as never,
    )
    render(() => <FileViewer fileId="5" />)

    await screen.findByText('notes.txt')
    fireEvent.click(screen.getByText('Copy name'))

    await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith('notes.txt'))
  })

  it('edits a text file in place and saves it', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'old body', file_name: 'notes.txt', file_ext: 'txt' }) as never,
    )
    vi.mocked(api.saveFileContent).mockResolvedValue({ status: 'ok', size: 8 })
    render(() => <FileViewer fileId="5" />)

    await screen.findByText('old body')
    fireEvent.click(screen.getByText('Edit'))

    // The editor is seeded with the current content.
    const textarea = document.querySelector('.file-edit-textarea') as HTMLTextAreaElement
    expect(textarea.value).toBe('old body')
    expect(textarea.getAttribute('spellcheck')).toBe('false')

    fireEvent.input(textarea, { target: { value: 'new body' } })
    fireEvent.click(screen.getByText('Save'))

    await vi.waitFor(() =>
      expect(api.saveFileContent).toHaveBeenCalledWith('5', 'new body')
    )
  })

  it('does not offer to edit a binary document', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'PK binary', file_name: 'report.docx', file_ext: 'docx' }) as never,
    )
    render(() => <FileViewer fileId="1" />)

    await screen.findByText('No preview for this file type')
    expect(screen.queryByText('Edit')).toBeNull()
  })

  it('renames via a modal that edits the base name and keeps the extension', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'hi', file_name: 'notes.txt', file_ext: 'txt' }) as never,
    )
    vi.mocked(api.renameFile).mockResolvedValue({
      status: 'ok',
      path: 'renamed.txt',
      old_path: 'notes.txt',
    })
    render(() => <FileViewer fileId="5" />)

    await screen.findByText('notes.txt')
    fireEvent.click(screen.getByText('Rename'))

    // Seeded with the base name; the extension is shown, not editable.
    const input = document.getElementById('rename-input') as HTMLInputElement
    expect(input.getAttribute('spellcheck')).toBe('false')
    expect(input.value).toBe('notes')
    expect(document.querySelector('.rename-ext')?.textContent).toBe('.txt')

    fireEvent.input(input, { target: { value: 'renamed' } })
    fireEvent.click(screen.getByText('Save'))

    await vi.waitFor(() =>
      expect(api.renameFile).toHaveBeenCalledWith('5', 'renamed.txt')
    )
  })
})

describe('FileViewer print', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    document.documentElement.classList.remove('printing-document')
  })

  it('prints the document and marks the print scope, then clears it', async () => {
    const print = vi.spyOn(window, 'print').mockImplementation(() => {})
    vi.mocked(api.api).mockResolvedValue(
      content({ content: 'hello world', file_name: 'notes.txt', file_ext: 'txt' }) as never,
    )
    render(() => <FileViewer fileId="1" />)

    fireEvent.click(await screen.findByRole('button', { name: 'Print' }))

    expect(print).toHaveBeenCalled()
    expect(document.documentElement.classList.contains('printing-document')).toBe(true)

    window.dispatchEvent(new Event('afterprint'))
    expect(document.documentElement.classList.contains('printing-document')).toBe(false)
  })

  it('hands a PDF to the browser viewer, which owns its print dialog', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    vi.mocked(api.api).mockResolvedValue(
      content({ content: '', file_name: 'report.pdf', file_ext: 'pdf' }) as never,
    )
    render(() => <FileViewer fileId="7" />)

    fireEvent.click(await screen.findByRole('button', { name: 'Print' }))

    expect(open).toHaveBeenCalledWith(
      '/files/7/download?inline=true',
      '_blank',
      'noopener',
    )
  })
})


describe('FileViewer path-aware file browser', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows the relative path while the rename modal edits only the basename', async () => {
    vi.mocked(api.api).mockResolvedValue(
      content({
        content: '# Champion',
        path: 'characters/the_champion.md',
        file_name: 'the_champion.md',
        file_ext: 'md',
      }) as never,
    )
    vi.mocked(api.renameFile).mockResolvedValue({
      status: 'ok',
      path: 'characters/the_hero.md',
      old_path: 'characters/the_champion.md',
    })
    render(() => <FileViewer fileId="5" />)

    await screen.findByText('the_champion.md')
    expect(document.querySelector('.file-path')?.textContent).toBe(
      '/characters/the_champion.md',
    )
    fireEvent.click(screen.getByText('Rename'))
    const input = document.getElementById('rename-input') as HTMLInputElement
    expect(input.value).toBe('the_champion')
    fireEvent.input(input, { target: { value: 'the_hero' } })
    fireEvent.click(screen.getByText('Save'))
    await vi.waitFor(() =>
      expect(api.renameFile).toHaveBeenCalledWith('5', 'the_hero.md'),
    )
  })

  it('opens an untracked file by relative path and renames it with movePath', async () => {
    const raw = {
      path: 'characters/raw.txt', name: 'raw.txt', file_ext: 'txt', file_size: 4,
      content: 'raw!', file_name: 'raw.txt', frame_id: null,
    }
    vi.mocked(api.readRawFile).mockResolvedValue(raw as never)
    vi.mocked(api.movePath).mockResolvedValue({
      status: 'ok', from_path: raw.path, to_path: 'characters/renamed.txt',
      moved_files: 1, moved_frames: 0,
    })
    const onPathChange = vi.fn()
    render(() => <FileViewer filePath={raw.path} onPathChange={onPathChange} />)

    await screen.findByText('raw!')
    expect(document.querySelector('.file-path')?.textContent).toBe('/characters/raw.txt')
    expect(screen.queryByText('Edit')).toBeNull()
    expect(screen.getByText('Download').closest('a')?.getAttribute('href')).toBe(
      '/files/raw/download?path=characters%2Fraw.txt',
    )

    fireEvent.click(screen.getByText('Rename'))
    const input = document.getElementById('rename-input') as HTMLInputElement
    expect(input.value).toBe('raw')
    fireEvent.input(input, { target: { value: 'renamed' } })
    fireEvent.click(screen.getByText('Save'))

    await vi.waitFor(() =>
      expect(api.movePath).toHaveBeenCalledWith(
        'characters/raw.txt',
        'characters/renamed.txt',
      ),
    )
    expect(onPathChange).toHaveBeenCalledWith('characters/renamed.txt')
  })
})


describe('FileViewer HTML browser tab', () => {
  beforeEach(() => vi.clearAllMocks())

  it('opens an untracked HTML file in the sandboxed browser-tab route', async () => {
    vi.mocked(api.readRawFile).mockResolvedValue({
      path: 'characters/report.html', name: 'report.html', file_ext: 'html',
      file_size: 20, content: '<p>hi</p>', file_name: 'report.html', frame_id: null,
    } as never)
    render(() => <FileViewer filePath="characters/report.html" />)

    await screen.findByText('report.html')
    const open = screen.getByText('Open in browser').closest('a')
    expect(open?.getAttribute('href')).toBe(
      '/html-preview?path=characters%2Freport.html',
    )
    expect(open?.getAttribute('target')).toBe('_blank')
  })
})
