import { fireEvent, render, screen, waitFor } from '@solidjs/testing-library'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import LoginPage from './LoginPage'
import { login, recover } from '../../state/auth'

vi.mock('../../state/auth', () => ({
  login: vi.fn(),
  recover: vi.fn(),
}))

describe('LoginPage', () => {
  beforeEach(() => vi.clearAllMocks())

  it('signs in with the name, password and remember choice', async () => {
    vi.mocked(login).mockResolvedValue({ ok: true })
    render(() => <LoginPage />)

    expect(screen.getByLabelText('Name').getAttribute('spellcheck')).toBe('false')
    fireEvent.input(screen.getByLabelText('Name'), { target: { value: 'michael' } })
    fireEvent.input(screen.getByLabelText('Password'), {
      target: { value: 'secret' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))

    await waitFor(() =>
      expect(login).toHaveBeenCalledWith('michael', 'secret', true)
    )
  })

  it('shows the server error and does not pretend to sign in', async () => {
    vi.mocked(login).mockResolvedValue({ ok: false, error: 'Wrong name or password.' })
    render(() => <LoginPage />)

    fireEvent.input(screen.getByLabelText('Name'), { target: { value: 'michael' } })
    fireEvent.input(screen.getByLabelText('Password'), {
      target: { value: 'wrong' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Wrong name or password.')
  })

  it('resets with a recovery key from the same page', async () => {
    vi.mocked(recover).mockResolvedValue({ ok: true })
    render(() => <LoginPage />)

    fireEvent.click(
      screen.getByRole('button', { name: /use the recovery key/i })
    )
    fireEvent.input(screen.getByLabelText('Name'), { target: { value: 'michael' } })
    expect(screen.getByLabelText('Recovery key').getAttribute('spellcheck')).toBe('false')
    fireEvent.input(screen.getByLabelText('Recovery key'), {
      target: { value: 'abc123' },
    })
    fireEvent.input(screen.getByLabelText('New password'), {
      target: { value: 'new-secret' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Reset password' }))

    await waitFor(() =>
      expect(recover).toHaveBeenCalledWith('michael', 'abc123', 'new-secret')
    )
    // Back on the sign-in form, with the reset acknowledged.
    expect(await screen.findByText(/password reset/i)).toBeTruthy()
  })
})
