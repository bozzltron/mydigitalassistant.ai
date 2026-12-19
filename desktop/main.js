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
const { checkDocker, findDockerExecutable } = require('./lib/setup')
const { checkOllama, pullModel, REQUIRED_MODELS } = require('./lib/ollama')
const { provisionStack } = require('./lib/provision')
const { createUpdater, summarise, shouldAnnounceOnLaunch } = require('./lib/updates')

const run = promisify(execFile)

const APP_URL = process.env.APP_URL || 'https://localhost:8444/'
const FEED_URL = process.env.UPDATE_FEED_URL || ''
const CONTAINER = process.env.BACKEND_CONTAINER || 'assistant-backend'
const ENV_COMPOSE = process.env.COMPOSE_FILE || ''
const BRAIN_VOLUME = 'mydigitalassistantai_assistant-data'

const ASSETS = path.join(__dirname, 'assets')

let stack = null
let composeFile = ENV_COMPOSE || ''
let composeCwd = ENV_COMPOSE ? path.dirname(ENV_COMPOSE) : ''
let dockerCommand = 'docker'

async function volumeExists(name) {
  try {
    await run(dockerCommand, ['volume', 'inspect', name], { timeout: 10_000 })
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
 *
 * Called from boot() after the Docker check, so `volumeExists` only asks a
 * working daemon. That matters: asking while Docker is unavailable would treat
 * every failure as "no brain volume" and write an empty-key `.env` beside an
 * existing brain.
 *
 * Returns `{ needsKey, envPath }`; the caller shows the setup page and refuses
 * to run compose when a key is needed.
 */
async function prepareBackend() {
  if (ENV_COMPOSE) {
    composeFile = ENV_COMPOSE
    composeCwd = path.dirname(ENV_COMPOSE)
    return { needsKey: false, envPath: '' }
  }
  const repoCompose = path.resolve(__dirname, '..', 'docker-compose.prod.yml')
  if (!app.isPackaged && fs.existsSync(repoCompose)) {
    composeFile = repoCompose
    composeCwd = path.dirname(repoCompose)
    return { needsKey: false, envPath: '' }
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
  if (result.created) log(`provisioned the bundled stack at ${targetDir}`)
  const envPath = path.join(targetDir, '.env')
  if (!result.needsKey) return { needsKey: false, envPath }
  return {
    needsKey: true,
    envPath,
    message: [
      `A brain already exists in the ${BRAIN_VOLUME} volume, but no DB_KEY was found.`,
      '',
      'Starting without it would fail to open that brain — or, worse, create a second one beside it.',
      '',
      `Open ${envPath} and set DB_KEY to the key that brain was created with, then press Check again.`,
    ].join('\n'),
  }
}

let mainWindow = null
let updater = null
let tray = null
let booting = false
let view = 'none' // none | setup | app
let setupState = initialSetupState()

function initialSetupState() {
  return {
    phase: 'checking', // checking | blocked | ready | error
    docker: { state: 'checking', message: 'Checking for Docker…', error: '', memoryWarning: '' },
    backend: { state: 'waiting', message: 'Waiting for Docker…', output: '' },
    ollama: {
      state: 'waiting',
      message: 'Waiting for the backend…',
      error: '',
      models: 0,
      missing: [],
      required: [...REQUIRED_MODELS],
    },
    needsKey: { active: false, path: '', message: '' },
    pulling: null,
    pullError: '',
    fatal: '',
  }
}

function log(message) {
  // Deliberately local only: no telemetry, and no log shipping.
  console.log(`[desktop] ${message}`)
}

function snapshotSetup() {
  return JSON.parse(JSON.stringify(setupState))
}

function broadcastSetup() {
  if (!mainWindow || mainWindow.isDestroyed()) return
  try {
    mainWindow.webContents.send('setup:update', snapshotSetup())
  } catch {
    // The page may be mid-navigation; it asks for getState on load anyway.
  }
}

function ollamaSnapshot(result) {
  const required = [...REQUIRED_MODELS]
  if (result.ok) {
    return {
      state: 'ready',
      message: `Ollama is ready (${result.models} models available).`,
      error: '',
      models: result.models,
      missing: [],
      required,
    }
  }
  const missing = Array.isArray(result.missing) ? result.missing : required
  if (result.running === false) {
    return {
      state: 'not-reachable',
      message: 'Ollama is not installed, or it is not running on this machine.',
      error: result.error || '',
      models: 0,
      missing,
      required,
    }
  }
  return {
    state: result.models === 0 ? 'no-models' : 'missing-models',
    message:
      result.models === 0
        ? 'Ollama is running but has no models pulled.'
        : `Ollama is running but is missing ${missing.length} required model${missing.length === 1 ? '' : 's'}.`,
    error: result.error || '',
    models: result.models || 0,
    missing,
    required,
  }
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
    view = 'none'
  })

  // Links the app marks as external open in the real browser; anything local
  // stays in the window.
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?\//.test(url)) return { action: 'allow' }
    void shell.openExternal(url)
    return { action: 'deny' }
  })
}

