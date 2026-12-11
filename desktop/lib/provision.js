// First-run provisioning of the backend stack.
//
// An installed app has no checkout, so it carries the stack (compose file,
// Caddyfile, SearXNG config) inside its resources and writes a copy into the
// user's data directory on first run. Two rules make that safe:
//
//   - the .env is never overwritten: it holds DB_KEY, and replacing it makes an
//     existing brain unreadable;
//   - if a brain volume already exists and no key is available, this refuses to
//     start rather than creating a second, empty brain next to the real one.

const fs = require('node:fs/promises')
const path = require('node:path')
const crypto = require('node:crypto')

/** Code files, not user data: refreshed on every start. */
const STACK_FILES = [
  'docker-compose.yml',
  'Caddyfile',
  'searxng/settings.yml',
  'searxng/limiter.toml',
  '.env.example',
]

const BRAIN_VOLUME = 'mydigitalassistantai_assistant-data'

function generateSecret(bytes = 32) {
  return crypto.randomBytes(bytes).toString('base64')
}

function readValue(text, key) {
  const line = String(text || '')
    .split('\n')
    .find((row) => row.startsWith(`${key}=`))
  return line ? line.slice(key.length + 1).trim() : ''
}

function envText({ searxngSecret, dbKey, tz }) {
  return [
    '# Written by the desktop app on first run. Edit it, then File → Reload.',
    '#',
    '# DB_KEY encrypts the brain at rest. Leave it empty for a new install, or set',
    '# it to the value the brain was created with — changing it makes an existing',
    '# brain unreadable.',
    `DB_KEY=${dbKey || ''}`,
    `TZ=${tz || ''}`,
    `SEARXNG_SECRET=${searxngSecret}`,
    '',
  ].join('\n')
}

/**
 * Copy the bundled stack into `targetDir` and create a `.env` if there is none.
 *
 * `volumeExists(name)` is injected so the decision is testable without Docker.
 * Returns `{ composeFile, cwd, created, needsKey }`. `needsKey` means a brain is
 * already there but no key was found — the caller must refuse to start.
 */
async function provisionStack({
  sourceDir,
  targetDir,
  volumeExists = async () => false,
  dbKey = process.env.DB_KEY || '',
  tz = process.env.TZ || '',
  brainVolume = BRAIN_VOLUME,
} = {}) {
  await fs.mkdir(path.join(targetDir, 'searxng'), { recursive: true })

  for (const file of STACK_FILES) {
    const from = path.join(sourceDir, file)
    const to = path.join(targetDir, file)
    await fs.copyFile(from, to)
  }

  const envPath = path.join(targetDir, '.env')
  const composeFile = path.join(targetDir, 'docker-compose.yml')
  const cwd = targetDir

  let existing = null
  try {
    existing = await fs.readFile(envPath, 'utf8')
  } catch {
    existing = null
  }

  if (existing !== null) {
    return { composeFile, cwd, created: false, needsKey: false }
  }

  const brainPresent = await volumeExists(brainVolume)
  if (brainPresent && !dbKey) {
    // Refuse: starting without the key would either fail to open the brain or
    // create a second one beside it. The caller explains and offers a retry.
    return { composeFile, cwd, created: false, needsKey: true }
  }

  const secret = readValue(existing, 'SEARXNG_SECRET') || generateSecret()
  await fs.writeFile(envPath, envText({ searxngSecret: secret, dbKey, tz }), { mode: 0o600 })
  return { composeFile, cwd, created: true, needsKey: false }
}

module.exports = { provisionStack, generateSecret, envText, readValue, STACK_FILES, BRAIN_VOLUME }
