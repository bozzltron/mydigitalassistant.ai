/**
 * Typed fetch wrapper for API endpoints.
 * Uses Zod schemas for request/response validation.
 */
import { z } from 'zod'
import { actingUser } from './actingUser'
import { setAuthUser } from '../state/auth'
import { debug } from './logger'
import type {
  AttachedFile,
  ChatResponse,
  ExtractionSummary,
  Slot,
  SearchInfo,
  Frame,
  Association,
  FileEntry,
  FileUploadResult,
  BrowseResult,
  RawFileResponse,
  FileIndexReport,
  User,
  SessionSummary,
  SessionMessage,
  DeletedSession,
  OgPreviewResponse,
  MapFeatureCollection,
  Task,
  TaskChange,
  TaskRunResult,
} from '../types'

const BASE_URL = import.meta.env.VITE_API_BASE_URL || ''

// Zod schemas for validated endpoints only: a schema with no `validate()`
// caller is a false promise that the response was checked, so dead ones are
// removed rather than left lying around.
export const FrameSchema = z.object({
  id: z.number().int(),
  name: z.string(),
  type: z.string(),
  confidence: z.number(),
  essential: z.number(),
  priority: z.number(),
  owner_user_id: z.number().nullable(),
  source_type: z.string().nullable(),
  source_url: z.string().nullable(),
  source_reliability: z.number().nullable(),
  embedding_model: z.string().nullable(),
  created_at: z.string().nullable(),
  updated_at: z.string().nullable(),
})

export const AssociationSchema = z.object({
  id: z.number().int(),
  from_frame_id: z.number().int(),
  to_frame_id: z.number().int(),
  relation_type: z.string(),
  confidence: z.number(),
  essential: z.number(),
  priority: z.number(),
  source_type: z.string().nullable(),
  source_url: z.string().nullable(),
  source_reliability: z.number().nullable(),
  embedding_model: z.string().nullable(),
  created_at: z.string().nullable(),
})

export const UserSchema = z.object({
  id: z.number().int(),
  name: z.string(),
  created_at: z.string().nullable(),
})

export const SessionSummarySchema = z.object({
  id: z.string(),
  episode_count: z.number().int(),
  last_activity: z.string().nullable(),
  created_at: z.string().nullable(),
  last_message: z.string(),
})

// `search_info` has to be declared here for it to survive a reload. `z.object()`
// strips undeclared keys, so a schema that omits a field the UI reads deletes it
// silently — which is what made the hero image disappear after a refresh while
// the backend was still persisting and sending it. Fields mirror `SearchInfo` in
// `types/chat.ts`; keep the two in step, and add a case to `sessionMessageSchema`
// in api.test.ts when you touch either.
const SearchResultItemSchema = z.object({
  title: z.string(),
  url: z.string(),
  // Live results only; the persisted episode payload omits them.
  snippet: z.string().optional(),
  engine: z.string().optional(),
  thumbnail: z.string().nullable().optional(),
  /** Full-size image; `searchMedia` falls back to `thumbnail` without it. */
  image: z.string().nullable().optional(),
})

const YouTubeVideoSchema = z.object({
  video_id: z.string(),
  title: z.string(),
  channel_title: z.string().nullable().optional(),
  thumbnail_url: z.string().nullable().optional(),
  url: z.string().nullable().optional(),
  published_at: z.string().nullable().optional(),
  duration: z.string().nullable().optional(),
})

export const SearchInfoSchema = z.object({
  backend: z.string(),
  // Which endpoint served it (Brave: `llm_context` | `web`); absent for SearXNG.
  endpoint: z.string().optional(),
  query: z.string(),
  engines: z.array(z.string()).optional(),
  results: z.array(SearchResultItemSchema).optional(),
  video_results: z.array(YouTubeVideoSchema).optional(),
  sensitivity: z
    .object({
      // Enumerated, not a bare string, so the parse output matches
      // `SensitivityResult` and the consent badge cannot render an unknown level.
      level: z.enum(['safe', 'sensitive', 'ambiguous']),
      reason: z.string(),
      // The consent badge reads `.length` unconditionally, so default rather than
      // leave a hole for a turn that persisted a level but no categories.
      categories: z.array(z.string()).default([]),
    })
    .optional(),
  consent_required: z.boolean().optional(),
})

