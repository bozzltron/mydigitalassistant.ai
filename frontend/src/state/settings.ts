import { createStore } from 'solid-js/store'

// Settings type definition matching original chat.html
export interface Settings {
  /** 'system' follows the OS and is the default; light/dark are overrides. */
  theme: 'system' | 'light' | 'dark'
  /** P2 appearance tokens. `null`/defaults mean "use the shipped palette". */
  accentColor: string | null
  fontChoice: 'system' | 'serif' | 'mono'
  /** Base (--radius-md) in px; the other radii are derived from it. */
  radius: number
  ttsEnabled: boolean
  voiceUri: string
  voiceMode: boolean
  voiceSpeed: number
  voicePitch: number
  voiceVolume: number
  traceVisible: boolean
  braveEnabled: boolean
  language: string
  soundEffectsEnabled: boolean
}

// Create store for settings
const [settings, setSettings] = createStore<Settings>({
  theme: 'system',
  accentColor: null,
  fontChoice: 'system',
  radius: 10,
  ttsEnabled: true,
  voiceUri: '',
  voiceMode: false,
  voiceSpeed: 1.0,
  voicePitch: 1.0,
  voiceVolume: 1.0,
  traceVisible: false,
  braveEnabled: false,
  language: 'en',
  soundEffectsEnabled: false
})

// Save settings to localStorage
export const saveSettings = () => {
  if (typeof localStorage !== 'undefined') {
    try {
      localStorage.setItem('assistant_settings', JSON.stringify(settings))
    } catch (error) {
      console.error('Failed to save settings:', error)
    }
  }
}

// Load settings from localStorage
export const loadSettings = () => {
  if (typeof localStorage !== 'undefined') {
    try {
      const saved = localStorage.getItem('assistant_settings')
      if (saved) {
        const parsed = JSON.parse(saved)
        setSettings(parsed)
      }
    } catch (error) {
      console.error('Failed to load settings:', error)
    }
  }
}

// Update a single setting
export const updateSetting = <K extends keyof Settings>(key: K, value: Settings[K]) => {
  setSettings(key, value)
  saveSettings()
}

// Export the settings and update functions
export { settings, setSettings }

// Load settings on initialization
loadSettings()