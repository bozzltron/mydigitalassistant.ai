import { createSignal, For, onCleanup, onMount, Show } from 'solid-js'
import type { JSX } from 'solid-js'
import { getSettings } from '../../services/api'
import { authUser, logout } from '../../state/auth'
import { setSettingsRequested } from '../../state/uiPanels'
import styles from './PageMenu.module.css'
import {
  BrainIcon,
  CalendarIcon,
  ChatIcon,
  FolderIcon,
  GearIcon,
  MapIcon,
  MenuIcon,
  TaskIcon,
  TraceIcon,
  TrashIcon,
  InfoIcon,
  LogoutIcon,
} from './TopBarIcons'

interface PageLink {
  id: string
  label: string
  href: string
  icon: (p: { class?: string }) => JSX.Element
}

/**
 * The one page menu — on **every** page, not just the chat.
 *
 * The other pages used to offer a single "Back to chat" link, so getting from Files to
 * Tasks meant a trip through the conversation. Two pages offered nothing at all.
 *
 * Trace, Settings and Trash appear only where their panels are (`chatControls`), so the
 * menu never offers an action that would do nothing on the page you are looking at. The
 * menu closes on Escape, on a click outside, and on navigation.
 */
export default function PageMenu(props: {
  /** Chat-only controls: the two right-docked panels and the trash. */
  chatControls?: boolean
  traceVisible?: boolean
  onTrace?: () => void
  onTrash?: () => void
}) {
  const [open, setOpen] = createSignal(false)
  // Read here rather than passed in: this component is on every page, and only the chat
  // page has the TopBar's settings read to hand.
  const [mapsEnabled, setMapsEnabled] = createSignal(false)
  const here = typeof window !== 'undefined' ? window.location.pathname : '/'
  let ref: HTMLDivElement

  onMount(() => {
    const handleOutside = (e: MouseEvent) => {
      if (ref && !ref.contains(e.target as Node)) setOpen(false)
    }
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', handleOutside)
    document.addEventListener('keydown', handleKey)
    onCleanup(() => {
      document.removeEventListener('mousedown', handleOutside)
      document.removeEventListener('keydown', handleKey)
    })

    // The Maps link follows the same gate as the TopBar button: maps fetch a basemap
    // from OpenFreeMap, so the entry only appears when the user has turned them on.
    void getSettings()
      .then((s) => setMapsEnabled(s.maps_enabled))
      .catch(() => setMapsEnabled(false))
  })

  const pageLinks = (): PageLink[] => {
    const links: PageLink[] = []

    // Every destination, on every page. The list used to drop the current page
    // ("already here") and that made it change shape as you moved through the
    // app — the current page is marked with `aria-current` instead.
    //
    // Read from `window.location` rather than the router's `useLocation()` on purpose:
    // every page renders this, and requiring a Router context would mean wrapping every
    // page test in one. The read is safe because a route change remounts the page —
    // and therefore this component — so it is never stale.
    links.push({ id: 'chat', label: 'Chat', href: '/', icon: ChatIcon })
    links.push({ id: 'tasks', label: 'Tasks', href: '/tasks', icon: TaskIcon })
    links.push({ id: 'calendar', label: 'Calendar', href: '/schedule', icon: CalendarIcon })
    links.push({ id: 'files', label: 'Files', href: '/files', icon: FolderIcon })
    if (mapsEnabled()) {
      links.push({ id: 'maps', label: 'Maps', href: '/maps', icon: MapIcon })
    }
    links.push({ id: 'brain', label: 'Brain', href: '/brain', icon: BrainIcon })
    links.push({ id: 'credits', label: 'Credits', href: '/credits', icon: InfoIcon })
    return links
  }

  return (
    <div class={styles.pageMenu} ref={(el) => { ref = el }}>
      <button
        class="topbar-btn topbar-btn--icon"
        id="page-menu-toggle"
        title="Pages"
        aria-label="Pages"
        aria-haspopup="menu"
        aria-expanded={open()}
        onClick={() => setOpen((v) => !v)}
      >
        <MenuIcon />
      </button>
      <Show when={open()}>
        <div class={styles.pageMenuPanel} role="menu">
          <For each={pageLinks()}>
            {(link) => (
              <a
                class={styles.pageMenuItem}
                role="menuitem"
                href={link.href}
                aria-current={link.href === here ? 'page' : undefined}
                onClick={() => setOpen(false)}
              >
                {link.icon({})}
                {link.label}
              </a>
            )}
          </For>

          <Show when={authUser()}>
            {/* Above the chat-only controls: the panel scrolls at 300px, and a
                sign-out pushed below the fold is a sign-out nobody finds. */}
            <button
              class={styles.pageMenuItem}
              role="menuitem"
              onClick={async () => {
                await logout()
                setOpen(false)
              }}
            >
              <LogoutIcon />
              Sign out
            </button>
          </Show>

          {/* Settings is a link, not a chat-only button: the panel lives in the chat
              TopBar, so from any other page this navigates to `/?settings=1` and the
              panel opens there. It used to be behind `chatControls`, which meant
              Settings vanished the moment you left the chat page. */}
          <a
            class={styles.pageMenuItem}
            id="settings-toggle"
            role="menuitem"
            href="/?settings=1"
            title="Settings"
            aria-label="Settings"
            onClick={() => {
              setSettingsRequested(true)
              setOpen(false)
            }}
          >
            <GearIcon />
            Settings
          </a>

          <Show when={props.chatControls}>
            {/* Trace and Trash open panels that only exist on the chat page, so they
                stay gated there. Destinations are links and these are buttons — that
                is the distinction, not drift: an `<a>` with no `href` is not
                focusable, cannot be activated with Space, and a screen reader
                announces "link" for something that opens a panel. */}
            <button
              class={styles.pageMenuItem}
              classList={{ 'is-active': props.traceVisible }}
              id="trace-toggle"
              role="menuitem"
              title="Trace"
              aria-label="Trace"
              aria-pressed={props.traceVisible}
              onClick={() => {
                props.onTrace?.()
                setOpen(false)
              }}
            >
              <TraceIcon />
              Trace
            </button>
            <button
              class={styles.pageMenuItem}
              id="trash-toggle"
              role="menuitem"
              title="Trash"
              aria-label="Open trash can"
              onClick={() => {
                props.onTrash?.()
                setOpen(false)
              }}
            >
              <TrashIcon />
              Trash
            </button>
          </Show>
        </div>
      </Show>
    </div>
  )
}