export const SessionMessageSchema = z.object({
  role: z.string(),
  content: z.string(),
  timestamp: z.string().optional(),
  // The backend sends `null` for a non-search turn. Collapse that to `undefined`
  // so `SearchInfo | undefined` in the app matches what the parse produces,
  // rather than forcing every reader to handle a third state.
  search_info: SearchInfoSchema.nullable()
    .optional()
    .transform((v) => v ?? undefined),
})

export const AssistantNameSchema = z.object({
  name: z.string(),
})

export const MapStyleSchema = z.object({
  id: z.string(),
  label: z.string(),
  supports3d: z.boolean(),
  point_color: z.string(),
  label_color: z.string(),
  // Defaulted like the rest of this schema, so a backend without the key still
  // renders. The default is the font the tile server actually serves: MapLibre's
  // own default (`Open Sans Regular`) is a 404 on OpenFreeMap, and a glyph that
  // failed to load has zero advance width — the label comes out as unreadable
  // overlapping text rather than as an error. That `/settings` always sends it is
  // pinned by the backend's own test.
  label_font: z.array(z.string()).default(['Noto Sans Regular']),
})

export const SettingsSchema = z.object({
  brave_enabled: z.boolean(),
  brave_configured: z.boolean(),
  // Defaulted so a backend (or a test mock) without the map keys does not break
  // the settings read — maps simply read as disabled.
  maps_enabled: z.boolean().default(false),
  map_tiles_base_url: z.string().default(''),
  map_styles: z.array(MapStyleSchema).default([]),
})

// Re-export types from shared types
export type {
  AttachedFile,
  ChatResponse,
  ExtractionSummary,
  Slot,
  SearchInfo,
  Frame,
  Association,
  FileEntry,
  FileUploadResult,
  User,
  SessionSummary,
  SessionMessage,
  DeletedSession,
  OgPreviewResponse,
}

// API functions with types
export async function api<T>(
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const url = `${BASE_URL}${path}`
  debug('[api] Request:', options.method || 'GET', url)
  const response = await fetch(url, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...options.headers,
    },
    credentials: 'include',
  })

  debug('[api] Response:', response.status, response.statusText)
  // Read the body as text and parse defensively: a proxy or error page can
  // return a non-JSON body (HTML, empty 200, gzip'd error), and response.json()
  // would throw SyntaxError ("unexpected character at line 1 column 1") that
  // surfaces as unhelpful "Failed to fetch alerts" style errors. A disturbed
  // Response stream can't be re-read, so text() first is the only safe order.
  const bodyText = await response.text()
  let data: unknown = null
  if (bodyText.trim()) {
    try {
      data = JSON.parse(bodyText)
    } catch {
      data = null
    }
  }

  if (response.status === 401) {
    // The session ended (expired, revoked, or the backend restarted and no
    // longer holds the unwrapped key). Drop the gate back to sign-in rather
    // than leaving pages that 401 on every read.
    setAuthUser(null)
  }

  if (!response.ok) {
    const detail =
      data && typeof data === 'object' && 'detail' in data
        ? String((data as { detail: unknown }).detail)
        : 'Unknown error'
    console.error('[api] Error:', detail)
    const err = new Error(detail)
    ;(err as Error & { status?: number }).status = response.status
    throw err
  }

  debug('[api] Response data:', data)
  return data as T
}

/**
 * Parse a response against its Zod schema.
 *
 * The schemas above were dead code: `api()` cast the body with `as Promise<T>`
 * and never parsed it, so a backend field rename or a shape change reached the
 * UI as `undefined` instead of a loud error. This is the contract check the
 * schemas were written for.
 */
function validate<T>(schema: z.ZodType<T>, data: unknown): T {
  const result = schema.safeParse(data)
  if (!result.success) {
    console.error('[api] Schema validation failed:', result.error.issues)
    throw new Error(`Unexpected API response shape: ${result.error.issues[0]?.message ?? 'invalid'}`)
  }
  return result.data
}

