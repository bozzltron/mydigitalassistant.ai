// Desktop shell for the assistant.
//
// The app is a window on the SPA that already exists; this process owns the
// window, the Docker backend's lifecycle and the update check. Nothing about
// the assistant runs here — inference stays in Ollama, the brain stays in the
// container.

const fs = require('node:fs')
const path = require('node:path')
const { execFile } = require('node:child_process')
const { promisify } = require('node:util')
const { app, BrowserWindow, Menu, Tray, dialog, ipcMain, nativeImage, shell } = require('electron')
const { autoUpdater } = require('electron-updater')

const { createStack } = require('./lib/stack')
const { checkOllama } = require('./lib/ollama')
const { provisionStack } = require('./lib/provision')
const { createUpdater, summarise, shouldAnnounceOnLaunch } = require('./lib/updates')

const run = promisify(execFile)

const APP_URL = process.env.APP_URL || 'https://localhost:8444/'
const FEED_URL = process.env.UPDATE_FEED_URL || ''
const CONTAINER = process.env.BACKEND_CONTAINER || 'assistant-backend'
const ENV_COMPOSE = process.env.COMPOSE_FILE || ''
const BRAIN_VOLUME = 'mydigitalassistantai_assistant-data'

const ASSETS = path.join(__dirname, 'assets')

// Set by prepareBackend() before anything touches Docker.
let stack = null
let composeFile = ENV_COMPOSE || ''
let composeCwd = ENV_COMPOSE ? path.dirname(ENV_COMPOSE) : ''
let stackNote = ''
let ollamaState = { ok: null, error: '' }

async function volumeExists(name) {
  try {
    await run('docker', ['volume', 'inspect', name])
    return true
  } catch {
    return false
  }
}

/**
 * Decide which stack this app runs, and provision it if needed.
 *
 * Order: an explicit COMPOSE_FILE, then a checkout (someone developing), then
 * the stack bundled with the app, copied into the user's data directory.
 */
async function prepareBackend() {
  if (ENV_COMPOSE) return
  const repoCompose = path.resolve(__dirname, '..', 'docker-compose.prod.yml')
  if (!app.isPackaged && fs.existsSync(repoCompose)) {
    composeFile = repoCompose
    composeCwd = path.dirname(repoCompose)
    return
  }

  const sourceDir = app.isPackaged
    ? path.join(process.resourcesPath, 'stack')
    : path.join(__dirname, 'resources', 'stack')
  const targetDir = path.join(app.getPath('userData'), 'backend')
  const result = await provisionStack({
    sourceDir,
    targetDir,
    volumeExists,
    brainVolume: BRAIN_VOLUME,
  })
  composeFile = result.composeFile
  composeCwd = result.cwd
  if (result.needsKey) {
    stackNote = [
      'A brain already exists in the ' + BRAIN_VOLUME + ' volume, but no DB_KEY was found.',
      '',
      'Starting without it would fail to open that brain — or, worse, create a second one beside it.',
      '',
      `Open ${path.join(targetDir, '.env')} and set DB_KEY to the key that brain was created with, then press Check again.`,
    ].join('\n')
  }
  if (result.created) log(`provisioned the bundled stack at ${targetDir}`)
}

let mainWindow = null
let updater = null
let tray = null
let booting = false
let lastStatus = 'unknown'
let currentTail = '' 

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
      preload: path.join(__dirname, 'preload.js'),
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

async function showSplashTail(text) {
  if (!mainWindow) return
  try {
    await mainWindow.webContents.executeJavaScript(
      `(() => { const el = document.getElementById('tail'); if (el) el.textContent = ${JSON.stringify(
        text
      )}; })()`
    )
  } catch {
    // Splash already replaced by the app.
  }
}

async function showFailure(message) {
  if (!mainWindow) return
  currentTail = stack.output
  await mainWindow.loadFile(path.join(ASSETS, 'error.html'))
  try {
    await mainWindow.webContents.executeJavaScript(
      `(() => {
        document.getElementById('detail').textContent = ${JSON.stringify(message)};
        const tail = document.getElementById('tail');
        if (tail) tail.textContent = ${JSON.stringify(currentTail)};
        const showTail = document.getElementById('tail-wrap');
        if (showTail) showTail.hidden = ${JSON.stringify(!currentTail)};
      })()`
    )
  } catch {
    // The page failed to load too; the window is still better than nothing.
  }
}

