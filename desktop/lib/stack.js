// Docker lifecycle for the desktop shell.
//
// Two rules from what the container-manager apps do:
//
//   - read the engine through its API (`dockerode`), not by parsing CLI text;
//   - name the backend's states in one table, so the UI, the tray and the error
//     page cannot each invent their own wording.
//
// `docker compose up` still goes through the CLI: Compose is a CLI concept, and
// re-implementing it is how a shell grows a second, worse Compose.

const { execFile } = require('node:child_process')
const { promisify } = require('node:util')
const Docker = require('dockerode')

const runFile = promisify(execFile)

/** Docker reports `healthy`, `unhealthy`, `starting`, or nothing at all. */
function parseHealth(value) {
  const text = String(value || '').trim()
  if (text === 'healthy' || text === 'unhealthy' || text === 'starting') return text
  return 'unknown'
}

/**
 * The backend states, in one place.
 *
 * `retryable` means the UI should offer "Check again"; `actionable` means the
 * user has something to do (start Docker, fix the container).
 */
const STATES = {
  healthy: {
    message: 'Backend is running.',
    retryable: false,
    actionable: false,
  },
  starting: {
    message: 'Backend is starting…',
    retryable: true,
    actionable: false,
  },
  unhealthy: {
    message: 'The backend is running but unhealthy. Check its logs.',
    retryable: true,
    actionable: true,
  },
  missing: {
    message: 'The backend container has not been created yet.',
    retryable: true,
    actionable: true,
  },
  'docker-unavailable': {
    message: 'Docker is not running, or this user cannot reach it.',
    retryable: true,
    actionable: true,
  },
  failed: {
    message: 'The backend could not be started.',
    retryable: true,
    actionable: true,
  },
  timeout: {
    message: 'The backend did not become healthy in time.',
    retryable: true,
    actionable: true,
  },
  unknown: {
    message: 'Docker did not report a health status.',
    retryable: true,
    actionable: true,
  },
}

function describe(state) {
  return (STATES[state] || STATES.unknown).message
}

function isRetryable(state) {
  return (STATES[state] || STATES.unknown).retryable
}

const TAIL_LINES = 40

function createStack({
  container,
  composeFile,
  cwd,
  dockerBin = 'docker',
  docker = new Docker(),
  run = runFile,
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  timeoutMs = 120_000,
  intervalMs = 1000,
} = {}) {
  // The last lines of Docker's own output, so a failed pull explains itself
  // without a terminal. Bounded: this is a UI hint, not a log store.
  let tail = []

  function remember(text) {
    const lines = String(text || '')
      .split('\n')
      .map((line) => line.trimEnd())
      .filter(Boolean)
    tail = [...tail, ...lines].slice(-TAIL_LINES)
  }

  async function status() {
    try {
      const info = await docker.getContainer(container).inspect()
      return parseHealth(info?.State?.Health?.Status)
    } catch (err) {
      if (err?.statusCode === 404) return 'missing'
      const text = String(err?.message || err)
      if (/ENOENT|ECONNREFUSED|socket hang up|permission denied/i.test(text)) {
        return 'docker-unavailable'
      }
      return 'unknown'
    }
  }

  /**
   * Bring the stack up if it is not already healthy.
   *
   * Returns `{ status, started, seconds, error }`; `started` is false when it was
   * already healthy, so the splash can be skipped.
   */
  async function ensure({ onStatus = () => {}, timeout = timeoutMs } = {}) {
    const before = await status()
    if (before === 'healthy') return { status: before, started: false, seconds: 0 }

    if (before === 'docker-unavailable') {
      return { status: before, started: false, seconds: 0, error: describe(before) }
    }

    const startedAt = Date.now()
    // This is the first run's slow step: pulling the 1.81 GB image. It is a
    // download, not a health failure, so its duration must not consume the
    // health timeout below — a slow pull used to report `timeout` after the
    // pull had succeeded.
    onStatus({ phase: 'starting', message: 'Starting the backend container…' })

    try {
      const { stdout, stderr } = await run(dockerBin, ['compose', '-f', composeFile, 'up', '-d'], {
        cwd,
      })
      remember(`${stdout || ''}${stderr || ''}`)
    } catch (err) {
      remember(`${err?.stdout || ''}${err?.stderr || err?.message || ''}`)
      return {
        status: 'failed',
        started: true,
        seconds: (Date.now() - startedAt) / 1000,
        error: String(err?.stderr || err?.message || 'docker compose failed').trim(),
      }
    }

    const pollStartedAt = Date.now()
    while (Date.now() - pollStartedAt < timeout) {
      const now = await status()
      if (now === 'healthy') {
        return { status: now, started: true, seconds: (Date.now() - startedAt) / 1000 }
      }
      onStatus({ phase: 'starting', message: describe(now) })
      await sleep(intervalMs)
    }

    return {
      status: 'timeout',
      started: true,
      seconds: (Date.now() - startedAt) / 1000,
      error: `The backend did not become healthy within ${Math.round(timeout / 1000)}s.`,
    }
  }

  async function stop() {
    try {
      const { stdout, stderr } = await run(dockerBin, ['compose', '-f', composeFile, 'stop'], {
        cwd,
      })
      remember(`${stdout || ''}${stderr || ''}`)
      return { stopped: true }
    } catch (err) {
      remember(`${err?.stderr || err?.message || ''}`)
      return { stopped: false, error: String(err?.stderr || err?.message || '').trim() }
    }
  }

  return {
    status,
    ensure,
    stop,
    describe,
    isRetryable,
    get output() {
      return tail.join('\n')
    },
  }
}

module.exports = { createStack, parseHealth, describe, isRetryable, STATES }
