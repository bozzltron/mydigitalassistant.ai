const test = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')

const { createUpdater, summarise, shouldAnnounceOnLaunch } = require('./updates')

function fakeUpdater() {
  const emitter = new EventEmitter()
  emitter.autoDownload = true
  emitter.autoInstallOnAppQuit = true
  emitter.feedUrls = []
  emitter.checked = 0
  emitter.quitAndInstallCalled = false
  emitter.setFeedURL = (config) => emitter.feedUrls.push(config)
  emitter.checkForUpdates = async () => {
    emitter.checked += 1
    emitter.emit('checking-for-update')
  }
  emitter.downloadUpdate = async () => emitter.emit('download-progress', { percent: 42 })
  emitter.quitAndInstall = () => {
    emitter.quitAndInstallCalled = true
  }
  return emitter
}

function fakeDialog() {
  const boxes = []
  return { boxes, showMessageBox: async (opts) => boxes.push(opts) }
}

test('with no feed the app never asks the updater anything', async () => {
  const autoUpdater = fakeUpdater()
  const updater = createUpdater({ autoUpdater, feedUrl: '', dialog: fakeDialog() })

  await updater.check()
  assert.equal(autoUpdater.checked, 0, 'no check without a feed')
  assert.equal(updater.state.phase, 'unconfigured')
})

test('an interactive check with no feed explains how to configure it', async () => {
  const dialog = fakeDialog()
  const updater = createUpdater({ autoUpdater: fakeUpdater(), feedUrl: '', dialog })
  await updater.check({ interactive: true })
  assert.equal(dialog.boxes.length, 1)
  assert.match(dialog.boxes[0].detail, /UPDATE_FEED_URL/)
})

test('a configured feed disables auto-download and points at the generic provider', () => {
  const autoUpdater = fakeUpdater()
  createUpdater({ autoUpdater, feedUrl: 'https://example.test/updates/', dialog: fakeDialog() })
  assert.equal(autoUpdater.autoDownload, false, 'the user sees the version before a download')
  assert.equal(autoUpdater.autoInstallOnAppQuit, false)
  assert.deepEqual(autoUpdater.feedUrls, [
    { provider: 'generic', url: 'https://example.test/updates/' },
  ])
})

test('the launch check announces only when an update exists', async () => {
  const autoUpdater = fakeUpdater()
  const updater = createUpdater({ autoUpdater, feedUrl: 'https://example.test/updates/', dialog: fakeDialog() })

  autoUpdater.checkForUpdates = async () => autoUpdater.emit('update-not-available', { version: '0.1.0' })
  await updater.check()
  assert.equal(shouldAnnounceOnLaunch(updater.state), false)

  autoUpdater.checkForUpdates = async () => autoUpdater.emit('update-available', { version: '0.2.0' })
  await updater.check()
  assert.equal(shouldAnnounceOnLaunch(updater.state), true)
  assert.equal(updater.state.version, '0.2.0')
})

test('download only runs from the available phase, and reaches downloaded', async () => {
  const autoUpdater = fakeUpdater()
  const updater = createUpdater({ autoUpdater, feedUrl: 'https://example.test/updates/', dialog: fakeDialog() })

  await updater.download()
  assert.equal(updater.state.phase, 'idle', 'nothing to download yet')

  autoUpdater.checkForUpdates = async () => autoUpdater.emit('update-available', { version: '0.2.0' })
  await updater.check()
  await updater.download()
  assert.equal(updater.state.phase, 'downloading')

  autoUpdater.emit('update-downloaded', { version: '0.2.0', downloadedFile: '/tmp/x.dmg' })
  assert.equal(updater.state.phase, 'downloaded')
})

test('install asks the updater to restart, and reports when it cannot', async () => {
  const autoUpdater = fakeUpdater()
  const updater = createUpdater({ autoUpdater, feedUrl: 'https://example.test/updates/', dialog: fakeDialog() })

  autoUpdater.checkForUpdates = async () => autoUpdater.emit('update-available', { version: '0.2.0' })
  await updater.check()
  autoUpdater.emit('update-downloaded', { version: '0.2.0', downloadedFile: '/tmp/x.dmg' })

  await updater.install()
  assert.equal(autoUpdater.quitAndInstallCalled, true)

  const failing = fakeUpdater()
  failing.quitAndInstall = () => {
    throw new Error('code signature invalid')
  }
  const shown = []
  const updater2 = createUpdater({
    autoUpdater: failing,
    feedUrl: 'https://example.test/updates/',
    dialog: fakeDialog(),
    shell: { showItemInFolder: (p) => shown.push(p) },
  })
  failing.checkForUpdates = async () => failing.emit('update-available', { version: '0.2.0' })
  await updater2.check()
  failing.emit('update-downloaded', { version: '0.2.0', downloadedFile: '/tmp/x.dmg' })
  await updater2.install()

  assert.equal(updater2.state.phase, 'error')
  assert.match(updater2.state.error, /Could not install automatically/)
  assert.deepEqual(shown, ['/tmp/x.dmg'], 'the download is revealed so it can be installed by hand')
})

test('summarise covers every phase', () => {
  const phases = [
    'unconfigured', 'idle', 'checking', 'current', 'available', 'downloading', 'downloaded', 'error',
  ]
  for (const phase of phases) {
    const text = summarise({ phase, version: '1.2.3', percent: 50, error: 'x' })
    assert.ok(text.length > 0, phase)
  }
})
