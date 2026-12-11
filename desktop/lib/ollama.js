// Ollama lives on the host, not in the stack, so the container being healthy
// says nothing about whether chat can work. A short probe turns "the app loads
// and every message fails" into a sentence the user can act on.

const DEFAULT_URL = 'http://127.0.0.1:11434/api/tags'

async function checkOllama({
  url = DEFAULT_URL,
  fetchImpl = fetch,
  timeoutMs = 3000,
} = {}) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const response = await fetchImpl(url, { signal: controller.signal })
    if (!response.ok) {
      return { ok: false, error: `Ollama answered HTTP ${response.status}.` }
    }
    const data = await response.json()
    const models = Array.isArray(data?.models) ? data.models.length : 0
    if (models === 0) {
      return { ok: false, error: 'Ollama is running but has no models pulled.' }
    }
    return { ok: true, models }
  } catch (err) {
    // A refused connection and an aborted probe are the same problem to a user:
    // nothing is listening on the port.
    return { ok: false, error: `Ollama is not reachable on ${DEFAULT_URL.replace('/api/tags', '')}: ${err?.message || err}` }
  } finally {
    clearTimeout(timer)
  }
}

module.exports = { checkOllama, DEFAULT_URL }
