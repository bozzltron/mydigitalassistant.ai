// Docker lifecycle for the desktop shell.
//
// The backend is a Compose project. The shell reads Docker's own healthcheck
// rather than polling the app URL: no TLS, no auth, and "starting" is a real
// state to show instead of a timeout.

const { execFile } = require('node:child_process')
const { promisify } = require('node:util')

const runFile = promisify(execFile)

/** Docker reports `healthy`, `unhealthy`, `starting`, or nothing at all. */
function parseHealth(stdout) {
  const value = String(stdout || '').trim()
  if (value === 'healthy' || value === 'unhealthy' || value === 'starting') return value
  return 'unknown'
}

function describeStatus(status) {
  switch (status) {
    case 'healthy':
      return 'Backend is running.'
    case 'starting':
      return 'Backend is starting…'
    case 'unhealthy':
      return 'The backend is running but unhealthy. Check `docker logs`.'
    case 'missing':
      return 'The backend container does not exist yet.'
    default:
      return 'Docker did not report a health status.'
  }
}

function createStack({
  container,
  composeFile,
  cwd,
  run = runFile,
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  timeoutMs = 120_000,
  intervalMs = 1000,
} = {}) {
  async function status() {
    try {
      const { stdout } = await run('docker', [
        'inspect',
        '--format',
        '{{.State.Health.Status}}',
        container,
      ])
      return parseHealth(stdout)
    } catch (err) {
      // A missing container and a missing Docker daemon both land here; the
      // message differs, and the caller decides what to show.
      const text = String(err.stderr || err.message || '')
      if (/No such (object|container)/i.test(text)) return 'missing'
      return 'docker-unavailable'
    }
  }

  /**
   * Bring the stack up if it is not already healthy.
   *
   * Returns `{ status, started, seconds, error }`. `started` is false when it
   * was already healthy, so the UI can skip the splash.
   */
  async function ensure({ onStatus = () => {}, timeout = timeoutMs } = {}) {
    const before = await status()
    if (before === 'healthy') return { status: before, started: false, seconds: 0 }
    if (before === 'docker-unavailable') {
      return { status: before, started: false, seconds: 0, error: 'Docker is not running.' }
    }

    const startedAt = Date.now()
    onStatus({ phase: 'starting', message: describeStatus(before) })

    try {
      await run('docker', ['compose', '-f', composeFile, 'up', '-d'], { cwd })
    } catch (err) {
      return {
        status: 'failed',
        started: true,
        seconds: (Date.now() - startedAt) / 1000,
        error: String(err.stderr || err.message || 'docker compose failed').trim(),
      }
    }

    while (Date.now() - startedAt < timeout) {
      const now = await status()
      if (now === 'healthy') {
        return { status: now, started: true, seconds: (Date.now() - startedAt) / 1000 }
      }
      onStatus({ phase: 'starting', message: describeStatus(now) })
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
      await run('docker', ['compose', '-f', composeFile, 'stop'], { cwd })
      return { stopped: true }
    } catch (err) {
      return { stopped: false, error: String(err.stderr || err.message || '').trim() }
    }
  }

  return { status, ensure, stop, describe: describeStatus }
}

module.exports = { createStack, parseHealth, describeStatus }
