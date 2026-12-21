const test = require('node:test')
const assert = require('node:assert/strict')

const {
  checkDocker,
  classifyDockerCommandError,
  findDockerExecutable,
  RECOMMENDED_DOCKER_MEMORY_BYTES,
} = require('./setup')

function ok(stdout = '') {
  return Promise.resolve({ stdout, stderr: '' })
}

function fail(message, extra = {}) {
  const err = new Error(message)
  Object.assign(err, extra)
  return Promise.reject(err)
}

function runner(overrides = {}) {
  const calls = []
  const run = async (cmd, args) => {
    const key = `${cmd} ${args.join(' ')}`
    calls.push(key)
    const handler = overrides[key]
    if (!handler) throw new Error(`unexpected call: ${key}`)
    return handler()
  }
  return { run, calls }
}

test('a present CLI, compose plugin and daemon is ready', async () => {
  const { run } = runner({
    'docker --version': () => ok('Docker version 29.0.0'),
    'docker compose version': () => ok('Docker Compose version v2.30.0'),
    'docker version --format {{.Server.Version}}': () => ok('29.0.0'),
    'docker info --format {{.MemTotal}}': () => ok(String(RECOMMENDED_DOCKER_MEMORY_BYTES)),
  })
  const result = await checkDocker({ run })
  assert.equal(result.ok, true)
  assert.equal(result.state, 'docker-ready')
  assert.equal(result.memoryWarning, '')
})

test('low Docker memory is a warning, not a failure', async () => {
  const { run } = runner({
    'docker --version': () => ok('Docker version 29.0.0'),
    'docker compose version': () => ok('Docker Compose version v2.30.0'),
    'docker version --format {{.Server.Version}}': () => ok('29.0.0'),
    'docker info --format {{.MemTotal}}': () => ok(String(4 * 1024 * 1024 * 1024)),
  })
  const result = await checkDocker({ run })
  assert.equal(result.ok, true)
  assert.match(result.memoryWarning, /4\.0 GB/)
  assert.match(result.memoryWarning, /8 GB/)
})

test('a missing docker CLI is not installed, not merely stopped', async () => {
  const { run } = runner({
    'docker --version': () => fail('spawn docker ENOENT', { code: 'ENOENT' }),
  })
  const result = await checkDocker({ run })
  assert.equal(result.ok, false)
  assert.equal(result.state, 'docker-missing')
  assert.match(result.message, /not installed/)
})

test('a stopped daemon is installed-but-not-running', async () => {
  const { run } = runner({
    'docker --version': () => ok('Docker version 29.0.0'),
    'docker compose version': () => ok('Docker Compose version v2.30.0'),
    'docker version --format {{.Server.Version}}': () =>
      fail('Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?', {
        stderr: 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?',
      }),
  })
  const result = await checkDocker({ run })
  assert.equal(result.ok, false)
  assert.equal(result.state, 'docker-stopped')
  assert.match(result.message, /installed but is not running/)
})

test('a permission error is called out separately', async () => {
  const { run } = runner({
    'docker --version': () => ok('Docker version 29.0.0'),
    'docker compose version': () => ok('Docker Compose version v2.30.0'),
    'docker version --format {{.Server.Version}}': () =>
      fail('permission denied while trying to connect to the Docker daemon socket', {
        stderr: 'permission denied while trying to connect to the Docker daemon socket',
      }),
  })
  const result = await checkDocker({ run })
  assert.equal(result.state, 'docker-permission')
  assert.match(result.message, /docker group/)
})

test('a missing compose plugin is its own state', async () => {
  const { run } = runner({
    'docker --version': () => ok('Docker version 29.0.0'),
    'docker compose version': () => fail("docker: 'compose' is not a docker command.", {
      stderr: "docker: 'compose' is not a docker command.",
    }),
  })
  const result = await checkDocker({ run })
  assert.equal(result.ok, false)
  assert.equal(result.state, 'compose-missing')
  assert.match(result.message, /Compose/)
})

test('classification survives the error shapes docker CLI produces', () => {
  assert.equal(classifyDockerCommandError({ code: 'ENOENT' }), 'docker-missing')
  assert.equal(classifyDockerCommandError(new Error('unexpected end of JSON input')), 'docker-error')
})


test('findDockerExecutable falls back to Docker Desktop when PATH is minimal', () => {
  const found = findDockerExecutable({
    env: { PATH: '/usr/bin:/bin:/usr/sbin:/sbin' },
    platform: 'darwin',
    isExecutable: (p) => p === '/Applications/Docker.app/Contents/Resources/bin/docker',
  })
  assert.equal(found, '/Applications/Docker.app/Contents/Resources/bin/docker')
})

test('findDockerExecutable prefers a docker already on PATH', () => {
  const found = findDockerExecutable({
    env: { PATH: '/custom/bin:/usr/bin' },
    platform: 'darwin',
    candidates: ['/Applications/Docker.app/Contents/Resources/bin/docker'],
    isExecutable: (p) => p === '/custom/bin/docker' || p.endsWith('Docker.app/Contents/Resources/bin/docker'),
  })
  assert.equal(found, '/custom/bin/docker')
})

test('findDockerExecutable parses a Windows PATH with the target platform delimiter', () => {
  const found = findDockerExecutable({
    env: { PATH: 'C:\\custom\\bin;C:\\Windows\\System32' },
    platform: 'win32',
    candidates: ['C:\\Program Files\\Docker\\Docker\\resources\\bin\\docker.exe'],
    isExecutable: (p) => p === 'C:\\custom\\bin\\docker.exe',
  })
  assert.equal(found, 'C:\\custom\\bin\\docker.exe')
})

test('findDockerExecutable returns null when nothing is executable', () => {
  assert.equal(
    findDockerExecutable({
      env: { PATH: '/usr/bin' },
      platform: 'linux',
      candidates: ['/usr/bin/docker'],
      isExecutable: () => false,
    }),
    null
  )
})

test('checkDocker runs the resolved docker command, not bare docker', async () => {
  const overrides = {
    '/usr/local/bin/docker --version': () => ok('Docker version 29.0.0'),
    '/usr/local/bin/docker compose version': () => ok('Docker Compose version v2.30.0'),
    '/usr/local/bin/docker version --format {{.Server.Version}}': () => ok('29.0.0'),
    '/usr/local/bin/docker info --format {{.MemTotal}}': () => ok(String(RECOMMENDED_DOCKER_MEMORY_BYTES)),
  }
  const { run } = runner(overrides)
  const result = await checkDocker({ run, docker: '/usr/local/bin/docker' })
  assert.equal(result.state, 'docker-ready')
})
