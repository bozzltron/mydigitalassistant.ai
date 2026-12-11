const test = require('node:test')
const assert = require('node:assert/strict')

const { createStack, parseHealth, describeStatus } = require('./stack')

test('parseHealth only accepts the three real Docker states', () => {
  assert.equal(parseHealth('healthy\n'), 'healthy')
  assert.equal(parseHealth('starting'), 'starting')
  assert.equal(parseHealth('unhealthy'), 'unhealthy')
  assert.equal(parseHealth(''), 'unknown')
  assert.equal(parseHealth('gone'), 'unknown')
})

test('a missing container is reported as missing, not as a Docker failure', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    run: async () => {
      const err = new Error('exit 1')
      err.stderr = 'Error: No such object: x'
      throw err
    },
  })
  assert.equal(await stack.status(), 'missing')
})

test('a dead Docker daemon is distinct from a missing container', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    run: async () => {
      const err = new Error('exit 1')
      err.stderr = 'Cannot connect to the Docker daemon'
      throw err
    },
  })
  assert.equal(await stack.status(), 'docker-unavailable')
})

test('an already healthy stack is not started again', async () => {
  const calls = []
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    run: async (_cmd, args) => {
      calls.push(args.join(' '))
      return { stdout: 'healthy\n' }
    },
  })
  const result = await stack.ensure()
  assert.equal(result.started, false)
  assert.equal(result.seconds, 0)
  assert.equal(calls.length, 1, 'only the inspect ran')
})

test('a stopped stack is started and polled until healthy', async () => {
  const calls = []
  const health = ['missing', 'starting', 'starting', 'healthy']
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    sleep: async () => {},
    run: async (_cmd, args) => {
      calls.push(args.join(' '))
      if (args[0] === 'compose') return { stdout: '' }
      const next = health.shift() ?? 'healthy'
      if (next === 'missing') {
        const err = new Error('exit 1')
        err.stderr = 'Error: No such object: x'
        throw err
      }
      return { stdout: next }
    },
  })

  const phases = []
  const result = await stack.ensure({ onStatus: (s) => phases.push(s.phase) })

  assert.equal(result.status, 'healthy')
  assert.equal(result.started, true)
  assert.ok(calls.some((c) => c.startsWith('compose -f compose.yml up -d')), 'compose up was run')
  assert.ok(phases.includes('starting'), 'the UI was told it was starting')
})

test('a stack that never gets healthy times out with a message', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    intervalMs: 1,
    timeoutMs: 5,
    sleep: async () => new Promise((r) => setTimeout(r, 2)),
    run: async (_cmd, args) => {
      if (args[0] === 'compose') return { stdout: '' }
      return { stdout: 'starting\n' }
    },
  })
  const result = await stack.ensure()
  assert.equal(result.status, 'timeout')
  assert.match(result.error, /did not become healthy/)
})

test('a failed compose up surfaces stderr instead of hanging', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    run: async (_cmd, args) => {
      if (args[0] === 'compose') {
        const err = new Error('exit 1')
        err.stderr = 'no such file: compose.yml'
        throw err
      }
      const err = new Error('exit 1')
      err.stderr = 'Error: No such object: x'
      throw err
    },
  })
  const result = await stack.ensure()
  assert.equal(result.status, 'failed')
  assert.match(result.error, /compose\.yml/)
})

test('describeStatus never returns an empty message', () => {
  for (const status of ['healthy', 'starting', 'unhealthy', 'missing', 'docker-unavailable', 'unknown']) {
    assert.ok(describeStatus(status).length > 0, status)
  }
})
