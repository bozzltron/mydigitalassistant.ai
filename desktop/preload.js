// The only bridge between the local setup page and the main process.
//
// The app's own SPA is loaded over HTTPS from Caddy and gets nothing from this
// preload: the renderer stays sandboxed and unprivileged. Only the local setup
// page uses these calls.

const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('desktop', {
  /** Current readiness snapshot (docker, backend, ollama, missing models). */
  getState: () => ipcRenderer.invoke('setup:get'),
  /** Re-run every readiness check; resolves with the new snapshot. */
  run: () => ipcRenderer.invoke('setup:run'),
  /** Open the assistant window once ready. */
  openApp: () => ipcRenderer.invoke('setup:open-app'),
  /** Pull one required Ollama model through Ollama's local HTTP API. */
  pullModel: (model) => ipcRenderer.invoke('ollama:pull', model),
  /** Open a documentation/installer URL in the real browser. */
  openExternal: (url) => ipcRenderer.invoke('shell:open-external', url),
  /** Where the app is pointed, for the setup page's "what is expected" line. */
  target: () => ipcRenderer.invoke('app:target'),
  /** Subscribe to live setup updates. */
  onUpdate: (callback) => {
    ipcRenderer.on('setup:update', (_event, state) => callback(state))
  },
})
