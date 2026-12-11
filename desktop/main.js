// Desktop shell for the assistant.
//
// The app is a window on the SPA that already exists; this process owns the
// window, the Docker backend's lifecycle and the update check. Nothing about
// the assistant runs here — inference stays in Ollama, the brain stays in the
// container.

const path = require('node:path')
const { app, BrowserWindow, Menu, dialog, shell } = require('electron')
const { autoUpdater } = require('electron-updater')

const { createStack } = require('./lib/stack')
const { createUpdater, summarise, shouldAnnounceOnLaunch } = require('./lib/updates')

const APP_URL = process.env.APP_URL || 'https://localhost:8444/'
const FEED_URL = process.env.UPDATE_FEED_URL || ''
const CONTAINER = process.env.BACKEND_CONTAINER || 'assistant-backend'
const COMPOSE_FILE =
  process.env.COMPOSE_FILE || path.resolve(__dirname, '..', 'docker-compose.prod.yml')
const COMPOSE_CWD = path.dirname(COMPOSE_FILE)

const ASSETS = path.join(__dirname, 'assets')
const stack = createStack({
  container: CONTAINER,
  composeFile: COMPOSE_FILE,
  cwd: COMPOSE_CWD,
})

let mainWindow = null
let updater = null
let booting = false

function log(message) {
  // Deliberately local only: no telemetry, and no log shipping.
  console.log(`[desktop] ${message}`)
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 880,
    minWidth: 900,
    minHeight: 600,
    backgroundColor: '#0f1113',
    show: false,
    title: 'MyDigitalAssistant',
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })

  mainWindow.once('ready-to-show', () => mainWindow.show())
  mainWindow.on('closed', () => {
    mainWindow = null
  })

  // Links the app marks as external open in the real browser; anything local
  // stays in the window.
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?\//.test(url)) return { action: 'allow' }
    void shell.openExternal(url)
    return { action: 'deny' }
  })
}

async function setSplashText(text) {
  if (!mainWindow) return
  const escaped = JSON.stringify(text)
  try {
    await mainWindow.webContents.executeJavaScript(
      `document.getElementById('status').textContent = ${escaped}`
    )
  } catch {
    // The splash may already have been replaced by the app; nothing to update.
  }
}

async function showSplash(text) {
  if (!mainWindow) return
  await mainWindow.loadFile(path.join(ASSETS, 'splash.html'))
  await setSplashText(text)
}

async function showFailure(message) {
  if (!mainWindow) return
  await mainWindow.loadFile(path.join(ASSETS, 'error.html'))
  try {
    await mainWindow.webContents.executeJavaScript(
      `document.getElementById('detail').textContent = ${JSON.stringify(message)}`
    )
  } catch {
    // The page failed to load too; the window is still better than nothing.
  }
}

async function boot() {
  if (booting) return
  booting = true
  try {
    await showSplash('Starting the assistant…')

    const result = await stack.ensure({
      onStatus: ({ message }) => void setSplashText(message),
    })

    if (result.status !== 'healthy') {
      log(`backend not healthy: ${result.status}`)
      await showFailure(
        [
          result.error || stack.describe(result.status),
          '',
          `Container: ${CONTAINER}`,
          `Compose file: ${COMPOSE_FILE}`,
          '',
          'Fix it, then File → Reload.',
        ].join('\n')
      )
      return
    }

    if (result.started) log(`backend started in ${result.seconds.toFixed(1)}s`)
    await mainWindow.loadURL(APP_URL)

    if (FEED_URL) {
      const state = await updater.check()
      if (shouldAnnounceOnLaunch(state)) await promptUpdate(state)
    }
  } catch (err) {
    log(`boot failed: ${err?.message || err}`)
    await showFailure(String(err?.message || err))
  } finally {
    booting = false
  }
}

async function promptUpdate(state) {
  const { response } = await dialog.showMessageBox({
    type: 'info',
    buttons: ['Download', 'Later'],
    defaultId: 0,
    cancelId: 1,
    title: 'Update available',
    message: summarise(state),
    detail: 'The download comes from the update feed you configured.',
  })
  if (response !== 0) return
  const next = await updater.download()
  if (next.phase === 'error') {
    await dialog.showMessageBox({ type: 'error', message: next.error || 'Download failed.' })
  }
}

