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
  for (const rawLine of String(text || '').split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line || line.startsWith('#')) continue
    const normalized = line.startsWith('export ') ? line.slice(7).trim() : line
    const eq = normalized.indexOf('=')
    if (eq === -1 || normalized.slice(0, eq).trim() !== key) continue
    let value = normalized.slice(eq + 1).trim()
    if (
      value.length >= 2 &&
      ((value.startsWith('"') && value.endsWith('"')) ||
        (value.startsWith("'") && value.endsWith("'")))
    ) {
      value = value.slice(1, -1)
    }
    return value
  }
  return ''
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
  } catch (err) {
    // Only "not there yet" means first run. Any other read error must not be
    // mistaken for an absent file — that would overwrite the user's DB_KEY with
    // an empty one and orphan the existing brain.
    if (err?.code !== 'ENOENT') throw err
    existing = null
  }

  // A supplied DB_KEY only applies when creating the file. Once `.env` exists it
  // is the user's file and its DB_KEY is the one the stack will use.
  const effectiveKey = existing !== null ? readValue(existing, 'DB_KEY') : dbKey
  const brainPresent = await volumeExists(brainVolume)
  const needsKey = Boolean(brainPresent && !effectiveKey)

  if (existing === null) {
    // Write the file even when `needsKey` is true: the message tells the user to
    // edit this path, so it must exist. Starting is still refused until the key
    // is in it — the caller checks `needsKey` before running compose.
    const secret = generateSecret()
    await fs.writeFile(
      envPath,
      envText({ searxngSecret: secret, dbKey: effectiveKey, tz }),
      { mode: 0o600 }
    )
  }

  // A key already present in an existing `.env` is honoured on the retry; an
  // existing file with an empty DB_KEY and a brain volume is still refused.
  return { composeFile, cwd, created: existing === null, needsKey }
}

module.exports = { provisionStack, generateSecret, envText, readValue, STACK_FILES, BRAIN_VOLUME }
