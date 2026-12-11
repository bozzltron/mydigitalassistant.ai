import { createSignal } from 'solid-js'

/**
 * "Open the settings panel" as a request other components can make.
 *
 * The panel lives in the chat page's TopBar, but the page menu offers Settings on
 * every page. A signal rather than a router query keeps TopBar free of router
 * context (it is rendered in tests without one); `/?settings=1` is also honoured
 * on load, which is how the desktop app's menu item opens it.
 */
export const [settingsRequested, setSettingsRequested] = createSignal(false)