export interface StreamEvent {
  type: 'text_delta' | 'tool_call' | 'tool_result' | 'finalize' | 'error' | 'stage' | 'meta'
  delta?: string
  tool_calls?: Array<{ name: string; arguments: Record<string, unknown> }>
  tool_name?: string
  success?: boolean
  data?: Record<string, unknown>
  error?: string
  answer?: string
  reasoning_trace?: string | null
  stage?: string
  detail?: string
  session_id?: string
  task_type?: string
  // The trace panel's data: the memory injected into this turn and the sources
  // it cited. Present on a live `meta` event; not persisted per episode.
  memory_context?: string
  citations?: string[]
  extraction_summary?: ExtractionSummary
  search_extraction_summary?: ExtractionSummary
  search_info?: SearchInfo
  // The tool loop's peak prompt and its window, on the `meta` event -- the
  // context meter.
  prompt_tokens?: number
  context_window?: number
  // Stored conversation summary and honest coverage/stale state, on `meta`.
  conversation_summary?: string
  conversation_summary_stale?: boolean
  conversation_summary_turn_count?: number
  conversation_summary_total_turns?: number
}

export async function postChatStream(
  message: string,
  session_id?: string,
  attached_files?: AttachedFile[],
  turn_id?: string,
  search_consent?: boolean,
  max_intelligence?: boolean,
  onEvent?: (event: StreamEvent) => void
): Promise<ChatResponse> {
  const requestBody = {
    // The acting account, resolved once in `services/actingUser` rather than
    // defaulted here: a literal default is how a turn is filed under the wrong
    // household member.
    user_id: actingUser(),
    message,
    session_id,
    attached_files,
    turn_id,
    search_consent,
    max_intelligence,
  }

  const url = `${BASE_URL}/chat/stream`
  const response = await fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    credentials: 'include',
    body: JSON.stringify(requestBody),
  })

  if (response.status === 401) {
    setAuthUser(null)
  }

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: 'Unknown error' }))
    console.error('[api] Stream error:', error)
    throw new Error(error.detail || `HTTP ${response.status}`)
  }

  if (!response.body) {
    throw new Error('No response body')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  let finalAnswer = ''
  // Accumulators for the ChatResponse-shaped return value. These were
  // previously referenced without being declared, which threw a ReferenceError
  // the moment the stream completed (and the caller then overwrote the good
  // streamed text with 'Error: Failed to send message').
  let finalSessionId: string | undefined
  let finalTaskType: string | undefined
  let finalExtractionSummary: ExtractionSummary | undefined
  let finalSearchExtractionSummary: ExtractionSummary | undefined
  let finalSearchInfo: SearchInfo | undefined

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break

      buffer += decoder.decode(value, { stream: true })

      // Split by double newline for SSE events
      const events = buffer.split('\n\n')
      buffer = events.pop() || ''

      for (const eventText of events) {
        if (!eventText.trim()) continue
        if (!eventText.startsWith('data: ')) continue

        const data = eventText.slice(6).trim()
        if (!data || data === '[DONE]') continue

        try {
          const event: StreamEvent = JSON.parse(data)

          if (onEvent) {
            onEvent(event)
          }

          // Accumulate final answer for return value
          if (event.type === 'text_delta' && event.delta) {
            finalAnswer += event.delta
          } else if (event.type === 'finalize') {
            finalAnswer = event.answer || finalAnswer
            // The finalize event doesn't include task_type, extraction_summary, etc.
            // Those would need to be sent in a separate event or we need to handle differently
          } else if (event.type === 'meta') {
            if (event.session_id) finalSessionId = event.session_id
            if (event.task_type) finalTaskType = event.task_type
            if (event.extraction_summary) finalExtractionSummary = event.extraction_summary
            if (event.search_extraction_summary) finalSearchExtractionSummary = event.search_extraction_summary
            if (event.search_info) finalSearchInfo = event.search_info
          }
        } catch (e) {
          console.warn('Failed to parse SSE event:', e, data)
        }
      }
    }

    // Process any remaining buffer
    if (buffer.trim() && buffer.startsWith('data: ')) {
      const data = buffer.slice(6).trim()
      try {
        const event: StreamEvent = JSON.parse(data)
        if (onEvent) onEvent(event)
        if (event.type === 'finalize' && event.answer) {
          finalAnswer = event.answer
        } else if (event.type === 'meta') {
          if (event.session_id) finalSessionId = event.session_id
          if (event.task_type) finalTaskType = event.task_type
          if (event.extraction_summary) finalExtractionSummary = event.extraction_summary
          if (event.search_extraction_summary) finalSearchExtractionSummary = event.search_extraction_summary
          if (event.search_info) finalSearchInfo = event.search_info
        }
      } catch (e) {
        console.warn('Failed to parse final SSE event:', e)
      }
    }
  } finally {
    reader.releaseLock()
  }

  // Return a ChatResponse-like object (note: missing some fields that only come from non-streaming)
  return {
    session_id: finalSessionId || session_id || '',
    response: finalAnswer,
    task_type: finalTaskType,
    extraction_summary: finalExtractionSummary,
    search_extraction_summary: finalSearchExtractionSummary,
    search_info: finalSearchInfo,
  } as ChatResponse
}

