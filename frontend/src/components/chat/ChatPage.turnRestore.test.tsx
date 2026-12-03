import { render, screen, waitFor } from '@solidjs/testing-library'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import * as api from '../../services/api'
import { setSessionId } from '../../state/chat'
import { setUser } from '../../state/user'

vi.mock('../../services/api', () => ({
  postChat: vi.fn(),
  postChatStream: vi.fn(),
  createTurnId: vi.fn(() => 'test-turn-id-restore'),
  getSessionMessages: vi.fn(async () => []),
  getUsers: vi.fn(async () => []),
  postFileUpload: vi.fn(),
  listFiles: vi.fn(async () => []),
  getChatStatus: vi.fn(),
}))

vi.mock('../../services/status', () => ({
  useTurnStatus: () => ({ turnStatus: () => null, isPolling: () => false }),
  beginTurnStatus: vi.fn(),
  endTurnStatus: vi.fn(),
  setStreamStage: vi.fn(),
  getStageLabel: (stage: string, detail?: string) => detail || stage,
  applyRestoredStatus: vi.fn(),
  clearTurnStatus: vi.fn(),
}))

vi.mock('../../hooks/useVoiceRecording', () => ({
  useVoiceRecording: () => ({ startDictation: vi.fn(), endDictation: vi.fn() }),
}))

class MockSpeechSynthesisUtterance {
  text: string
  constructor(text: string) { this.text = text }
}
Object.defineProperty(window, 'SpeechSynthesisUtterance', {
  writable: true, configurable: true, value: MockSpeechSynthesisUtterance,
})

describe('ChatPage turn restore', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    setSessionId(null)
  })

  it('reconstructs status from a stored turn id', async () => {
    localStorage.setItem('session_id', 'session-restore-1')
    localStorage.setItem('active_turn_session-restore-1', 'turn-stored-1')
    vi.mocked(api.getChatStatus).mockResolvedValue({
      stage: 'reasoning', detail: 'thinking', elapsed_s: 3, done: false,
    } as unknown as Awaited<ReturnType<typeof api.getChatStatus>>)

    setSessionId('session-restore-1')

    const { default: ChatPage } = await import('./ChatPage')
    render(() => <ChatPage conversation={null} />)

    await waitFor(() => expect(api.getChatStatus).toHaveBeenCalledWith('turn-stored-1'))
    const status = await import('../../services/status')
    expect(vi.mocked(status.applyRestoredStatus)).toHaveBeenCalledWith(
      'turn-stored-1',
      expect.objectContaining({ stage: 'reasoning', done: false })
    )
  })

  it('reloads the message tail when the restored turn is already done', async () => {
    localStorage.setItem('session_id', 'session-restore-3')
    localStorage.setItem('active_turn_session-restore-3', 'turn-done')
    setUser({ id: 1, name: 'Test User' })
    vi.mocked(api.getChatStatus).mockResolvedValue({
      stage: 'responding', detail: 'writing', elapsed_s: 5, done: true,
    } as unknown as Awaited<ReturnType<typeof api.getChatStatus>>)

    setSessionId('session-restore-3')

    const { default: ChatPage } = await import('./ChatPage')
    render(() => <ChatPage conversation={null} />)

    await waitFor(() => expect(api.getChatStatus).toHaveBeenCalledWith('turn-done'))
    await waitFor(() => expect(localStorage.getItem('active_turn_session-restore-3')).toBeNull())
    await waitFor(() => expect(api.getSessionMessages).toHaveBeenCalled())
  })

  it('clears the stored id and reports interrupted on a 404', async () => {
    localStorage.setItem('session_id', 'session-restore-2')
    localStorage.setItem('active_turn_session-restore-2', 'turn-gone')
    const err = new Error('Unknown turn_id') as Error & { status?: number }
    err.status = 404
    vi.mocked(api.getChatStatus).mockRejectedValue(err)

    setSessionId('session-restore-2')

    const { default: ChatPage } = await import('./ChatPage')
    render(() => <ChatPage conversation={null} />)

    await waitFor(() => expect(api.getChatStatus).toHaveBeenCalledWith('turn-gone'))
    await waitFor(() => expect(localStorage.getItem('active_turn_session-restore-2')).toBeNull())
    expect(await screen.findByText(/interrupted/i)).toBeTruthy()
  })
})