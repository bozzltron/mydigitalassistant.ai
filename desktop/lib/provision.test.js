const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')

const { provisionStack, generateSecret, envText, readValue, STACK_FILES } = require('./provision')

async function fixture() {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'mya-provision-'))
  const source = path.join(root, 'stack')
  const target = path.join(root, 'backend')
  await fs.mkdir(path.join(source, 'searxng'), { recursive: true })
  for (const file of STACK_FILES) {
    await fs.writeFile(path.join(source, file), `/* ${file} */\n`)
  }
  return { root, source, target }
}

test('a first run copies the stack and writes a .env with a generated secret', async () => {
  const { source, target } = await fixture()
  const result = await provisionStack({
    sourceDir: source,
    targetDir: target,
    volumeExists: async () => false,
    tz: 'America/Chicago',
  })

  assert.equal(result.created, true)
  assert.equal(result.needsKey, false)
  assert.equal(result.composeFile, path.join(target, 'docker-compose.yml'))

  const env = await fs.readFile(path.join(target, '.env'), 'utf8')
  const secret = readValue(env, 'SEARXNG_SECRET')
  assert.ok(secret.length >= 32, 'a real secret, not a placeholder')
  assert.equal(readValue(env, 'TZ'), 'America/Chicago')
  assert.equal(readValue(env, 'DB_KEY'), '')

  for (const file of ['Caddyfile', 'searxng/settings.yml', 'searxng/limiter.toml']) {
    await fs.access(path.join(target, file))
  }
})

test('an existing .env is never overwritten', async () => {
  const { source, target } = await fixture()
  await fs.mkdir(target, { recursive: true })
  await fs.writeFile(path.join(target, '.env'), 'DB_KEY=abc123\nSEARXNG_SECRET=keep-me\n')

  const result = await provisionStack({ sourceDir: source, targetDir: target, volumeExists: async () => true })

  assert.equal(result.created, false)
  assert.equal(result.needsKey, false)
  const env = await fs.readFile(path.join(target, '.env'), 'utf8')
  assert.match(env, /DB_KEY=abc123/)
  assert.match(env, /SEARXNG_SECRET=keep-me/)
})

test('an existing brain with no key refuses to start, and leaves a .env to edit', async () => {
  const { source, target } = await fixture()
  const result = await provisionStack({
    sourceDir: source,
    targetDir: target,
    volumeExists: async () => true,
    dbKey: '',
  })

  assert.equal(result.needsKey, true)
  // The message tells the user to open this path and set DB_KEY, so it must
  // exist; starting is still refused by the caller until the key is in it.
  assert.equal(result.created, true)
  const env = await fs.readFile(path.join(target, '.env'), 'utf8')
  assert.equal(readValue(env, 'DB_KEY'), '')
})

test('an existing .env with an empty key and a brain still needs the key', async () => {
  const { source, target } = await fixture()
  await fs.mkdir(target, { recursive: true })
  await fs.writeFile(path.join(target, '.env'), 'DB_KEY=\nSEARXNG_SECRET=keep-me\n')

  const result = await provisionStack({ sourceDir: source, targetDir: target, volumeExists: async () => true })
  assert.equal(result.needsKey, true)
  assert.equal(result.created, false)
  const env = await fs.readFile(path.join(target, '.env'), 'utf8')
  assert.match(env, /SEARXNG_SECRET=keep-me/)
})

test('readValue accepts common .env spellings and never returns quoted wrappers', () => {
  assert.equal(readValue('DB_KEY=abc123\n', 'DB_KEY'), 'abc123')
  assert.equal(readValue('  DB_KEY = abc123  \r\n', 'DB_KEY'), 'abc123')
  assert.equal(readValue('export DB_KEY="abc123"\n', 'DB_KEY'), 'abc123')
  assert.equal(readValue("export DB_KEY='abc123'\n", 'DB_KEY'), 'abc123')
  assert.equal(readValue('# DB_KEY=commented\nTZ=UTC\n', 'DB_KEY'), '')
  assert.equal(readValue('OTHER_DB_KEY=abc\n', 'DB_KEY'), '')
})

test('a key added to an existing .env is honoured on the retry', async () => {
  const { source, target } = await fixture()
  await fs.mkdir(target, { recursive: true })
  await fs.writeFile(path.join(target, '.env'), 'DB_KEY=added-by-owner\nSEARXNG_SECRET=keep-me\n')

  const result = await provisionStack({ sourceDir: source, targetDir: target, volumeExists: async () => true })
  assert.equal(result.needsKey, false)
  assert.equal(result.created, false)
})

test('a spaced or quoted DB_KEY in an existing .env is detected', async () => {
  const { source, target } = await fixture()
  await fs.mkdir(target, { recursive: true })
  await fs.writeFile(path.join(target, '.env'), 'DB_KEY = "added-by-owner"\n')

  const result = await provisionStack({ sourceDir: source, targetDir: target, volumeExists: async () => true })
  assert.equal(result.needsKey, false)
})

test('a read error does not overwrite an existing .env', async () => {
  const { source, target } = await fixture()
  await fs.mkdir(path.join(target, '.env'), { recursive: true })

  await assert.rejects(
    provisionStack({ sourceDir: source, targetDir: target, volumeExists: async () => true })
  )
  assert.equal((await fs.stat(path.join(target, '.env'))).isDirectory(), true)
})

test('an existing brain with a supplied key provisions normally', async () => {
  const { source, target } = await fixture()
  const result = await provisionStack({
    sourceDir: source,
    targetDir: target,
    volumeExists: async () => true,
    dbKey: 'from-the-owner',
  })

  assert.equal(result.created, true)
  const env = await fs.readFile(path.join(target, '.env'), 'utf8')
  assert.equal(readValue(env, 'DB_KEY'), 'from-the-owner')
})

test('code files are refreshed on every start, user data is not', async () => {
  const { source, target } = await fixture()
  await provisionStack({ sourceDir: source, targetDir: target, volumeExists: async () => false })

  await fs.writeFile(path.join(source, 'Caddyfile'), 'updated upstream\n')
  await fs.writeFile(path.join(target, '.env'), 'DB_KEY=keep\n')

  await provisionStack({ sourceDir: source, targetDir: target, volumeExists: async () => true })

  assert.equal(await fs.readFile(path.join(target, 'Caddyfile'), 'utf8'), 'updated upstream\n')
  assert.equal(await fs.readFile(path.join(target, '.env'), 'utf8'), 'DB_KEY=keep\n')
})

test('secrets are long and unique per call', () => {
  const a = generateSecret()
  const b = generateSecret()
  assert.ok(a.length >= 32)
  assert.notEqual(a, b)
})

test('envText writes the three keys the stack needs', () => {
  const text = envText({ searxngSecret: 's', dbKey: 'k', tz: 'UTC' })
  assert.match(text, /^DB_KEY=k$/m)
  assert.match(text, /^TZ=UTC$/m)
  assert.match(text, /^SEARXNG_SECRET=s$/m)
})
