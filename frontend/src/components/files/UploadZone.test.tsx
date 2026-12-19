import { render, screen, fireEvent, waitFor, cleanup } from '@solidjs/testing-library'
import { describe, it, expect, vi, afterEach } from 'vitest'
import { UploadZone } from './UploadZone'
import * as api from '../../services/api'

vi.mock('../../services/api', () => ({
  postFileUpload: vi.fn(),
}))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('UploadZone', () => {
  it('states the destination folder and sends it with the upload', async () => {
    vi.mocked(api.postFileUpload).mockResolvedValue({ status: 'ok' } as never)
    const { container } = render(() => <UploadZone path="characters" />)

    expect(screen.getByText('Uploads go to /characters')).toBeInTheDocument()
    const input = container.querySelector('input[type="file"]') as HTMLInputElement
    const file = new File(['# Hero'], 'hero.md', { type: 'text/markdown' })
    fireEvent.change(input, { target: { files: [file] } })

    await waitFor(() => expect(api.postFileUpload).toHaveBeenCalledWith(file, 'characters'))
  })

  it('uploads to the root when no folder is passed', async () => {
    vi.mocked(api.postFileUpload).mockResolvedValue({ status: 'ok' } as never)
    const { container } = render(() => <UploadZone />)
    expect(screen.getByText('Uploads go to the files root')).toBeInTheDocument()
    const input = container.querySelector('input[type="file"]') as HTMLInputElement
    const file = new File(['hi'], 'plain.txt', { type: 'text/plain' })
    fireEvent.change(input, { target: { files: [file] } })
    await waitFor(() => expect(api.postFileUpload).toHaveBeenCalledWith(file, ''))
  })
})