export function createTurnId(): string {
  return crypto.randomUUID()
}

export async function getFrames(user_id: number): Promise<Frame[]> {
  debug('Fetching frames for user:', user_id)
  const data = await api<unknown>(`/memory/frames?user_id=${user_id}`)
  return validate(z.array(FrameSchema), data)
}

export async function getAssociations(frame_id: number): Promise<Association[]> {
  debug('Fetching associations for frame:', frame_id)
  const data = await api<unknown>(`/memory/frames/${frame_id}/associations`)
  return validate(z.array(AssociationSchema), data)
}

export async function listFiles(): Promise<FileEntry[]> {
  debug('Listing files')
  return api<FileEntry[]>(`/files/list?user_id=${actingUser()}`)
}

/** Browse one folder from the sandbox disk (filesystem is the source of truth). */
export async function browseFiles(
  path = '',
  options: { includeHidden?: boolean; includeCounts?: boolean } = {},
): Promise<BrowseResult> {
  debug('Browsing folder:', path || '/')
  const params = new URLSearchParams({ user_id: String(actingUser()), path })
  if (options.includeHidden) params.set('include_hidden', 'true')
  if (options.includeCounts) params.set('include_counts', 'true')
  return api<BrowseResult>(`/files/browse?${params.toString()}`)
}

export async function createFolder(
  path: string,
  parents = false,
): Promise<{ status: string; path: string }> {
  debug('Creating folder:', path)
  return api<{ status: string; path: string }>(
    `/files/folders?user_id=${actingUser()}`,
    { method: 'POST', body: JSON.stringify({ path, parents }) },
  )
}

export async function movePath(
  fromPath: string,
  toPath: string,
): Promise<{
  status: string
  from_path: string
  to_path: string
  moved_files: number
  moved_frames: number
}> {
  debug('Moving path:', fromPath, '->', toPath)
  return api(`/files/move?user_id=${actingUser()}`, {
    method: 'POST',
    body: JSON.stringify({ from_path: fromPath, to_path: toPath }),
  })
}

export async function deletePath(
  path: string,
  recursive = false,
): Promise<{
  status: string
  path: string
  files_removed: number
  dirs_removed: number
  pruned_frames: number
}> {
  debug('Deleting path:', path, 'recursive:', recursive)
  const params = new URLSearchParams({
    user_id: String(actingUser()),
    path,
    recursive: recursive ? 'true' : 'false',
  })
  return api(`/files/path?${params.toString()}`, { method: 'DELETE' })
}

/** Run one bounded indexing pass for files already on the sandbox disk. */
export async function indexFiles(): Promise<FileIndexReport> {
  debug('Indexing sandbox files')
  return api<FileIndexReport>(`/files/index?user_id=${actingUser()}`, {
    method: 'POST',
  })
}