async function showSetup(force = false) {
  if (!mainWindow || mainWindow.isDestroyed()) return
  if (!force && view === 'setup') return
  view = 'setup'
  await mainWindow.loadFile(path.join(ASSETS, 'setup.html'))
}

async function openApp() {
  if (!mainWindow || mainWindow.isDestroyed()) return false
  view = 'app'
  await mainWindow.loadURL(APP_URL)
  return true
}

async function boot() {
  if (booting) return snapshotSetup()
  // A model download is a deliberate long operation; don't let a re-check clear
  // its progress. The page disables the button while pulling too.
  if (setupState.pulling) return snapshotSetup()
  booting = true
  setupState = initialSetupState()
  setupState.pullError = ''
  broadcastSetup()
  updateTray()
  try {
    await showSetup()

    // 1. Docker. Distinguish missing / stopped / permission / compose-missing.
    // Re-resolve the CLI every time: a Finder-launched app has a minimal PATH,
    // and the user may just have installed Docker and pressed Check again.
    dockerCommand = findDockerExecutable() || 'docker'
    const docker = await checkDocker({ docker: dockerCommand })
    setupState.docker = {
      ...docker,
      message: docker.message,
      memoryWarning: docker.memoryWarning || '',
    }
    broadcastSetup()
    updateTray()
    if (!docker.ok) {
      setupState.phase = 'blocked'
      setupState.backend = {
        state: 'waiting',
        message: 'Docker must be ready first.',
        output: '',
      }
      setupState.ollama = {
        ...setupState.ollama,
        state: 'waiting',
        message: 'Docker must be ready first.',
      }
      broadcastSetup()
      updateTray()
      return snapshotSetup()
    }

    // 2. Provision the bundled stack (only now is `volume inspect` meaningful).
    const prep = await prepareBackend()
    if (prep.needsKey) {
      setupState.needsKey = { active: true, path: prep.envPath, message: prep.message }
      setupState.phase = 'blocked'
      setupState.backend = {
        state: 'needs-key',
        message: 'A DB_KEY is needed for the existing brain.',
        output: '',
      }
      setupState.ollama = {
        ...setupState.ollama,
        state: 'waiting',
        message: 'Backend must be ready first.',
      }
      broadcastSetup()
      updateTray()
      return snapshotSetup()
    }
    setupState.needsKey = { active: false, path: '', message: '' }

    // 3. Start or observe the backend container.
    stack = createStack({
      container: CONTAINER,
      composeFile,
      cwd: composeCwd,
      dockerBin: dockerCommand,
    })
    setupState.backend = { state: 'starting', message: 'Starting the backend container…', output: '' }
    broadcastSetup()
    const result = await stack.ensure({
      onStatus: ({ message }) => {
        setupState.backend = { state: 'starting', message, output: stack.output }
        broadcastSetup()
      },
    })
    setupState.backend = {
      state: result.status,
      message: result.error || stack.describe(result.status),
      output: stack.output,
    }
    broadcastSetup()
    updateTray()
    if (result.status !== 'healthy') {
      setupState.phase = 'blocked'
      setupState.ollama = {
        ...setupState.ollama,
        state: 'waiting',
        message: 'Backend must be ready first.',
      }
      broadcastSetup()
      updateTray()
      return snapshotSetup()
    }

    // 4. Ollama on the host: running, and carrying the required models.
    setupState.ollama = {
      ...setupState.ollama,
      state: 'checking',
      message: 'Checking Ollama…',
      error: '',
    }
    broadcastSetup()
    const ollama = await checkOllama()
    setupState.ollama = ollamaSnapshot(ollama)
    broadcastSetup()
    updateTray()
    if (!ollama.ok) {
      setupState.phase = 'blocked'
      broadcastSetup()
      updateTray()
      return snapshotSetup()
    }

    // 5. Ready: open the assistant.
    setupState.phase = 'ready'
    broadcastSetup()
    updateTray()
    await openApp()

    if (FEED_URL) {
      const state = await updater.check()
      if (shouldAnnounceOnLaunch(state)) await promptUpdate(state)
    }
  } catch (err) {
    log(`boot failed: ${err?.message || err}`)
    setupState.phase = 'error'
    setupState.fatal = String(err?.message || err)
    broadcastSetup()
    updateTray()
  } finally {
    booting = false
  }
  return snapshotSetup()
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
    setupState.phase = 'blocked'
    setupState.backend = {
      state: 'missing',
      message: 'The backend was stopped. Press Check again to start it.',
      output: stack.output,
    }
    broadcastSetup()
    updateTray()
  }
  await dialog.showMessageBox({
    type: result.stopped ? 'info' : 'error',
    message: result.stopped ? 'Backend stopped.' : `Could not stop: ${result.error}`,
  })
}