async function boot() {
  if (booting || !stack) return
  booting = true
  try {
    await showSplash('Starting the assistant…')

    if (stackNote) {
      await showFailure(stackNote)
      return
    }

    const result = await stack.ensure({
      onStatus: ({ message }) => {
        void setSplashText(message)
        void showSplashTail(stack.output)
      },
    })

    if (result.status !== 'healthy') {
      lastStatus = result.status
      updateTray()
      log(`backend not healthy: ${result.status}`)
      await showFailure(
        [
          result.error || stack.describe(result.status),
          '',
          `Container: ${CONTAINER}`,
          `Compose file: ${composeFile || '(not resolved yet)'}`,
          '',
          'Fix it, then File → Reload.',
        ].join('\n')
      )
      return
    }

    lastStatus = 'healthy'
    updateTray()
    if (result.started) log(`backend started in ${result.seconds.toFixed(1)}s`)
    await mainWindow.loadURL(APP_URL)

    // The container can be healthy while Ollama is down: the app would load and
    // every message would fail. Say so once, with the fix.
    ollamaState = await checkOllama()
    if (!ollamaState.ok) {
      log(`ollama unavailable: ${ollamaState.error}`)
      void dialog.showMessageBox({
        type: 'warning',
        title: 'Ollama is not available',
        message: 'The window is up, but chat needs Ollama running on this machine.',
        detail: `${ollamaState.error}\n\nStart Ollama (127.0.0.1:11434), then File → Reload.`,
      })
    }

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
  if (!stack) return
  const result = await stack.stop()
  if (result.stopped) {
    lastStatus = 'missing'
    updateTray()
  }
  await dialog.showMessageBox({
    type: result.stopped ? 'info' : 'error',
    message: result.stopped ? 'Backend stopped.' : `Could not stop: ${result.error}`,
  })
}


/**
 * The stack outlives the window (the browser shares it), so its state needs a
 * surface that is not a window. Rancher and Podman Desktop both use the tray
 * for exactly this.
 */
function updateTray() {
  if (!tray) return
  const state = lastStatus
  tray.setToolTip(`MyDigitalAssistant — ${stack.describe(state)}`)
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: stack.describe(state), enabled: false },
      { type: 'separator' },
      { label: 'Show window', click: () => showWindow() },
      {
        label: 'Backend details…',
        click: () =>
          void dialog.showMessageBox({
            type: 'info',
            title: 'Backend',
            message: stack.describe(state),
            detail: [
              `State: ${state}`,
              `Container: ${CONTAINER}`,
              `Compose: ${composeFile || '(not resolved yet)'}`,
              '',
              ollamaState.ok === false ? `Ollama: ${ollamaState.error}` : '',
              stack.output || '(no Docker output yet)',
            ].join('\n'),
          }),
      },
      { type: 'separator' },
      { label: 'Settings…', click: () => openSettings() },
      { label: 'Check for updates…', click: () => void checkForUpdatesInteractive() },
      { label: 'Stop backend…', click: () => void stopBackend() },
      { type: 'separator' },
      { label: 'Quit', click: () => app.quit() },
    ])
  )
}

function createTray() {
  const icon = nativeImage
    .createFromPath(path.join(__dirname, 'resources', 'icon.png'))
    .resize({ width: 16, height: 16 })
  tray = new Tray(icon)
  tray.on('click', () => showWindow())
  updateTray()
}

/**
 * Open the app's settings panel. The panel lives in the chat page's top bar, so
 * the surface is `/?settings=1`; a full load is deliberate — it works even when
 * the window is showing the backend-error page.
 */
function openSettings() {
  showWindow()
  if (!mainWindow) return
  const base = APP_URL.endsWith('/') ? APP_URL : `${APP_URL}/`
  void mainWindow.loadURL(`${base}?settings=1`)
}

function showWindow() {
  if (!mainWindow) {
    createWindow()
    void boot()
    return
  }
  if (mainWindow.isMinimized()) mainWindow.restore()
  mainWindow.show()
  mainWindow.focus()
}

function registerIpc() {
  ipcMain.handle('backend:retry', async () => {
    await boot()
    return lastStatus
  })
  ipcMain.handle('shell:open-external', async (_event, url) => {
    // Only http(s): the local pages must not be able to launch anything else.
    if (typeof url !== 'string' || !/^https?:\/\//.test(url)) return false
    await shell.openExternal(url)
    return true
  })
  ipcMain.handle('app:target', () => ({ url: APP_URL, container: CONTAINER, compose: composeFile }))
}

async function checkForUpdatesInteractive() {
  if (!updater) return
  const state = await updater.check({ interactive: true })
  if (state.phase === 'available') await promptUpdate(state)
}

function buildMenu() {
  const updateItem = {
    label: 'Check for Updates…',
    click: () => void checkForUpdatesInteractive(),
  }
  const settingsItem = {
    label: 'Settings…',
    accelerator: 'CmdOrCtrl+,',
    click: () => openSettings(),
  }

  const template = [
    ...(process.platform === 'darwin'
      ? [
          {
            label: app.name,
            submenu: [
              { role: 'about' },
              settingsItem,
              { type: 'separator' },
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
      submenu: [
        { label: 'Settings…', click: () => openSettings() },
        { label: 'Open the credits page', click: () => void shell.openExternal(`${APP_URL}credits`) },
        updateItem,
      ],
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
    registerIpc()
    await prepareBackend()
    stack = createStack({ container: CONTAINER, composeFile, cwd: composeCwd })
    createWindow()
    createTray()
    await boot()
  }).catch((err) => {
    // A startup failure with no window is invisible otherwise.
    log(`startup failed: ${err?.stack || err}`)
    void dialog.showMessageBox({
      type: 'error',
      title: 'The desktop app could not start',
      message: String(err?.message || err),
      detail: String(err?.stack || ''),
    })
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
