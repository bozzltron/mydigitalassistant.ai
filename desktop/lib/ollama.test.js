const test = require('node:test')
const assert = require('node:assert/strict')

const { checkOllama, pullModel, REQUIRED_MODELS, hasModel, modelNames } = require('./ollama')

const allModels = REQUIRED_MODELS.map((name) => ({ name }))

test('a reachable Ollama with all required models is fine', async () => {
  const result = await checkOllama({
    fetchImpl: async () => ({ ok: true, json: async () => ({ models: allModels }) }),
  })
  assert.equal(result.ok, true)
  assert.equal(result.running, true)
  assert.equal(result.models, REQUIRED_MODELS.length)
  assert.deepEqual(result.missing, [])
})

test('Ollama with no models pulled is not fine', async () => {
  const result = await checkOllama({
    fetchImpl: async () => ({ ok: true, json: async () => ({ models: [] }) }),
  })
  assert.equal(result.ok, false)
  assert.equal(result.running, true)
  assert.match(result.error, /no models/)
  assert.deepEqual(result.missing, [...REQUIRED_MODELS])
})

test('Ollama missing one required model names it', async () => {
  const models = allModels.filter((m) => m.name !== 'tev1:0.8b')
  const result = await checkOllama({
    fetchImpl: async () => ({ ok: true, json: async () => ({ models }) }),
  })
  assert.equal(result.ok, false)
  assert.equal(result.running, true)
  assert.deepEqual(result.missing, ['tev1:0.8b'])
  assert.match(result.error, /tev1:0\.8b/)
})

test('Ollama with only unrelated models is not fine', async () => {
  const result = await checkOllama({
    fetchImpl: async () => ({ ok: true, json: async () => ({ models: [{ name: 'llama3:8b' }] }) }),
  })
  assert.equal(result.ok, false)
  assert.match(result.error, /missing required models/)
})

test('the model-name matcher accepts Ollama latest-tag spelling', () => {
  const names = modelNames([{ name: 'qwen3.5:4b' }, { model: 'plain' }])
  assert.equal(hasModel('qwen3.5:4b', names), true)
  assert.equal(hasModel('plain', names), true)
  assert.equal(hasModel('qwen3.5:9b', names), false)
})

test('an HTTP failure is reported with its status', async () => {
  const result = await checkOllama({ fetchImpl: async () => ({ ok: false, status: 503 }) })
  assert.equal(result.ok, false)
  assert.equal(result.running, true)
  assert.match(result.error, /503/)
})

test('a refused connection is reported, not thrown', async () => {
  const result = await checkOllama({
    fetchImpl: async () => {
      throw new Error('fetch failed')
    },
  })
  assert.equal(result.ok, false)
  assert.equal(result.running, false)
  assert.match(result.error, /not reachable/)
  assert.match(result.error, /127\.0\.0\.1:11434/)
})

test('pullModel streams progress and refuses an unknown model', async () => {
  const seen = []
  const lines = [
    JSON.stringify({ status: 'pulling manifest' }),
    JSON.stringify({ status: 'pulling', total: 100, completed: 40 }),
    JSON.stringify({ status: 'success' }),
  ]
  const body = (async function* () {
    for (const line of lines) yield new TextEncoder().encode(`${line}\n`)
  })()
  let requested
  const last = await pullModel({
    model: 'qwen3.5:4b',
    fetchImpl: async (url, options) => {
      requested = { url, options }
      return { ok: true, body }
    },
    onProgress: (p) => seen.push(p),
  })
  assert.match(requested.url, /\/api\/pull$/)
  assert.equal(JSON.parse(requested.options.body).name, 'qwen3.5:4b')
  assert.ok(seen.some((p) => p.percent === 40))
  assert.equal(last.status, 'success')

  await assert.rejects(
    pullModel({ model: 'evil:injected', fetchImpl: async () => { throw new Error('should not fetch') } }),
    /not in the required model list/
  )
})

test('pullModel reports an Ollama-side error', async () => {
  const body = (async function* () {
    yield new TextEncoder().encode(`${JSON.stringify({ error: 'disk full' })}\n`)
  })()
  await assert.rejects(
    pullModel({
      model: 'qwen3.5:4b',
      fetchImpl: async () => ({ ok: true, body }),
    }),
    /disk full/
  )
})
