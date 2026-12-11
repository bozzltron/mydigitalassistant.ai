import { render, screen, fireEvent } from '@solidjs/testing-library'
import { afterEach, describe, expect, it, vi } from 'vitest'
import PageMenu from './PageMenu'
import { logout } from '../../state/auth'
import { settingsRequested } from '../../state/uiPanels'

vi.mock('../../services/api', () => ({
  // The menu reads settings to decide whether the Maps entry belongs in the list.
  getSettings: vi.fn(async () => ({ maps_enabled: false })),
}))

vi.mock('../../state/auth', () => ({
  authUser: () => ({ id: 1, name: 'michael', display_name: 'Michael', role: 'admin' }),
  logout: vi.fn(async () => {}),
}))

/** jsdom's URL is `/` by default, and the menu decides Chat's presence from it. */
function at(path: string) {
  window.history.pushState({}, '', path)
}

const openMenu = () => fireEvent.click(screen.getByRole('button', { name: /pages/i }))
const items = () => screen.getAllByRole('menuitem').map((el) => el.textContent?.trim())

describe('PageMenu', () => {
  afterEach(() => at('/'))

  it('leads with Chat on every page but the chat', () => {
    at('/tasks')
    render(() => <PageMenu />)
    openMenu()

    // Chat is somewhere to *go* from here, so it leads the list.
    expect(items()[0]).toBe('Chat')
    expect(screen.getByRole('menuitem', { name: /chat/i })).toHaveAttribute('href', '/')
    expect(items()).toContain('Tasks')
  })

  it('marks the current page instead of removing it', () => {
    // The list used to drop the page you were on, so it changed shape as you
    // moved through the app. It now always lists every destination and marks
    // the current one.
    at('/')
    render(() => <PageMenu />)
    openMenu()

    const chat = screen.getByRole('menuitem', { name: /^chat$/i })
    expect(chat).toHaveAttribute('aria-current', 'page')
    expect(items()[0]).toBe('Chat')
  })

  it('keeps the same items on every page', () => {
    at('/tasks')
    const first = render(() => <PageMenu />)
    openMenu()
    const onTasks = items()
    first.unmount()

    at('/credits')
    render(() => <PageMenu />)
    openMenu()
    expect(items()).toEqual(onTasks)
  })

  it('leaves the chat-only controls out when not asked for', () => {
    // Trace and Trash open panels that only exist on the chat page, so offering
    // them anywhere else would be an action that does nothing. Settings is
    // different: it is a link to `/?settings=1`, and the panel opens there.
    at('/tasks')
    render(() => <PageMenu />)
    openMenu()

    expect(screen.queryByRole('menuitem', { name: /open trash can/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: /trace/i })).not.toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: /settings/i })).toHaveAttribute(
      'href',
      '/?settings=1'
    )
  })

  it('reaches settings from a page other than chat', () => {
    // Regression: Settings lived behind `chatControls`, so it vanished on every
    // page but the chat — the one menu item that has nothing to do with the page.
    at('/schedule')
    render(() => <PageMenu />)
    openMenu()

    const settings = screen.getByRole('menuitem', { name: /settings/i })
    fireEvent.click(settings)
    expect(settingsRequested()).toBe(true)
  })
})


describe('PageMenu sign out', () => {
  it('offers sign out when signed in and calls it', () => {
    at('/tasks')
    render(() => <PageMenu />)
    openMenu()
    fireEvent.click(screen.getByRole('menuitem', { name: 'Sign out' }))
    return Promise.resolve().then(() => expect(logout).toHaveBeenCalled())
  })
})
