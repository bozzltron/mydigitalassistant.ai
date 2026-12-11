// Update path for the desktop shell.
//
// Two rules from the project: nothing phones home unless the owner configured a
// feed, and the user sees the version before anything is downloaded. The feed is
// a static directory we host (`latest-mac.yml` + artifacts from electron-builder);
// with `UPDATE_FEED_URL` unset the app makes no update request at all.

const PHASES = ['unconfigured', 'idle', 'checking', 'current', 'available', 'downloading', 'downloaded', 'error']

function summarise(state) {
  const version = state.version ? ` ${state.version}` : ''
  switch (state.phase) {
    case 'unconfigured':
      return 'Updates are not configured for this build.'
    case 'idle':
      return 'Ready to check for updates.'
    case 'checking':
      return 'Checking for updates…'
    case 'current':
      return `You are on the latest version${version}.`
    case 'available':
      return `Version${version} is available.`
    case 'downloading':
      return `Downloading version${version}… ${Math.round(state.percent || 0)}%`
    case 'downloaded':
      return `Version${version} is downloaded and ready to install.`
    case 'error':
      return `Update check failed: ${state.error || 'unknown error'}`
    default:
      return 'Unknown update state.'
  }
}

/** Whether a launch-time check should say anything at all. */
function shouldAnnounceOnLaunch(state) {
  return state.phase === 'available'
}

function createUpdater({ autoUpdater, feedUrl, dialog, shell, onState = () => {}, log = () => {} }) {
  let state = { phase: feedUrl ? 'idle' : 'unconfigured' }

  const set = (next) => {
    state = { ...state, ...next }
    log(`update: ${state.phase}${state.version ? ` ${state.version}` : ''}`)
    onState(state)
  }

  if (feedUrl) {
    autoUpdater.autoDownload = false
    autoUpdater.autoInstallOnAppQuit = false
    autoUpdater.setFeedURL({ provider: 'generic', url: feedUrl })
  }

  autoUpdater.on('checking-for-update', () => set({ phase: 'checking', error: null }))
  autoUpdater.on('update-available', (info) => set({ phase: 'available', version: info?.version }))
  autoUpdater.on('update-not-available', (info) => set({ phase: 'current', version: info?.version }))
  autoUpdater.on('download-progress', (progress) =>
    set({ phase: 'downloading', percent: progress?.percent })
  )
  autoUpdater.on('update-downloaded', (info) =>
    set({ phase: 'downloaded', version: info?.version, file: info?.downloadedFile })
  )
  autoUpdater.on('error', (err) => set({ phase: 'error', error: String(err?.message || err) }))

  async function check({ interactive = false } = {}) {
    if (!feedUrl) {
      if (interactive) {
        await dialog.showMessageBox({
          type: 'info',
          title: 'Updates are not configured',
          message: 'This build has no update feed.',
          detail:
            'Set UPDATE_FEED_URL to a directory you host (the one with latest-mac.yml). ' +
            'With it unset the app never checks for updates.',
        })
      }
      return state
    }

    try {
      await autoUpdater.checkForUpdates()
    } catch (err) {
      set({ phase: 'error', error: String(err?.message || err) })
    }

    if (interactive && state.phase === 'current') {
      await dialog.showMessageBox({
        type: 'info',
        title: 'No updates',
        message: summarise(state),
      })
    }
    return state
  }

  async function download() {
    if (state.phase !== 'available') return state
    try {
      await autoUpdater.downloadUpdate()
    } catch (err) {
      set({ phase: 'error', error: String(err?.message || err) })
    }
    return state
  }

  async function install() {
    if (state.phase !== 'downloaded') return state
    try {
      // Signed builds restart straight into the new version.
      autoUpdater.quitAndInstall()
    } catch (err) {
      // Unsigned macOS cannot install silently: show the download so the user
      // can drag it to Applications. Documented in docs/DESKTOP.md.
      set({ phase: 'error', error: `Could not install automatically: ${err?.message || err}` })
      if (state.file && shell) shell.showItemInFolder(state.file)
    }
    return state
  }

  return { check, download, install, get state() { return state }, phases: PHASES }
}

module.exports = { createUpdater, summarise, shouldAnnounceOnLaunch, PHASES }
