import { render, screen, fireEvent } from '@solidjs/testing-library'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { FileGrid } from './FileGrid'
import * as api from '../../services/api'
import type { BrowseResult } from '../../types'

vi.mock('../../services/api', () => ({
  browseFiles: vi.fn(),
  deleteFile: vi.fn(),
  deletePath: vi.fn(),
  rawFileDownloadUrl: (path: string, inline = false) =>
    `/files/raw/download?path=${encodeURIComponent(path)}${inline ? '&inline=true' : ''}`,
}))

const browse: BrowseResult = {
  path: '',
  parent: null,
  folders: [
    { name: 'characters', path: 'characters', modified: 1700000000 },
  ],
  files: [
    {
      name: 'notes.md', path: 'notes.md', file_name: 'notes.md', file_ext: 'md',
      file_size: 2048, modified: 1700000100, frame_id: 1,
    },
    {
      name: 'report.pdf', path: 'report.pdf', file_name: 'report.pdf', file_ext: 'pdf',
      file_size: 1048576, modified: 1700000200, frame_id: 2,
    },
    {
      name: 'raw.txt', path: 'raw.txt', file_name: 'raw.txt', file_ext: 'txt',
      file_size: 3, modified: null, frame_id: null,
    },
  ],
}

describe('FileGrid', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.browseFiles).mockResolvedValue(browse)
  })

  it('renders folders first and file sizes from the disk listing', async () => {
    render(() => <FileGrid />)
    await screen.findByText('notes.md')
    expect(screen.getByText('characters')).toBeInTheDocument()
    expect(screen.getByText('2.0 KB')).toBeInTheDocument()
    expect(screen.getByText('1.0 MB')).toBeInTheDocument()
    expect(screen.queryByText(/NaN/)).not.toBeInTheDocument()

    const names = Array.from(document.querySelectorAll('.file-name')).map(
      (el) => el.textContent,
    )
    expect(names).toEqual(['characters', 'notes.md', 'report.pdf', 'raw.txt'])
  })

  it('navigates into a folder from its row', async () => {
    const onNavigate = vi.fn()
    render(() => <FileGrid onNavigate={onNavigate} />)
    await screen.findByText('characters')

    fireEvent.click(screen.getByText('characters'))

    expect(onNavigate).toHaveBeenCalledWith('characters')
  })

  it('links tracked files by frame id and untracked files by relative path', async () => {
    render(() => <FileGrid />)
    await screen.findByText('notes.md')

    const links = screen.getAllByText('Download').map((el) => el.closest('a'))
    expect(links[0]?.getAttribute('href')).toBe('/files/1/download')
    expect(links[1]?.getAttribute('href')).toBe('/files/2/download')
    expect(links[2]?.getAttribute('href')).toBe(
      '/files/raw/download?path=raw.txt',
    )
  })

  it('opens tracked and untracked PDFs in a new tab', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    vi.mocked(api.browseFiles).mockResolvedValue({
      ...browse,
      files: [
        browse.files[1],
        { ...browse.files[1], name: 'raw.pdf', path: 'raw.pdf', file_name: 'raw.pdf', frame_id: null },
      ],
    })
    const onFileSelect = vi.fn()
    render(() => <FileGrid onFileSelect={onFileSelect} />)
    await screen.findByText('report.pdf')

    fireEvent.click(screen.getByText('report.pdf'))
    fireEvent.click(screen.getByText('raw.pdf'))

    expect(open).toHaveBeenCalledWith('/files/2/download?inline=true', '_blank', 'noopener')
    expect(open).toHaveBeenCalledWith(
      '/files/raw/download?path=raw.pdf&inline=true',
      '_blank',
      'noopener',
    )
    expect(onFileSelect).not.toHaveBeenCalled()
    open.mockRestore()
  })

  it('offers Open tab for tracked and untracked HTML files only', async () => {
    vi.mocked(api.browseFiles).mockResolvedValue({
      ...browse,
      files: [
        {
          ...browse.files[0], name: 'report.html', path: 'characters/report.html',
          file_name: 'report.html', file_ext: 'html', frame_id: 5,
        },
        {
          ...browse.files[0], name: 'raw.htm', path: 'raw.htm',
          file_name: 'raw.htm', file_ext: 'htm', frame_id: null,
        },
        browse.files[0],
      ],
    })
    render(() => <FileGrid />)
    await screen.findByText('report.html')

    const links = screen.getAllByText('Open tab').map((el) => el.closest('a'))
    expect(links).toHaveLength(2)
    expect(links[0]?.getAttribute('href')).toBe(
      '/html-preview?file=5&path=characters%2Freport.html',
    )
    expect(links[0]?.getAttribute('target')).toBe('_blank')
    expect(links[0]?.getAttribute('rel')).toBe('noopener noreferrer')
    expect(links[1]?.getAttribute('href')).toBe('/html-preview?path=raw.htm')
  })

  it('selects a tracked file for the viewer and highlights it', async () => {
    const onFileSelect = vi.fn()
    render(() => <FileGrid onFileSelect={onFileSelect} selectedFileId="2" />)
    await screen.findByText('report.pdf')

    const selected = document.querySelectorAll('.file-item.is-selected')
    expect(selected).toHaveLength(1)
    expect(selected[0]?.getAttribute('data-file-id')).toBe('2')

    fireEvent.click(screen.getByText('notes.md'))
    expect(onFileSelect).toHaveBeenCalledWith(expect.objectContaining({ path: 'notes.md' }))
  })

  it('highlights an untracked file by its path', async () => {
    render(() => <FileGrid selectedFilePath="raw.txt" />)
    await screen.findByText('raw.txt')
    const raw = document.querySelector('.file-item.is-selected')
    expect(raw?.getAttribute('data-file-path')).toBe('raw.txt')
  })

  it('asks for confirmation before deleting a file and does nothing on cancel', async () => {
    render(() => <FileGrid />)
    await screen.findByText('notes.md')

    fireEvent.click(screen.getAllByText('Delete')[1])
    expect(document.querySelector('.modal')).not.toBeNull()

    fireEvent.click(screen.getByText('Cancel'))
    expect(api.deleteFile).not.toHaveBeenCalled()
  })

  it('deletes a tracked file by frame id only after confirmation', async () => {
    vi.mocked(api.deleteFile).mockResolvedValue({ success: true })
    render(() => <FileGrid />)
    await screen.findByText('notes.md')

    fireEvent.click(screen.getAllByText('Delete')[1])
    const modal = document.querySelector('.modal')!
    fireEvent.click(modal.querySelector('.btn-primary.danger')!)

    await vi.waitFor(() => expect(api.deleteFile).toHaveBeenCalledWith('1'))
    expect(api.deletePath).not.toHaveBeenCalled()
  })

  it('deletes an untracked file by path', async () => {
    vi.mocked(api.deletePath).mockResolvedValue({
      status: 'ok', path: 'raw.txt', files_removed: 1, dirs_removed: 0, pruned_frames: 0,
    })
    render(() => <FileGrid />)
    await screen.findByText('raw.txt')

    fireEvent.click(screen.getAllByText('Delete')[3])
    const modal = document.querySelector('.modal')!
    fireEvent.click(modal.querySelector('.btn-primary.danger')!)

    await vi.waitFor(() =>
      expect(api.deletePath).toHaveBeenCalledWith('raw.txt'),
    )
  })

  it('confirms folder deletion with its file count and deletes recursively', async () => {
    vi.mocked(api.deletePath).mockResolvedValue({
      status: 'ok', path: 'characters', files_removed: 3, dirs_removed: 2, pruned_frames: 2,
    })
    vi.mocked(api.browseFiles)
      .mockResolvedValueOnce(browse)
      .mockResolvedValueOnce({
        ...browse,
        folders: [{ ...browse.folders[0], file_count: 3 }],
      })
    render(() => <FileGrid />)
    await screen.findByText('characters')

    fireEvent.click(screen.getAllByText('Delete')[0])
    await vi.waitFor(() =>
      expect(screen.getByText(/It contains 3 files/)).toBeInTheDocument(),
    )
    expect(api.deletePath).not.toHaveBeenCalled()
    vi.mocked(api.browseFiles).mockResolvedValue(browse)
    fireEvent.click(document.querySelector('.modal .btn-primary.danger')!)

    await vi.waitFor(() =>
      expect(api.deletePath).toHaveBeenCalledWith('characters', true),
    )
  })

  it('browses the folder given by path', async () => {
    render(() => <FileGrid path="characters" />)
    await screen.findByText('notes.md')
    expect(api.browseFiles).toHaveBeenCalledWith('characters')
    expect(screen.getByRole('heading', { name: '/characters' })).toBeInTheDocument()
  })
})
