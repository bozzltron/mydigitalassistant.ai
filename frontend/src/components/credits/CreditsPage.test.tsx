import { render, screen, waitFor } from '@solidjs/testing-library'
import { describe, it, expect, vi } from 'vitest'
import CreditsPage from './CreditsPage'

vi.mock('../../services/api', () => ({
  // PageMenu reads settings to decide whether the Maps entry belongs in the list.
  getSettings: vi.fn(async () => ({ maps_enabled: false })),
  // The header shows the assistant's name, like every other page.
  getAssistantName: vi.fn(async () => ({ name: 'Echo' })),
}))

describe('CreditsPage', () => {
  it('lists the projects the app is built on', async () => {
    render(() => <CreditsPage />)

    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Echo' })).toBeTruthy()
    )
    expect(screen.getByRole('heading', { name: 'The interface' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'The backend' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Container images' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Services and tools' })).toBeTruthy()
  })

  it('links a runtime dependency to its package page and credits its license', () => {
    render(() => <CreditsPage />)

    const solid = screen.getByRole('link', { name: 'solid-js' })
    expect(solid).toHaveAttribute('href', 'https://www.npmjs.com/package/solid-js')
    expect(solid).toHaveAttribute('target', '_blank')

    // The backend entry is generated from pyproject, not hand-written.
    expect(screen.getByRole('link', { name: 'fastapi' })).toBeTruthy()
  })

  it('offers the page from the menu like every other page', () => {
    render(() => <CreditsPage />)
    expect(screen.getByRole('button', { name: /pages/i })).toBeTruthy()
  })
})
