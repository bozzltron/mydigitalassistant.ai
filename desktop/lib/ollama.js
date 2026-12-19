// Ollama lives on the host, not in the stack, so the container being healthy
// says nothing about whether chat can work. A short probe turns "the app loads
// and every message fails" into a sentence the user can act on.

const DEFAULT_BASE = 'http://127.0.0.1:11434'
const DEFAULT_URL = `${DEFAULT_BASE}/api/tags`

// The minimum fleet from README.md / assistant/backend/config.py. A running
// Ollama with zero models is the easiest failure to see, but a running Ollama
// with two unrelated models fails the same way; checking names is the only way
// to catch it before the first failed message.
const REQUIRED_MODELS = Object.freeze([
  'qwen4:35b-a3b-q4_K_M', // chat + tools
  'qwen3.5:4b', // extraction + routing + compute
  'qwen3-embedding:0.6b', // embeddings
  'tev1:0.8b', // decision model
])

function modelNames(models) {
  const names = new Set()
  for (const model of models || []) {
    if (typeof model === 'string') names.add(model.toLowerCase())
    else if (model && typeof model === 'object') {
      if (typeof model.name === 'string') names.add(model.name.toLowerCase())
      if (typeof model.model === 'string') names.add(model.model.toLowerCase())
    }
  }
  return names
}

function hasModel(required, names) {
  const lower = required.toLowerCase()
  if (names.has(lower)) return true
  // Ollama treats `foo` and `foo:latest` as the same tag; accept that spelling.
  if (!lower.includes(':') && names.has(`${lower}:latest`)) return true
  if (lower.endsWith(':latest') && names.has(lower.slice(0, -':latest'.length))) return true
  return false
}

async function checkOllama({
  url = DEFAULT_URL,
  fetchImpl = fetch,
  timeoutMs = 3000,
  requiredModels = REQUIRED_MODELS,
} = {}) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const response = await fetchImpl(url, { signal: controller.signal })
    if (!response.ok) {
      return {
        ok: false,
        running: true,
        error: `Ollama answered HTTP ${response.status}.`,
        models: 0,
        missing: [...requiredModels],
      }
    }
    const data = await response.json()
    const models = Array.isArray(data?.models) ? data.models : []
    if (models.length === 0) {
      return {
        ok: false,
        running: true,
        error: 'Ollama is running but has no models pulled.',
        models: 0,
        missing: [...requiredModels],
      }
    }
    const names = modelNames(models)
    const missing = requiredModels.filter((name) => !hasModel(name, names))
    if (missing.length > 0) {
      return {
        ok: false,
        running: true,
        error: `Ollama is running but is missing required models: ${missing.join(', ')}.`,
        models: models.length,
        missing,
      }
    }
    return { ok: true, running: true, models: models.length, missing: [] }
  } catch (err) {
    // A refused connection and an aborted probe are the same problem to a user:
    // nothing is listening on the port.
    return {
      ok: false,
      running: false,
      error: `Ollama is not reachable on ${url.replace('/api/tags', '')}: ${err?.message || err}`,
      models: 0,
      missing: [...requiredModels],
    }
  } finally {
    clearTimeout(timer)
  }
}

function lineProgress(line) {
  const text = String(line || '').trim()
  if (!text) return null
  let data
  try {
    data = JSON.parse(text)
  } catch {
    return { status: text, percent: null }
  }
  if (data.error) throw new Error(String(data.error))
  const completed = Number(data.completed)
  const total = Number(data.total)
  const percent =
    Number.isFinite(completed) && Number.isFinite(total) && total > 0
      ? Math.min(100, Math.round((completed / total) * 100))
      : null
  return { status: String(data.status || ''), percent }
}

/**
 * Pull one model through Ollama's own HTTP API, streaming progress to
 * `onProgress`. Using the API rather than spawning `ollama pull` keeps this
 * working when the CLI is not on a Finder-launched app's PATH and means the
 * download is a normal Ollama operation, not a shell invocation built from a
 * renderer argument.
 */
async function pullModel({
  model,
  baseUrl = DEFAULT_BASE,
  fetchImpl = fetch,
  onProgress = () => {},
} = {}) {
  if (typeof model !== 'string' || !REQUIRED_MODELS.includes(model)) {
    throw new Error('This model is not in the required model list.')
  }
  const response = await fetchImpl(`${baseUrl}/api/pull`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: model, stream: true }),
  })
  if (!response.ok) {
    throw new Error(`Ollama answered HTTP ${response.status} while pulling ${model}.`)
  }

  let buffer = ''
  let last = { status: 'Starting…', percent: null }
  const consume = (text) => {
    buffer += text
    const lines = buffer.split('\n')
    buffer = lines.pop() || ''
    for (const line of lines) {
      const update = lineProgress(line)
      if (update) {
        last = update
        onProgress(last)
      }
    }
  }

  if (response.body && typeof response.body[Symbol.asyncIterator] === 'function') {
    const decoder = new TextDecoder()
    for await (const chunk of response.body) {
      consume(typeof chunk === 'string' ? chunk : decoder.decode(chunk, { stream: true }))
    }
  } else {
    consume(await response.text())
  }
  if (buffer.trim()) {
    const update = lineProgress(buffer)
    if (update) {
      last = update
      onProgress(last)
    }
  }
  return last
}

module.exports = {
  checkOllama,
  pullModel,
  modelNames,
  hasModel,
  DEFAULT_URL,
  DEFAULT_BASE,
  REQUIRED_MODELS,
}
