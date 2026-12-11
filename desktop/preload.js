// The only bridge between the local pages (splash, error) and the main process.
//
// The app's own SPA is loaded over HTTPS from Caddy and gets nothing from this
// preload: the renderer stays sandboxed and unprivileged. Only the two local
// pages use these two calls.

const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('desktop', {
  /** Re-run the backend check (the "Check again" button). */
  retry: () => ipcRenderer.invoke('backend:retry'),
  /** Open a documentation/installer URL in the real browser. */
  openExternal: (url) => ipcRenderer.invoke('shell:open-external', url),
  /** Where the app is pointed, for the error page's "what was expected" line. */
  target: () => ipcRenderer.invoke('app:target'),
})