function onUpdateState(state) {
  if (state.phase === 'downloaded') {
    void dialog
      .showMessageBox({
        type: 'info',
        buttons: ['Restart and install', 'Later'],
        defaultId: 0,
        cancelId: 1,
        title: 'Update ready',
        message: summarise(state),
      })
      .then(({ response }) => {
        if (response === 0) void updater.install()
      })
  }
}

async function stopBackend() {
  const { response } = await dialog.showMessageBox({
    type: 'warning',
    buttons: ['Stop backend', 'Cancel'],
    defaultId: 1,
    cancelId: 1,
    title: 'Stop the backend?',
    message: 'This stops the Docker stack, including the browser path.',
    detail: 'The window will show an error until the backend is started again.',
  })
  if (response !== 0) return
  const result = await stack.stop()
  await dialog.showMessageBox({
    type: result.stopped ? 'info' : 'error',
    message: result.stopped ? 'Backend stopped.' : `Could not stop: ${result.error}`,
  })
}

function buildMenu() {
  const updateItem = {
    label: 'Check for Updates…',
    click: () => {
      if (!updater) return
      void updater.check({ interactive: true }).then((state) => {
        if (state.phase === 'available') void promptUpdate(state)
      })
    },
  }

  const template = [
    ...(process.platform === 'darwin'
      ? [
          {
            label: app.name,
            submenu: [
              { role: 'about' },
              updateItem,
              { type: 'separator' },
              { role: 'services' },
              { type: 'separator' },
              { role: 'hide' },
              { role: 'hideOthers' },
              { role: 'unhide' },
              { type: 'separator' },
              { role: 'quit' },
            ],
          },
        ]
      : []),
    {
      label: 'File',
      submenu: [
        { label: 'Reload', accelerator: 'CmdOrCtrl+R', click: () => void boot() },
        { label: 'Open in Browser', click: () => void shell.openExternal(APP_URL) },
        { type: 'separator' },
        { label: 'Stop Backend…', click: () => void stopBackend() },
        { type: 'separator' },
        process.platform === 'darwin' ? { role: 'close' } : { role: 'quit' },
      ],
    },
    // Copy/paste in the webview needs these roles on macOS.
    { role: 'editMenu' },
    {
      label: 'View',
      submenu: [
        { role: 'resetZoom' },
        { role: 'zoomIn' },
        { role: 'zoomOut' },
        { type: 'separator' },
        { role: 'togglefullscreen' },
        { role: 'toggleDevTools' },
      ],
    },
    {
      label: 'Help',
      submenu: [{ label: 'Open the credits page', click: () => void shell.openExternal(`${APP_URL}credits`) }, updateItem],
    },
  ]

  Menu.setApplicationMenu(Menu.buildFromTemplate(template))
}

// A single window: a second launch focuses the first instead of starting a
// second backend check.
if (!app.requestSingleInstanceLock()) {
  app.quit()
} else {
  app.on('second-instance', () => {
    if (!mainWindow) return
    if (mainWindow.isMinimized()) mainWindow.restore()
    mainWindow.focus()
  })

  // Caddy serves a self-signed certificate for localhost. Trust is scoped to
  // loopback, never disabled globally.
  app.on('certificate-error', (event, _webContents, url, _error, _cert, callback) => {
    const host = (() => {
      try {
        return new URL(url).hostname
      } catch {
        return ''
      }
    })()
    if (host === 'localhost' || host === '127.0.0.1') {
      event.preventDefault()
      callback(true)
    } else {
      callback(false)
    }
  })

  app.whenReady().then(async () => {
    updater = createUpdater({
      autoUpdater,
      feedUrl: FEED_URL,
      dialog,
      shell,
      onState: onUpdateState,
      log,
    })
    buildMenu()
    createWindow()
    await boot()
  })

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow()
    void boot()
  })

  // Leaving the stack running on quit is deliberate: the browser path shares
  // it, and stopping it here would break a tab the owner still has open.
  app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') app.quit()
  })
}