/** URL for a path-based raw download (tracked or untracked). */
export function rawFileDownloadUrl(path: string, inline = false): string {
  const params = new URLSearchParams({
    user_id: String(actingUser()),
    path,
  })
  if (inline) params.set('inline', 'true')
  return `${BASE_URL}/files/raw/download?${params.toString()}`
}

export async function readRawFile(path: string): Promise<RawFileResponse> {
  debug('Reading raw file:', path)
  const params = new URLSearchParams({
    user_id: String(actingUser()),
    path,
  })
  return api<RawFileResponse>(`/files/raw?${params.toString()}`)
}

export async function postFileUpload(file: File, folder = ''): Promise<FileUploadResult> {
  debug('Uploading file:', file.name, 'into', folder || '/')
  const formData = new FormData()
  formData.append('file', file)
  const params = new URLSearchParams({ user_id: String(actingUser()) })
  if (folder) params.set('path', folder)
  const response = await fetch(`${BASE_URL}/files/upload?${params.toString()}`, {
    method: 'POST',
    body: formData,
    credentials: 'include',
  })
  
  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: 'Unknown error' }))
    throw new Error(error.detail || `HTTP ${response.status}`)
  }
  
  return response.json()
}

export async function deleteFile(file_id: string): Promise<{ success: boolean }> {
  debug('Deleting file:', file_id)
  const response = await fetch(`${BASE_URL}/files/${file_id}`, {
    method: 'DELETE',
    credentials: 'include',
  })
  
  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: 'Unknown error' }))
    throw new Error(error.detail || `HTTP ${response.status}`)
  }
  
  return response.json()
}

