const test = require('node:test')
const assert = require('node:assert/strict')

const { checkOllama } = require('./ollama')

test('a reachable Ollama with models is fine', async () => {
  const result = await checkOllama({
    fetchImpl: async () => ({ ok: true, json: async () => ({ models: [{}, {}] }) }),
  })
  assert.equal(result.ok, true)
  assert.equal(result.models, 2)
})

test('Ollama with no models pulled is not fine', async () => {
  const result = await checkOllama({
    fetchImpl: async () => ({ ok: true, json: async () => ({ models: [] }) }),
  })
  assert.equal(result.ok, false)
  assert.match(result.error, /no models/)
})

test('an HTTP failure is reported with its status', async () => {
  const result = await checkOllama({ fetchImpl: async () => ({ ok: false, status: 503 }) })
  assert.equal(result.ok, false)
  assert.match(result.error, /503/)
})

test('a refused connection is reported, not thrown', async () => {
  const result = await checkOllama({
    fetchImpl: async () => {
      throw new Error('fetch failed')
    },
  })
  assert.equal(result.ok, false)
  assert.match(result.error, /not reachable/)
  assert.match(result.error, /127\.0\.0\.1:11434/)
})
