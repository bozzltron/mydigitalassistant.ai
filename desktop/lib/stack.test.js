const test = require('node:test')
const assert = require('node:assert/strict')

const { createStack, parseHealth, describe, isRetryable, STATES } = require('./stack')

/** A stand-in for the dockerode client, so the tests never touch a socket. */
function fakeDocker({ health, error } = {}) {
  const calls = []
  return {
    calls,
    getContainer(name) {
      calls.push(name)
      return {
        inspect: async () => {
          if (error) throw error
          return { State: { Health: { Status: health } } }
        },
      }
    },
  }
}

function notFound() {
  const err = new Error('(HTTP code 404) no such container')
  err.statusCode = 404
  return err
}

test('parseHealth only accepts the three real Docker states', () => {
  assert.equal(parseHealth('healthy\n'), 'healthy')
  assert.equal(parseHealth('starting'), 'starting')
  assert.equal(parseHealth('unhealthy'), 'unhealthy')
  assert.equal(parseHealth(''), 'unknown')
  assert.equal(parseHealth('gone'), 'unknown')
})

test('every state has a message and a retry verdict', () => {
  for (const [name, state] of Object.entries(STATES)) {
    assert.ok(state.message.length > 0, name)
    assert.equal(typeof state.retryable, 'boolean', name)
    assert.equal(describe(name), state.message)
    assert.equal(isRetryable(name), state.retryable)
  }
  // An unknown state is described, never empty.
  assert.ok(describe('nonsense').length > 0)
})

test('a missing container reads as missing through the engine API', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    docker: fakeDocker({ error: notFound() }),
  })
  assert.equal(await stack.status(), 'missing')
})

test('an unreachable daemon is distinct from a missing container', async () => {
  const errors = [
    new Error('connect ENOENT /var/run/docker.sock'),
    new Error('connect ECONNREFUSED /var/run/docker.sock'),
    new Error('connect EACCES permission denied'),
  ]
  for (const error of errors) {
    const stack = createStack({
      container: 'x',
      composeFile: 'compose.yml',
      cwd: '.',
      docker: fakeDocker({ error }),
    })
    assert.equal(await stack.status(), 'docker-unavailable')
  }
})

test('an already healthy stack is not started again', async () => {
  const calls = []
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    docker: fakeDocker({ health: 'healthy' }),
    run: async () => {
      calls.push('run')
      return { stdout: '' }
    },
  })
  const result = await stack.ensure()
  assert.equal(result.started, false)
  assert.equal(result.seconds, 0)
  assert.equal(calls.length, 0, 'no compose command was run')
})

test('a stopped stack is started and polled until healthy, with progress reported', async () => {
  const health = ['missing', 'starting', 'starting', 'healthy']
  const seen = []
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    sleep: async () => {},
    docker: {
      getContainer: () => ({
        inspect: async () => {
          const next = health.shift() ?? 'healthy'
          if (next === 'missing') throw notFound()
          return { State: { Health: { Status: next } } }
        },
      }),
    },
    run: async (_cmd, args) => {
      seen.push(args.join(' '))
      return { stdout: 'Container x Started\n' }
    },
  })

  const phases = []
  const result = await stack.ensure({ onStatus: (s) => phases.push(s.phase) })

  assert.equal(result.status, 'healthy')
  assert.equal(result.started, true)
  assert.ok(seen.some((c) => c.startsWith('compose -f compose.yml up -d')), 'compose up was run')
  assert.ok(phases.includes('starting'), 'the UI was told it was starting')
  assert.match(stack.output, /Container x Started/, 'docker output is kept as a tail')
})

test('a stack that never gets healthy times out with a message', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    intervalMs: 1,
    timeoutMs: 5,
    sleep: async () => new Promise((r) => setTimeout(r, 2)),
    docker: fakeDocker({ health: 'starting' }),
    run: async () => ({ stdout: '' }),
  })
  const result = await stack.ensure()
  assert.equal(result.status, 'timeout')
  assert.equal(describe(result.status), STATES.timeout.message)
})

test('a failed compose up surfaces stderr and keeps it in the tail', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    docker: fakeDocker({ error: notFound() }),
    run: async () => {
      const err = new Error('exit 1')
      err.stderr = 'no such file: compose.yml'
      throw err
    },
  })
  const result = await stack.ensure()
  assert.equal(result.status, 'failed')
  assert.match(result.error, /compose\.yml/)
  assert.match(stack.output, /compose\.yml/, 'the failure is visible without a terminal')
})

test('the output tail is bounded', async () => {
  const lines = Array.from({ length: 200 }, (_, i) => `line ${i}`).join('\n')
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    docker: fakeDocker({ health: 'healthy' }),
    run: async () => ({ stdout: lines }),
  })
  await stack.stop()
  const held = stack.output.split('\n')
  assert.equal(held.length, 40)
  assert.match(stack.output, /line 199$/)
})

test('docker being unavailable is reported, not guessed at', async () => {
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    docker: fakeDocker({ error: new Error('connect ENOENT /var/run/docker.sock') }),
    run: async () => assert.fail('compose must not run when Docker is down'),
  })
  const result = await stack.ensure()
  assert.equal(result.status, 'docker-unavailable')
  assert.match(result.error, /Docker is not running/)
})

test('a slow first compose up is not counted against the health timeout', async () => {
  let inspects = 0
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    timeoutMs: 15,
    intervalMs: 1,
    docker: {
      getContainer: () => ({
        inspect: async () => {
          inspects += 1
          if (inspects === 1) throw notFound()
          return { State: { Health: { Status: 'healthy' } } }
        },
      }),
    },
    run: async () => {
      await new Promise((resolve) => setTimeout(resolve, 30))
      return { stdout: 'pulled image\n' }
    },
  })
  const result = await stack.ensure()
  assert.equal(result.status, 'healthy', 'the pull time must not consume the health timeout')
})


test('compose is invoked through the resolved docker binary', async () => {
  const calls = []
  let up = false
  const stack = createStack({
    container: 'x',
    composeFile: 'compose.yml',
    cwd: '.',
    dockerBin: '/custom/docker',
    docker: {
      getContainer: () => ({
        inspect: async () => {
          if (!up) {
            up = true
            throw notFound()
          }
          return { State: { Health: { Status: 'healthy' } } }
        },
      }),
    },
    run: async (cmd, args) => {
      calls.push(`${cmd} ${args.join(' ')}`)
      return { stdout: '' }
    },
  })
  const result = await stack.ensure()
  assert.equal(result.status, 'healthy')
  assert.ok(calls.some((c) => c.startsWith('/custom/docker compose -f compose.yml up -d')))
  await stack.stop()
  assert.ok(calls.some((c) => c.startsWith('/custom/docker compose -f compose.yml stop')))
})
