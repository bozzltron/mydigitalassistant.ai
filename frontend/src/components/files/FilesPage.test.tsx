import { render, screen, cleanup, fireEvent, waitFor } from '@solidjs/testing-library'
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import FilesPage from './FilesPage'
import * as api from '../../services/api'

// Deep links: `/files?file=<frame_id>`, `/files?path=<folder>` and
// `/files?file_path=<relative path>`.

const hoisted = vi.hoisted(() => ({
  params: {} as Record<string, string>,
  setParams: vi.fn(),
}))

vi.mock('@solidjs/router', () => ({
  useSearchParams: () => [hoisted.params, hoisted.setParams],
}))
vi.mock('../../services/api', () => ({
  createFolder: vi.fn(),
  indexFiles: vi.fn(),
  getSettings: vi.fn().mockResolvedValue({ maps_enabled: false }),
}))
vi.mock('./FileGrid', () => ({
  FileGrid: (props: {
    path?: string
    selectedFileId?: string | null
    selectedFilePath?: string | null
    onNavigate?: (path: string) => void
    onFileSelect?: (file: Record<string, unknown>) => void
  }) => (
    <div class="grid">
      grid:{props.path || '/'}:{props.selectedFileId ?? props.selectedFilePath ?? 'none'}
      <button onClick={() => props.onNavigate?.('characters/villains')}>nav-sub</button>
      <button
        onClick={() =>
          props.onFileSelect?.({
            name: 'hero.md',
            path: 'characters/hero.md',
            frame_id: 5,
            file_name: 'hero.md',
          })
        }
      >
        pick-file
      </button>
    </div>
  ),
}))
vi.mock('./UploadZone', () => ({
  UploadZone: (props: { path?: string }) => <div class="upload">upload:{props.path || '/'}</div>,
}))
vi.mock('./FileViewer', () => ({
  FileViewer: (props: {
    fileId?: string | null
    filePath?: string | null
    onPathChange?: (path: string) => void
  }) => (
    <div class="viewer">
      viewer:{props.fileId ?? 'none'}:{props.filePath ?? 'none'}
      <button onClick={() => props.onPathChange?.('characters/renamed.md')}>rename-path</button>
    </div>
  ),
}))

beforeEach(() => {
  hoisted.setParams.mockImplementation((next: Record<string, string | undefined>) => {
    hoisted.params = Object.fromEntries(
      Object.entries(next).filter(([, value]) => value != null) as [string, string][],
    )
  })
})

afterEach(() => {
  cleanup()
  hoisted.params = {}
  hoisted.setParams.mockReset()
  vi.clearAllMocks()
})

describe('FilesPage', () => {
  it('opens the file named by the ?file= deep link, and marks it in the list', () => {
    hoisted.params = { file: '7' }
    render(() => <FilesPage />)
    expect(screen.getByText('viewer:7:none')).toBeInTheDocument()
    expect(screen.getByText('grid:/:7')).toBeInTheDocument()
  })

  it('selects no file when there is no deep link', () => {
    render(() => <FilesPage />)
    expect(screen.getByText('viewer:none:none')).toBeInTheDocument()
    expect(screen.getByText('grid:/:none')).toBeInTheDocument()
  })

  it('renders the current folder, breadcrumb, upload target and deep-linked file', () => {
    hoisted.params = { path: 'characters/villains', file_path: 'characters/villains/x.txt' }
    render(() => <FilesPage />)

    expect(screen.getByText('upload:characters/villains')).toBeInTheDocument()
    expect(screen.getByText('grid:characters/villains:characters/villains/x.txt')).toBeInTheDocument()
    expect(screen.getByText('viewer:none:characters/villains/x.txt')).toBeInTheDocument()

    const breadcrumb = screen.getByRole('navigation', { name: 'Breadcrumb' })
    expect(breadcrumb.textContent).toContain('Files')
    expect(breadcrumb.textContent).toContain('characters')
    expect(breadcrumb.textContent).toContain('villains')
    // Clicking a crumb navigates to that prefix.
    fireEvent.click(screen.getByRole('button', { name: 'characters' }))
    expect(hoisted.setParams).toHaveBeenCalledWith(
      { path: 'characters', file: undefined, file_path: undefined },
      { replace: true },
    )
  })

  it('navigates to a folder chosen in the grid and keeps the path in the URL', () => {
    render(() => <FilesPage />)
    fireEvent.click(screen.getByText('nav-sub'))
    expect(hoisted.setParams).toHaveBeenCalledWith(
      { path: 'characters/villains', file: undefined, file_path: undefined },
      { replace: true },
    )
  })

  it('selects a file from the grid and puts its id and path in the URL', () => {
    render(() => <FilesPage />)
    fireEvent.click(screen.getByText('pick-file'))
    expect(screen.getByText('viewer:5:none')).toBeInTheDocument()
    expect(hoisted.setParams).toHaveBeenCalledWith(
      { file: '5', file_path: 'characters/hero.md' },
      { replace: true },
    )
  })

  it('updates the selected path and URL when the viewer renames a file', () => {
    hoisted.params = { file_path: 'characters/hero.md' }
    render(() => <FilesPage />)
    fireEvent.click(screen.getByText('rename-path'))
    expect(screen.getByText('viewer:none:characters/renamed.md')).toBeInTheDocument()
    expect(hoisted.setParams).toHaveBeenCalledWith(
      { file_path: 'characters/renamed.md' },
      { replace: true },
    )
  })

  it('creates a folder in the current directory from the New folder modal', async () => {
    vi.mocked(api.createFolder).mockResolvedValue({ status: 'ok', path: 'characters/new' })
    hoisted.params = { path: 'characters' }
    render(() => <FilesPage />)

    fireEvent.click(screen.getByRole('button', { name: 'New folder' }))
    const input = document.getElementById('new-folder-input') as HTMLInputElement
    expect(input.getAttribute('spellcheck')).toBe('false')
    fireEvent.input(input, { target: { value: 'new' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))

    await waitFor(() =>
      expect(api.createFolder).toHaveBeenCalledWith('characters/new'),
    )
    await waitFor(() => expect(document.getElementById('new-folder-input')).toBeNull())
  })

  it('refuses a folder name containing a slash before calling the API', async () => {
    render(() => <FilesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'New folder' }))
    const input = document.getElementById('new-folder-input') as HTMLInputElement
    fireEvent.input(input, { target: { value: 'a/b' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))
    await waitFor(() => expect(api.createFolder).not.toHaveBeenCalled())
  })

  it('runs a bounded index pass from the Index now button and reports counts', async () => {
    vi.mocked(api.indexFiles).mockResolvedValue({
      status: 'ok',
      files_seen: 2,
      indexed: ['characters/raw.txt'],
      indexed_count: 1,
      skipped: [{ path: 'blob.mp4', reason: 'binary' }],
      skipped_count: 1,
      stale: [{ path: 'gone.md', frame_id: 9 }],
      stale_count: 1,
      unchanged_count: 0,
      budget_exhausted: true,
      cursor: 'characters/raw.txt',
    })
    render(() => <FilesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Index now' }))

    await waitFor(() => expect(api.indexFiles).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByText(/Indexed 1 file/)).toBeInTheDocument())
    expect(screen.getByText(/1 skipped; 1 stale; more remain/)).toBeInTheDocument()
  })

  it('offers the page menu, so every page is reachable from here', () => {
    render(() => <FilesPage />)
    expect(screen.getByRole('button', { name: /pages/i })).toBeInTheDocument()
  })
})
