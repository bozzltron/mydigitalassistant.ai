import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { api, postChatStream, getFrames, getAssociations, listFiles, postFileUpload, deleteFile, getUserSessions, createNewConversation, updateConversationTitle, getSessionMessages, getAssistantName, getSettings, postFeedback, postCorrection, transcribeAudio, getOGPreview, createTurnId, browseFiles, createFolder, movePath, deletePath, rawFileDownloadUrl, readRawFile, indexFiles } from '../services/api'
import { setActingUser } from './actingUser'

const mockFetch = vi.fn()
global.fetch = mockFetch

/** An SSE `Response` whose body streams the given `data:` frames. */
function sseResponse(events: string[]): Response {
  const encoder = new TextEncoder()
  const stream = new ReadableStream({
    start(controller) {
      for (const ev of events) {
        controller.enqueue(encoder.encode(ev))
      }
      controller.close()
    },
  })
  return { ok: true, status: 200, body: stream } as unknown as Response
}

describe('api service', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockFetch.mockReset()
    // User-scoped requests carry the acting account; the API layer throws rather
    // than substituting a default, so the suite has to name one — as the app does
    // by awaiting `fetchUser` before anything else.
    setActingUser(7)
  })

  afterEach(() => {
    vi.restoreAllMocks()
    setActingUser(null)
  })

  describe('the acting account travels with the request', () => {
    it('throws rather than guessing when no account is loaded', async () => {
      setActingUser(null)
      await expect(listFiles()).rejects.toThrow(/No account is loaded/)
    })

    it('scopes the file list, an upload and a map save to that account', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify([])),
      })
      await listFiles()
      expect(mockFetch.mock.calls[0][0]).toBe('/files/list?user_id=7')

      mockFetch.mockResolvedValue({ ok: true, json: () => Promise.resolve({}) })
      await postFileUpload(new File(['x'], 'x.txt'))
      expect(mockFetch.mock.calls[1][0]).toBe('/files/upload?user_id=7')
    })

    it('puts the account in the chat request body, not a literal', async () => {
      mockFetch.mockResolvedValue(sseResponse(['data: {"type": "finalize", "answer": "ok"}\n\n']))
      await postChatStream('Hi')
      const body = JSON.parse(mockFetch.mock.calls[0][1].body)
      expect(body.user_id).toBe(7)
    })
  })

  describe('api', () => {
    it('makes request with correct headers and credentials', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ data: 'test' })),
      })

      await api('/test')

      expect(mockFetch).toHaveBeenCalledWith('/test', {
        headers: {
          'Content-Type': 'application/json',
        },
        credentials: 'include',
      })
    })

    it('throws on non-ok response', async () => {
      mockFetch.mockResolvedValue({
        ok: false,
        status: 400,
        text: () => Promise.resolve(JSON.stringify({ detail: 'Bad request' })),
      })

      await expect(api('/test')).rejects.toThrow('Bad request')
    })

    it('throws on non-ok response with no json body', async () => {
      mockFetch.mockResolvedValue({
        ok: false,
        status: 500,
        text: () => Promise.resolve(''),
      })

      await expect(api('/test')).rejects.toThrow('Unknown error')
    })

    it('returns null for a 200 response with a non-JSON body', async () => {
      // Regression test for the AlertsPanel "Failed to fetch alerts:
      // SyntaxError: JSON.parse: unexpected character at line 1 column 1"
      // bug — a proxy/error page returning HTML (or an empty body) with a
      // 200 status must never throw a JSON parse error.
      mockFetch.mockResolvedValue({
        ok: true,
        status: 200,
        text: () => Promise.resolve('<html><body>upstream error</body></html>'),
      })

      await expect(api('/test')).resolves.toBeNull()
    })
  })

  describe('createTurnId', () => {
    it('generates UUID', () => {
      const id = createTurnId()
      expect(id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i)
    })

    it('generates unique IDs', () => {
      const ids = new Set()
      for (let i = 0; i < 100; i++) {
        ids.add(createTurnId())
      }
      expect(ids.size).toBe(100)
    })
  })

  describe('getFrames', () => {
    it('fetches frames for user', async () => {
      const mockFrames = [{
        id: 1,
        name: 'Test',
        type: 'entity',
        confidence: 0.5,
        essential: 0,
        priority: 0.5,
        owner_user_id: null,
        source_type: null,
        source_url: null,
        source_reliability: null,
        embedding_model: null,
        created_at: '2026-01-01T00:00:00',
        updated_at: '2026-01-01T00:00:00',
      }]
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify(mockFrames)),
      })

      const result = await getFrames(1)

      expect(mockFetch).toHaveBeenCalledWith('/memory/frames?user_id=1', expect.any(Object))
      expect(result).toEqual(mockFrames)
    })

    it('throws loudly when the response shape is wrong', async () => {
      // The schemas exist to turn a backend field rename into a real error
      // instead of `undefined` flowing through the UI.
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify([{ nope: true }])),
      })

      await expect(getFrames(1)).rejects.toThrow(/Unexpected API response shape/)
    })
  })

  describe('getAssociations', () => {
    it('fetches associations for frame', async () => {
      const mockAssociations = [{
        id: 1,
        from_frame_id: 1,
        to_frame_id: 2,
        relation_type: 'related_to',
        confidence: 0.5,
        essential: 0,
        priority: 0.5,
        source_type: null,
        source_url: null,
        source_reliability: null,
        embedding_model: null,
        created_at: '2026-01-01T00:00:00',
      }]
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify(mockAssociations)),
      })

      const result = await getAssociations(1)

      expect(mockFetch).toHaveBeenCalledWith('/memory/frames/1/associations', expect.any(Object))
      expect(result).toEqual(mockAssociations)
    })
  })

  describe('listFiles', () => {
    it('lists files', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify([{ id: '1', name: 'test.txt' }])),
      })

      const result = await listFiles()

      expect(mockFetch).toHaveBeenCalledWith('/files/list?user_id=7', expect.any(Object))
      expect(result).toEqual([{ id: '1', name: 'test.txt' }])
    })
  })

  describe('postFileUpload', () => {
    it('uploads file with FormData', async () => {
      const file = new File(['content'], 'test.txt', { type: 'text/plain' })
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve({ id: '1', name: 'test.txt' }),
      })

      const result = await postFileUpload(file)

      expect(mockFetch).toHaveBeenCalled()
      const call = mockFetch.mock.calls[0]
      expect(call[0]).toBe('/files/upload?user_id=7')
      expect(call[1].method).toBe('POST')
      expect(call[1].body).toBeInstanceOf(FormData)
      expect(result).toEqual({ id: '1', name: 'test.txt' })
    })
  })

  describe('deleteFile', () => {
    it('deletes file', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve({ success: true }),
      })

      const result = await deleteFile('file-123')

      expect(mockFetch).toHaveBeenCalledWith('/files/file-123', {
        method: 'DELETE',
        credentials: 'include',
      })
      expect(result).toEqual({ success: true })
    })
  })

  describe('getUserSessions', () => {
    it('fetches user sessions', async () => {
      const mockSessions = [
        { id: 'conv_1', episode_count: 2, last_activity: '2026-01-01T00:00:00', created_at: '2025-12-01T00:00:00', last_message: 'Hello there' },
      ]
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify(mockSessions)),
      })

      const result = await getUserSessions(1)

      expect(mockFetch).toHaveBeenCalledWith('/users/1/sessions', expect.any(Object))
      expect(result).toEqual(mockSessions)
    })
  })

  describe('createNewConversation', () => {
    it('creates new conversation', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ session_id: 'new-session', message: 'Created' })),
      })

      const result = await createNewConversation(1)

      expect(mockFetch).toHaveBeenCalledWith('/conversations/new?user_id=1', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
      })
      expect(result).toEqual({ session_id: 'new-session', message: 'Created' })
    })
  })

  describe('updateConversationTitle', () => {
    it('updates conversation title', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ session_id: 'session-123', title: 'New Title' })),
      })

      const result = await updateConversationTitle('session-123', 1, 'New Title')

      expect(mockFetch).toHaveBeenCalledWith('/conversations/session-123/title', {
        method: 'PATCH',
        body: JSON.stringify({ user_id: 1, title: 'New Title' }),
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
      })
      expect(result).toEqual({ session_id: 'session-123', title: 'New Title' })
    })
  })

  describe('getSessionMessages', () => {
    it('fetches session messages with limit', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify([{ role: 'user', content: 'Hi' }])),
      })

      const result = await getSessionMessages('session-123', 1, 25)

      expect(mockFetch).toHaveBeenCalledWith('/chat/session/session-123/messages?user_id=1&limit=25', expect.any(Object))
      expect(result).toEqual([{ role: 'user', content: 'Hi' }])
    })

    // Regression: `search_info` was undeclared on SessionMessageSchema, and
    // `z.object()` strips undeclared keys. The backend persisted the payload and
    // sent it, and this parse deleted it, so a restored conversation lost its
    // hero image and its "Searched via Brave" badge. The shape below is exactly
    // what `search_info_payload` writes.
    it('keeps search_info through validation so media survives a reload', async () => {
      const searchInfo = {
        backend: 'brave',
        endpoint: 'llm_context',
        query: 'cute cats',
        results: [
          {
            title: 'A cat',
            url: 'https://example.com/cat',
            thumbnail: 'https://cdn.example.com/cat-thumb.jpg',
            image: 'https://cdn.example.com/cat-full.jpg',
          },
        ],
        video_results: [
          {
            video_id: 'abcdefghijk',
            title: 'A video',
            channel_title: 'A channel',
            thumbnail_url: 'https://cdn.example.com/v.jpg',
            url: 'https://youtube.com/watch?v=abcdefghijk',
          },
        ],
      }
      mockFetch.mockResolvedValue({
        ok: true,
        text: () =>
          Promise.resolve(
            JSON.stringify([{ role: 'assistant', content: 'Here', search_info: searchInfo }])
          ),
      })

      const [message] = await getSessionMessages('session-123', 1, 25)

      expect(message.search_info).toEqual(searchInfo)
    })

    it('tolerates a persisted result with a null thumbnail and image', async () => {
      // `search_info_payload` writes `r.thumbnail` / `r.image` straight through,
      // so a result with neither carries explicit nulls, not absent keys.
      mockFetch.mockResolvedValue({
        ok: true,
        text: () =>
          Promise.resolve(
            JSON.stringify([
              {
                role: 'assistant',
                content: 'Here',
                search_info: {
                  backend: 'searxng',
                  query: 'q',
                  results: [{ title: 'T', url: 'https://e.com', thumbnail: null, image: null }],
                },
              },
            ])
          ),
      })

      const [message] = await getSessionMessages('session-123', 1, 25)

      expect(message.search_info?.results?.[0]).toEqual({
        title: 'T',
        url: 'https://e.com',
        thumbnail: null,
        image: null,
      })
    })

    it('accepts a non-search turn with no search_info', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify([{ role: 'user', content: 'Hi' }])),
      })

      const [message] = await getSessionMessages('session-123', 1, 25)

      expect(message.search_info).toBeUndefined()
    })
  })

  describe('getAssistantName', () => {
    it('fetches assistant name', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ name: 'Assistant' })),
      })

      const result = await getAssistantName()

      expect(mockFetch).toHaveBeenCalledWith('/assistant/name', expect.any(Object))
      expect(result).toEqual({ name: 'Assistant' })
    })
  })

  describe('getSettings', () => {
    it('fetches settings and defaults the map keys when a backend omits them', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ brave_enabled: true, brave_configured: true })),
      })

      const result = await getSettings()

      expect(mockFetch).toHaveBeenCalledWith('/settings', expect.any(Object))
      expect(result).toEqual({
        brave_enabled: true,
        brave_configured: true,
        maps_enabled: false,
        map_tiles_base_url: '',
        map_styles: [],
      })
    })

    it('reads the map keys when the backend sends them', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () =>
          Promise.resolve(
            JSON.stringify({
              brave_enabled: false,
              brave_configured: false,
              maps_enabled: true,
              map_tiles_base_url: 'https://tiles.openfreemap.org/styles',
              map_styles: [
                {
                  id: 'liberty',
                  label: 'Liberty',
                  supports3d: true,
                  point_color: '#c2410c',
                  label_color: '#1c1917',
                },
              ],
            })
          ),
      })

      const result = await getSettings()
      expect(result.maps_enabled).toBe(true)
      expect(result.map_styles[0]?.id).toBe('liberty')
    })
  })

  describe('postFeedback', () => {
    it('posts feedback', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ success: true })),
      })

      await postFeedback('ep-1', 'msg-1', 'positive', 'Great!')

      expect(mockFetch).toHaveBeenCalledWith('/feedback', {
        method: 'POST',
        body: JSON.stringify({ episode_id: 'ep-1', message_id: 'msg-1', kind: 'positive', comment: 'Great!' }),
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
      })
    })
  })

  describe('postCorrection', () => {
    it('posts correction', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ success: true })),
      })

      await postCorrection('ep-1', 'msg-1', 'Correction text')

      expect(mockFetch).toHaveBeenCalledWith('/correction', {
        method: 'POST',
        body: JSON.stringify({ episode_id: 'ep-1', message_id: 'msg-1', correction_text: 'Correction text' }),
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
      })
    })
  })

  describe('transcribeAudio', () => {
    it('transcribes audio blob', async () => {
      const blob = new Blob(['audio'], { type: 'audio/webm' })
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve({ text: 'Hello world' }),
      })

      const result = await transcribeAudio(blob)

      expect(mockFetch).toHaveBeenCalled()
      const call = mockFetch.mock.calls[0]
      expect(call[0]).toBe('/transcribe')
      expect(call[1].method).toBe('POST')
      expect(call[1].body).toBeInstanceOf(FormData)
      expect(result).toEqual({ text: 'Hello world' })
    })
  })

  describe('getOGPreview', () => {
    it('fetches OG preview', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ title: 'Test', image: 'img.png' })),
      })

      const result = await getOGPreview('https://example.com')

      expect(mockFetch).toHaveBeenCalledWith('/og-preview?url=https%3A%2F%2Fexample.com', expect.any(Object))
      expect(result).toEqual({ title: 'Test', image: 'img.png' })
    })
  })

  describe('postChatStream', () => {
    it('accumulates streamed text and returns without ReferenceError', async () => {
      // Regression test: the return object previously referenced undeclared
      // `finalSessionId`/`finalTaskType`/etc., throwing a ReferenceError the
      // moment the stream completed and erasing the good streamed answer.
      const events = [
        'data: {"type": "stage", "stage": "recall", "detail": "checking my memory"}\n\n',
        'data: {"type": "text_delta", "delta": "Hello"}\n\n',
        'data: {"type": "text_delta", "delta": " world"}\n\n',
        'data: {"type": "finalize", "answer": "Hello world"}\n\n',
      ]
      mockFetch.mockResolvedValue(sseResponse(events))

      const result = await postChatStream('Hi', 'session-123', [], 'turn-1')

      expect(result.response).toBe('Hello world')
      expect(result.session_id).toBe('session-123')
      // Fields the backend does not send over SSE stay undefined — they must
      // not throw.
      expect(result.task_type).toBeUndefined()
    })

    it('falls back to an empty session id when none is provided', async () => {
      mockFetch.mockResolvedValue(
        sseResponse(['data: {"type": "finalize", "answer": "ok"}\n\n']),
      )

      const result = await postChatStream('Hi')

      expect(result.session_id).toBe('')
      expect(result.response).toBe('ok')
    })

    it('emits stage and text events through onEvent in order', async () => {
      const events = [
        'data: {"type": "stage", "stage": "recall", "detail": "checking my memory"}\n\n',
        'data: {"type": "text_delta", "delta": "Hi"}\n\n',
        'data: {"type": "finalize", "answer": "Hi"}\n\n',
      ]
      mockFetch.mockResolvedValue(sseResponse(events))
      const seen: Array<{ type: string; stage?: string }> = []

      await postChatStream('Hi', 'session-123', [], 'turn-1', false, undefined, (event) => {
        seen.push(event)
      })

      expect(seen.map((e) => e.type)).toEqual(['stage', 'text_delta', 'finalize'])
      expect(seen[0].stage).toBe('recall')
    })

    it('surfaces meta fields (task_type, search_info, summaries) on the result', async () => {
      // Regression test: the backend now emits a final meta event with the
      // transparency fields the non-streaming response used to carry. They
      // must land on the resolved ChatResponse so the consent dialog, "what
      // I learned", and the search trace can render.
      const events = [
        'data: {"type": "text_delta", "delta": "Yes"}\n\n',
        'data: {"type": "finalize", "answer": "Yes"}\n\n',
        'data: {"type": "meta", "session_id": "session-456", "task_type": "search", '
          + '"extraction_summary": {"slots_applied": 1}, '
          + '"search_extraction_summary": {"slots_applied": 2}, '
          + '"search_info": {"backend": "brave", "query": "capital of texas", "results": []}}\n\n',
      ]
      mockFetch.mockResolvedValue(sseResponse(events))

      const result = await postChatStream('Find the capital of Texas', 'session-456', [], 'turn-2')

      expect(result.session_id).toBe('session-456')
      expect(result.task_type).toBe('search')
      expect(result.extraction_summary).toEqual({ slots_applied: 1 })
      expect(result.search_extraction_summary).toEqual({ slots_applied: 2 })
      expect(result.search_info).toEqual({
        backend: 'brave',
        query: 'capital of texas',
        results: [],
      })
    })

    it('throws a useful error when the stream returns non-ok', async () => {
      mockFetch.mockResolvedValue({
        ok: false,
        status: 500,
        json: () => Promise.resolve({ detail: 'boom' }),
      })

      await expect(postChatStream('Hi')).rejects.toThrow('boom')
    })

    it('includes max_intelligence in the stream request body when passed', async () => {
      mockFetch.mockResolvedValue(
        sseResponse(['data: {"type": "finalize", "answer": "ok"}\n\n']),
      )

      await postChatStream('hard stream query', 'session-1', [], 'turn-9', false, true)

      expect(mockFetch).toHaveBeenCalled()
      const call = mockFetch.mock.calls[0]
      expect(call[0]).toBe('/chat/stream')
      expect(JSON.parse(call[1].body)).toMatchObject({
        user_id: 7,
        message: 'hard stream query',
        session_id: 'session-1',
        turn_id: 'turn-9',
        search_consent: false,
        max_intelligence: true,
      })
    })

    it('omits max_intelligence when not passed', async () => {
      mockFetch.mockResolvedValue(
        sseResponse(['data: {"type": "finalize", "answer": "ok"}\n\n']),
      )

      await postChatStream('plain query', 'session-1', [], 'turn-10')

      const call = mockFetch.mock.calls[0]
      const body = JSON.parse(call[1].body)
      expect(body.max_intelligence).toBeUndefined()
    })
  describe('path-based file browser api', () => {
    it('browses folders with encoded path and optional flags', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ path: 'characters', parent: '', folders: [], files: [] })),
      })
      await browseFiles('characters/villains', { includeHidden: true, includeCounts: true })
      const url = mockFetch.mock.calls[0][0] as string
      const parsed = new URL(`http://x${url}`)
      expect(parsed.pathname).toBe('/files/browse')
      expect(parsed.searchParams.get('user_id')).toBe('7')
      expect(parsed.searchParams.get('path')).toBe('characters/villains')
      expect(parsed.searchParams.get('include_hidden')).toBe('true')
      expect(parsed.searchParams.get('include_counts')).toBe('true')
    })

    it('creates a folder', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ status: 'ok', path: 'characters/villains' })),
      })
      await createFolder('characters/villains')
      expect(mockFetch.mock.calls[0][0]).toBe('/files/folders?user_id=7')
      expect(JSON.parse(mockFetch.mock.calls[0][1].body)).toEqual({
        path: 'characters/villains',
        parents: false,
      })
    })

    it('moves a path', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ status: 'ok', from_path: 'a', to_path: 'b', moved_files: 1, moved_frames: 1 })),
      })
      await movePath('a', 'b')
      expect(mockFetch.mock.calls[0][0]).toBe('/files/move?user_id=7')
      expect(JSON.parse(mockFetch.mock.calls[0][1].body)).toEqual({ from_path: 'a', to_path: 'b' })
    })

    it('deletes a path recursively and reads raw files', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({ status: 'ok', path: 'characters', files_removed: 2, dirs_removed: 1, pruned_frames: 1 })),
      })
      await deletePath('characters', true)
      expect(mockFetch.mock.calls[0][0]).toBe(
        '/files/path?user_id=7&path=characters&recursive=true',
      )
      expect(mockFetch.mock.calls[0][1].method).toBe('DELETE')

      await readRawFile('characters/hero.md')
      expect(mockFetch.mock.calls[1][0]).toBe('/files/raw?user_id=7&path=characters%2Fhero.md')

      expect(rawFileDownloadUrl('characters/hero.md', true)).toBe(
        '/files/raw/download?user_id=7&path=characters%2Fhero.md&inline=true',
      )
    })

    it('runs a bounded index pass', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        text: () => Promise.resolve(JSON.stringify({
          status: 'ok', files_seen: 1, indexed: ['a.md'], indexed_count: 1,
          skipped: [], skipped_count: 0, stale: [], stale_count: 0,
          unchanged_count: 0, budget_exhausted: false, cursor: null,
        })),
      })
      const report = await indexFiles()
      expect(mockFetch.mock.calls[0][0]).toBe('/files/index?user_id=7')
      expect(mockFetch.mock.calls[0][1].method).toBe('POST')
      expect(report.indexed).toEqual(['a.md'])
    })

    it('uploads into a folder when one is given', async () => {
      mockFetch.mockResolvedValue({
        ok: true,
        json: () => Promise.resolve({ status: 'ok' }),
      })
      await postFileUpload(new File(['x'], 'x.txt'), 'characters')
      expect(mockFetch.mock.calls[0][0]).toBe('/files/upload?user_id=7&path=characters')
    })
  })

  })
})