function traySummary() {
  if (setupState.phase === 'ready') return 'Backend is running.'
  if (setupState.phase === 'checking') return 'Starting the assistant…'
  if (setupState.needsKey?.active) return 'Setup: DB_KEY needed'
  if (setupState.docker && setupState.docker.state !== 'docker-ready') {
    return setupState.docker.message || 'Docker is not ready.'
  }
  if (setupState.backend && !['healthy', 'unknown'].includes(setupState.backend.state)) {
    return setupState.backend.message || 'Backend is not ready.'
  }
  if (setupState.ollama && setupState.ollama.state !== 'ready') {
    return setupState.ollama.error || setupState.ollama.message || 'Ollama is not ready.'
  }
  return 'Setup needed.'
}

/**
 * The stack outlives the window (the browser shares it), so its state needs a
 * surface that is not a window. Rancher and Podman Desktop both use the tray
 * for exactly this.
 */
function updateTray() {
  if (!tray) return
  const summary = traySummary()
  tray.setToolTip(`MyDigitalAssistant — ${summary}`)
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: summary, enabled: false },
      { type: 'separator' },
      { label: 'Show window', click: () => showWindow() },
      {
        label: 'Setup…',
        click: () => void openSetup(),
      },
      {
        label: 'Backend details…',
        click: () =>
          void dialog.showMessageBox({
            type: 'info',
            title: 'Backend',
            message: summary,
            detail: [
              `Phase: ${setupState.phase}`,
              `Docker: ${setupState.docker?.state || 'unknown'}${setupState.docker?.message ? ` — ${setupState.docker.message}` : ''}`,
              `Container: ${CONTAINER}`,
              `Compose: ${composeFile || '(not resolved yet)'}`,
              setupState.needsKey?.active ? `DB_KEY: ${setupState.needsKey.message}` : '',
              setupState.ollama && setupState.ollama.state !== 'ready'
                ? `Ollama: ${setupState.ollama.error || setupState.ollama.message}`
                : '',
              '',
              stack?.output || '(no Docker output yet)',
            ]
              .filter((line) => line !== null)
              .join('\n'),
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
 * Open the app's settings panel. The readiness screen is where a user who is
 * not set up yet should land instead.
 */
function openSettings() {
  showWindow()
  if (!mainWindow) return
  if (setupState.phase !== 'ready') {
    void openSetup()
    return
  }
  const base = APP_URL.endsWith('/') ? APP_URL : `${APP_URL}/`
  view = 'app'
  void mainWindow.loadURL(`${base}?settings=1`)
}

async function openSetup() {
  if (!mainWindow) {
    createWindow()
    await boot()
    if (!mainWindow) return
  }
  showWindow()
  await showSetup(true)
  broadcastSetup()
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
  ipcMain.handle('setup:get', () => snapshotSetup())
  ipcMain.handle('setup:run', async () => {
    await boot()
    return snapshotSetup()
  })
  ipcMain.handle('setup:open-app', () => openApp())
  ipcMain.handle('ollama:pull', async (_event, model) => {
    if (typeof model !== 'string' || !REQUIRED_MODELS.includes(model)) {
      return { ok: false, error: 'That model is not in the required model list.' }
    }
    if (setupState.pulling) {
      return { ok: false, error: 'A model download is already in progress.' }
    }
    setupState.pullError = ''
    setupState.pulling = { model, status: 'Starting…', percent: null, error: '' }
    broadcastSetup()
    try {
      await pullModel({
        model,
        onProgress: (progress) => {
          setupState.pulling = { model, ...progress, error: '' }
          broadcastSetup()
        },
      })
      setupState.pulling = null
      await boot()
      return { ok: true }
    } catch (err) {
      setupState.pulling = null
      setupState.pullError = String(err?.message || err)
      broadcastSetup()
      return { ok: false, error: setupState.pullError }
    }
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
  const setupItem = {
    label: 'Setup…',
    click: () => void openSetup(),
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
        setupItem,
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
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow()
      void boot()
    }
  })

  // Leaving the stack running on quit is deliberate: the browser path shares
  // it, and stopping it here would break a tab the owner still has open.
  app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') app.quit()
  })
}