export async function renameFile(
  file_id: string,
  new_name: string,
): Promise<{ status: string; path: string; old_path: string }> {
  debug('Renaming file:', file_id, new_name)
  const response = await fetch(`${BASE_URL}/files/${file_id}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ new_name }),
    credentials: 'include',
  })

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: 'Unknown error' }))
    throw new Error(error.detail || `HTTP ${response.status}`)
  }

  return response.json()
}

export async function saveFileContent(
  file_id: string,
  content: string,
): Promise<{ status: string; size: number }> {
  debug('Saving file content:', file_id)
  const response = await fetch(`${BASE_URL}/files/${file_id}/content`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
    credentials: 'include',
  })

  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: 'Unknown error' }))
    throw new Error(error.detail || `HTTP ${response.status}`)
  }

  return response.json()
}

export async function getUserSessions(user_id: number): Promise<SessionSummary[]> {
  debug('Fetching sessions for user:', user_id)
  const data = await api<unknown>(`/users/${user_id}/sessions`)
  return validate(z.array(SessionSummarySchema), data)
}

export async function getUsers(): Promise<User[]> {
  const data = await api<unknown>('/users')
  return validate(z.array(UserSchema), data)
}

export async function createNewConversation(user_id: number): Promise<{ session_id: string; message: string }> {
  debug('Creating new conversation for user:', user_id)
  return api<{ session_id: string; message: string }>(`/conversations/new?user_id=${user_id}`, {
    method: 'POST',
  })
}

export async function updateConversationTitle(
  session_id: string,
  user_id: number,
  title: string
): Promise<{ session_id: string; title: string }> {
  debug('Updating conversation title:', { session_id, user_id, title })
  return api<{ session_id: string; title: string }>(
    `/conversations/${encodeURIComponent(session_id)}/title`,
    {
      method: 'PATCH',
      body: JSON.stringify({ user_id, title }),
    }
  )
}

export async function getSessionMessages(
  session_id: string,
  user_id: number,
  limit: number = 50
): Promise<SessionMessage[]> {
  debug('Fetching session messages:', { session_id, user_id, limit })
  const data = await api<unknown>(
    `/chat/session/${encodeURIComponent(session_id)}/messages?user_id=${user_id}&limit=${limit}`
  )
  return validate(z.array(SessionMessageSchema), data)
}

export async function getAssistantName(): Promise<{ name: string }> {
  const data = await api<unknown>('/assistant/name')
  return validate(AssistantNameSchema, data)
}

export async function getSettings(): Promise<z.infer<typeof SettingsSchema>> {
  const data = await api<unknown>('/settings')
  return validate(SettingsSchema, data)
}

export interface TurnStatusResponse {
  stage: string
  detail: string
  elapsed_s: number
  done: boolean
}

export async function getChatStatus(turn_id: string): Promise<TurnStatusResponse> {
  // 404 is meaningful here (the turn is gone → interrupted), so let it throw
  // with a status we can inspect rather than swallowing.
  const data = await api<unknown>(`/chat/status/${encodeURIComponent(turn_id)}`)
  return data as TurnStatusResponse
}

export async function cancelTurn(turn_id: string): Promise<{ status: string; turn_id: string }> {
  return api<{ status: string; turn_id: string }>(
    `/chat/cancel/${encodeURIComponent(turn_id)}`,
    { method: 'POST' }
  )
}

export async function getDbSize(): Promise<{ path: string; bytes: number }> {
  return api<{ path: string; bytes: number }>('/db/size')
}

/**
 * The map files the page can open — the `.geojson` files in the sandbox root.
 *
 * A map is an ordinary sandbox file, so the agent may have written more than one; the
 * page picks which it is working on rather than assuming `map.geojson`.
 */
export async function listMapFiles(): Promise<{ files: string[] }> {
  return api<{ files: string[] }>('/map/files')
}

/**
 * The named map as a FeatureCollection (`map.geojson` when no name is given). An absent
 * file comes back as an empty FeatureCollection, so the page has one shape to handle.
 */
export async function getMap(file?: string): Promise<MapFeatureCollection> {
  const query = file ? `?file=${encodeURIComponent(file)}` : ''
  return api<MapFeatureCollection>(`/map${query}`)
}
/**
 * Replace the named map with the whole FeatureCollection.
 *
 * The page is the only writer (the agent only reads), so it sends the whole file
 * on every change — no per-point endpoints, no read-modify-write race. The server
 * validates and canonicalises; a 422 means the map was refused and not written.
 */
export async function putMap(
  fc: MapFeatureCollection,
  file?: string
): Promise<MapFeatureCollection> {
  const query = new URLSearchParams({ user_id: String(actingUser()) })
  if (file) query.set('file', file)
  return api<MapFeatureCollection>(`/map?${query}`, {
    method: 'PUT',
    body: JSON.stringify(fc),
  })
}

/** A calendar event parsed from `calendar.ics` (P7). */
export interface CalendarEvent {
  uid: string
  summary: string
  description: string | null
  location: string | null
  /** ISO date (`YYYY-MM-DD`) for an all-day event, ISO datetime otherwise. */
  start: string
  end: string | null
  all_day: boolean
  recurring: boolean
}

/** A scheduled task, projected into the calendar as its own layer. */
export interface CalendarTask {
  id: number
  name: string
  next_run: string | null
  last_run: string | null
  enabled: boolean
}

export interface CalendarResponse {
  file: string
  events: CalendarEvent[]
  tasks: CalendarTask[]
  truncated: boolean
}

/**
 * The calendar: events from `calendar.ics` in the sandbox, plus the scheduled
 * tasks projected from memory. A missing file is an empty calendar.
 */
export async function getCalendar(file?: string): Promise<CalendarResponse> {
  const query = new URLSearchParams({ user_id: String(actingUser()) })
  if (file) query.set('file', file)
  return api<CalendarResponse>(`/calendar?${query}`)
}

/**
 * Scheduled tasks. A task is memory, so the page reads and writes the same
 * `scheduled_task` frames chat does — a task created here is visible to "list my
 * scheduled tasks" and vice versa.
 *
 * Every path is under `/tasks/`: `/tasks` itself is the SPA's page route, and the
 * backend serves the SPA for any path it has no exact route for. A handler at the bare
 * path wins and the page returns JSON — see `docs/DEPLOYMENT_MODES.md`.
 */
export async function getTasks(): Promise<Task[]> {
  return api<Task[]>(`/tasks/list?user_id=${actingUser()}`)
}

export async function createTask(name: string, prompt: string): Promise<Task> {
  return api<Task>(`/tasks/create?user_id=${actingUser()}`, {
    method: 'POST',
    body: JSON.stringify({ name, prompt }),
  })
}

export async function improveTaskPrompt(
  prompt: string
): Promise<{ critique: string; suggestion: string }> {
  return api<{ critique: string; suggestion: string }>('/tasks/improve-prompt', {
    method: 'POST',
    body: JSON.stringify({ prompt }),
  })
}

/**
 * Change a task's prompt, pause/resume it, or pick its model tier.
 *
 * The server accepts exactly these three fields (`extra="forbid"`), so a typo here is
 * a 422 rather than a silently ignored change.
 */
export async function updateTask(id: number, change: TaskChange): Promise<Task> {
  return api<Task>(`/tasks/${id}?user_id=${actingUser()}`, {
    method: 'PATCH',
    body: JSON.stringify(change),
  })
}

export async function deleteTask(id: number): Promise<{ status: string }> {
  return api<{ status: string }>(`/tasks/${id}?user_id=${actingUser()}`, { method: 'DELETE' })
}

/**
 * Run a task now, through the same path the scheduler uses.
 *
 * **Not a dry run.** The loop runs for real: it writes an output episode, extraction
 * writes frames and slots, `last_run` and `last_result_summary` are updated, a daily
 * task is rescheduled to the next tick, and a `once` task **disables itself**. There is
 * deliberately no dry-run endpoint — `execute_and_record_task` is the single shared
 * path, and a second one would drift from what the scheduler actually does.
 *
 * The name is URL-encoded: a task name is free text and may contain spaces.
 */
export async function runTaskNow(name: string): Promise<TaskRunResult> {
  return api<TaskRunResult>(
    `/tasks/run-now/${encodeURIComponent(name)}?user_id=${actingUser()}`,
    { method: 'POST' }
  )
}

/**
 * The API validates `kind` against this exact enum server-side; typing it here
 * keeps a typo a compile error instead of a runtime 422.
 */
export type FeedbackKind = 'positive' | 'negative' | 'correction'

export async function postFeedback(
  episode_id: string | null,
  message_id: string,
  kind: FeedbackKind,
  comment: string | null
): Promise<{ status: string }> {
  return api<{ status: string }>('/feedback', {
    method: 'POST',
    body: JSON.stringify({ episode_id, message_id, kind, comment }),
  })
}

export async function postCorrection(
  episode_id: string | null,
  message_id: string,
  correction_text: string
): Promise<{ status: string }> {
  return api<{ status: string }>('/correction', {
    method: 'POST',
    body: JSON.stringify({ episode_id, message_id, correction_text }),
  })
}

export async function transcribeAudio(audioBlob: Blob): Promise<{ text: string }> {
  const formData = new FormData()
  formData.append('file', audioBlob, 'audio.webm')
  
  const response = await fetch(`${BASE_URL}/transcribe`, {
    method: 'POST',
    body: formData,
    credentials: 'include',
  })
  
  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: 'Unknown error' }))
    throw new Error(error.detail || `HTTP ${response.status}`)
  }
  
  return response.json()
}

// Conversation trash can
export async function getDeletedSessions(user_id: number): Promise<DeletedSession[]> {
  debug('Fetching deleted sessions for user:', user_id)
  return api<DeletedSession[]>(`/conversations/trash?user_id=${user_id}`)
}

export async function restoreConversation(session_id: string, user_id: number): Promise<{ status: string; session_id: string }> {
  debug('Restoring conversation:', session_id)
  return api<{ status: string; session_id: string }>(
    `/conversations/${encodeURIComponent(session_id)}/restore?user_id=${user_id}`,
    { method: 'POST' }
  )
}

export async function deleteConversation(session_id: string, user_id: number): Promise<{ status: string; session_id: string }> {
  debug('[deleteConversation] Called with:', session_id, user_id)
  return api<{ status: string; session_id: string }>(
    `/conversations/${encodeURIComponent(session_id)}?user_id=${user_id}`,
    { method: 'DELETE' }
  )
}

export async function getOGPreview(url: string): Promise<OgPreviewResponse> {
  return api<OgPreviewResponse>(`/og-preview?url=${encodeURIComponent(url)}`)
}

export interface Alert {
  id: number
  user_id: number
  type: string
  title: string
  message: string
  source_episode_id: number | null
  severity: string
  created_at: string | null
}

export interface AlertsListResponse {
  alerts: Alert[]
  unread_count: number
}

/** One conversation an alert can be resolved in, for the selector. */
export interface AlertConversationOption {
  session_id: string
  name: string
  last_activity: string | null
  message_count: number
}

export interface AlertConversationOptionsResponse {
  alert_id: number
  conversations: AlertConversationOption[]
}

export interface OpenAlertConversationResponse {
  status: string
  alert_id: number
  session_id: string
  /** null when the alert was attached to a conversation with existing history. */
  episode_id: number | null
  seeded: boolean
}

export async function getAlerts(user_id: number, limit: number = 50): Promise<AlertsListResponse> {
  debug('Fetching alerts for user:', user_id)
  return api<AlertsListResponse>(`/alerts?user_id=${user_id}&limit=${limit}`)
}

export async function markAlertAsRead(alert_id: number, user_id: number): Promise<{ status: string }> {
  debug('Marking alert as read:', alert_id)
  return api<{ status: string }>(
    `/alerts/${encodeURIComponent(String(alert_id))}/read?user_id=${user_id}`,
    { method: 'POST' }
  )
}

/** Close an alert you have received and have nothing to add to.
 *
 * One click, no conversation. The backend records `resolved_by = acknowledged`
 * and writes no episode — an acknowledgement carries no content of its own.
 */
export async function acknowledgeAlert(
  alert_id: number,
  user_id: number
): Promise<{ status: string; alert_id: number }> {
  debug('Acknowledging alert:', alert_id)
  return api<{ status: string; alert_id: number }>(
    `/alerts/${encodeURIComponent(String(alert_id))}/acknowledge?user_id=${user_id}`,
    { method: 'POST' }
  )
}

/** Put an acknowledged alert back in the open set. The undo for a mis-click. */
export async function reopenAlert(
  alert_id: number,
  user_id: number
): Promise<{ status: string; alert_id: number }> {
  debug('Reopening alert:', alert_id)
  return api<{ status: string; alert_id: number }>(
    `/alerts/${encodeURIComponent(String(alert_id))}/reopen?user_id=${user_id}`,
    { method: 'POST' }
  )
}

/** Conversations an alert could be resolved in. Always includes the option list —
 * the backend excludes other alerts' own threads, because resolving one alert
 * inside another's thread entangles two questions. */
export async function getAlertConversationOptions(
  alert_id: number,
  user_id: number,
  limit: number = 20
): Promise<AlertConversationOptionsResponse> {
  debug('Fetching conversation options for alert:', alert_id)
  return api<AlertConversationOptionsResponse>(
    `/alerts/${encodeURIComponent(String(alert_id))}/conversations?user_id=${user_id}&limit=${limit}`
  )
}

/** Attach an alert to a conversation so it can be resolved there.
 *
 * `session_id` is the selector's answer. Omit it and the alert falls back to its
 * own thread — which exists so the call is idempotent, not as the intended path.
 */
export async function openAlertConversation(
  alert_id: number,
  user_id: number,
  session_id?: string
): Promise<OpenAlertConversationResponse> {
  debug('Opening conversation for alert:', alert_id, session_id)
  const query = new URLSearchParams({ user_id: String(user_id) })
  if (session_id) query.set('session_id', session_id)
  return api<OpenAlertConversationResponse>(
    `/alerts/${encodeURIComponent(String(alert_id))}/open?${query.toString()}`,
    { method: 'POST' }
  )
}

export async function markAllAlertsAsRead(user_id: number): Promise<{ status: string }> {
  debug('Marking all alerts as read for user:', user_id)
  return api<{ status: string }>(`/alerts/read-all?user_id=${user_id}`, { method: 'POST' })
}