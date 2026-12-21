// First-run readiness checks for the desktop shell.
//
// The shell itself never installs Docker or Ollama. What it can do is tell the
// user *which* prerequisite is missing, in a state they can act on, and re-check
// when they press the button. The Docker distinction matters: a user who has
// Docker Desktop but has not started it should not be told "No Docker yet?".

const fs = require('node:fs')
const path = require('node:path')
const { execFile } = require('node:child_process')
const { promisify } = require('node:util')

const runFile = promisify(execFile)

/** The README's working figure for Docker Desktop on a 48 GB reference host. */
const RECOMMENDED_DOCKER_MEMORY_BYTES = 8 * 1024 * 1024 * 1024


/**
 * Locate the Docker CLI for a GUI-launched Electron app.
 *
 * A Finder/Start-menu launch inherits a minimal PATH (`/usr/bin:/bin:/usr/sbin:/sbin`
 * on macOS), so `spawn('docker')` fails with ENOENT even though Docker Desktop is
 * installed and `docker` works in a terminal — `/usr/local/bin` and
 * `/opt/homebrew/bin` are not on that PATH. Search PATH first, then the
 * well-known install locations (including Docker Desktop's bundled CLI), and
 * re-resolve on every check so installing Docker while the app is open works.
 */
function defaultDockerCandidates(platform = process.platform) {
  if (platform === 'darwin') {
    return [
      '/usr/local/bin/docker',
      '/opt/homebrew/bin/docker',
      '/Applications/Docker.app/Contents/Resources/bin/docker',
    ]
  }
  if (platform === 'win32') {
    return [
      'C:\\Program Files\\Docker\\Docker\\resources\\bin\\docker.exe',
      'C:\\ProgramData\\DockerDesktop\\version-bin\\docker.exe',
    ]
  }
  return ['/usr/bin/docker', '/usr/local/bin/docker', '/snap/bin/docker']
}

function isExecutableFile(candidate) {
  try {
    fs.accessSync(candidate, fs.constants.X_OK)
    return fs.statSync(candidate).isFile()
  } catch {
    return false
  }
}

function findDockerExecutable({
  env = process.env,
  platform = process.platform,
  candidates = null,
  isExecutable = isExecutableFile,
} = {}) {
  const name = platform === 'win32' ? 'docker.exe' : 'docker'
  // Use the target platform's path rules, not the host's. The parameter is
  // exercised from tests on every CI runner (a darwin case runs on Windows).
  const pathImpl = platform === 'win32' ? path.win32 : path.posix
  const searched = []
  for (const dir of String(env.PATH || '').split(pathImpl.delimiter)) {
    if (dir) searched.push(pathImpl.join(dir, name))
  }
  searched.push(...(candidates || defaultDockerCandidates(platform)))
  const seen = new Set()
  for (const candidate of searched) {
    if (seen.has(candidate)) continue
    seen.add(candidate)
    if (isExecutable(candidate)) return candidate
  }
  return null
}

function errorText(err) {
  if (!err) return ''
  return String(
    [err.stderr, err.stdout, err.message, err]
      .filter(Boolean)
      .join('\n')
      .trim()
  )
}

function isMissingCommand(err) {
  return err?.code === 'ENOENT' || /ENOENT|not found/i.test(errorText(err))
}

/**
 * Classify why a Docker command failed into one of the states the setup page
 * renders. Exported so the classification is tested without a Docker daemon.
 */
function classifyDockerCommandError(err) {
  const text = errorText(err).toLowerCase()
  if (isMissingCommand(err) || /no such file or directory.*docker/.test(text)) {
    return 'docker-missing'
  }
  if (/permission denied|operation not permitted/.test(text)) {
    return 'docker-permission'
  }
  if (
    /cannot connect|is the docker daemon running|connection refused|daemon is not running|docker\.sock|error during connect|pipe\/docker|dockerdesktop|the system cannot find the file specified/.test(
      text
    )
  ) {
    return 'docker-stopped'
  }
  return 'docker-error'
}

/**
 * Check the Docker CLI, the Compose plugin and the daemon.
 *
 * `docker version` is the daemon probe: it fails with a clear "cannot connect"
 * message when Docker Desktop is stopped, whereas `docker --version` succeeds
 * without a daemon. That is what lets the setup page say "installed but not
 * running" instead of "not installed".
 */
async function checkDocker({ run = runFile, docker = 'docker' } = {}) {
  let version = ''
  try {
    const { stdout } = await run(docker, ['--version'])
    version = String(stdout || '').trim()
  } catch (err) {
    const state = isMissingCommand(err) ? 'docker-missing' : classifyDockerCommandError(err)
    return {
      ok: false,
      state,
      message:
        state === 'docker-missing'
          ? 'Docker is not installed (the docker command was not found).'
          : `Docker could not be queried: ${errorText(err)}`,
      error: errorText(err),
      version: '',
      composeVersion: '',
      memBytes: null,
      memoryWarning: '',
    }
  }

  let composeVersion = ''
  try {
    const { stdout } = await run(docker, ['compose', 'version'])
    composeVersion = String(stdout || '').trim()
  } catch (err) {
    return {
      ok: false,
      state: 'compose-missing',
      message:
        'Docker Compose is not available. Docker Desktop includes it; on Linux install the docker-compose-plugin package.',
      error: errorText(err),
      version,
      composeVersion: '',
      memBytes: null,
      memoryWarning: '',
    }
  }

  let serverVersion = ''
  try {
    const { stdout } = await run(docker, ['version', '--format', '{{.Server.Version}}'])
    serverVersion = String(stdout || '').trim()
  } catch (err) {
    const state = classifyDockerCommandError(err)
    const message =
      state === 'docker-permission'
        ? 'Your user cannot reach the Docker daemon. Add your user to the docker group (Linux) or check Docker Desktop\u2019s socket permissions.'
        : state === 'docker-stopped'
          ? 'Docker is installed but is not running. Start Docker Desktop (or the Docker daemon) and press Check again.'
          : `Docker is installed but the daemon did not answer: ${errorText(err)}`
    return {
      ok: false,
      state,
      message,
      error: errorText(err),
      version,
      composeVersion,
      memBytes: null,
      memoryWarning: '',
    }
  }

  let memBytes = null
  try {
    const { stdout } = await run(docker, ['info', '--format', '{{.MemTotal}}'])
    const parsed = Number(String(stdout || '').trim())
    if (Number.isFinite(parsed) && parsed > 0) memBytes = parsed
  } catch {
    // Memory is advisory: an older CLI or a non-standard format must not fail
    // the readiness check.
  }

  let memoryWarning = ''
  if (memBytes !== null && memBytes < RECOMMENDED_DOCKER_MEMORY_BYTES) {
    const gb = (memBytes / (1024 * 1024 * 1024)).toFixed(1)
    memoryWarning =
      `Docker has ${gb} GB of memory. The README recommends 8 GB (Settings → Resources → Memory) so models are not starved.`
  }

  return {
    ok: true,
    state: 'docker-ready',
    message: 'Docker is ready.',
    error: '',
    version,
    composeVersion,
    serverVersion,
    memBytes,
    memoryWarning,
  }
}

module.exports = {
  checkDocker,
  classifyDockerCommandError,
  errorText,
  isMissingCommand,
  findDockerExecutable,
  defaultDockerCandidates,
  RECOMMENDED_DOCKER_MEMORY_BYTES,
}
