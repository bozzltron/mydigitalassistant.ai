import { fireEvent, render, screen, waitFor } from '@solidjs/testing-library'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import CalendarPage from './CalendarPage'
import { getCalendar } from '../../services/api'
import { dateKey, monthLabel } from './calendarGrid'

vi.mock('../../services/api', () => ({
  getCalendar: vi.fn(),
  getAssistantName: vi.fn().mockResolvedValue({ name: 'Carl' }),
  getSettings: vi.fn().mockResolvedValue({ maps_enabled: false }),
}))

const today = dateKey(new Date())

function calendar(overrides: Partial<Awaited<ReturnType<typeof getCalendar>>> = {}) {
  return {
    file: 'calendar.ics',
    events: [],
    tasks: [],
    truncated: false,
    ...overrides,
  }
}

describe('CalendarPage', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows the assistant name in the header, not the page name', async () => {
    vi.mocked(getCalendar).mockResolvedValue(calendar())

    render(() => <CalendarPage />)

    await waitFor(() => {
      expect(document.querySelector('.page-header h1')?.textContent).toBe('Carl')
    })
  })

  it('shows the empty state when there are no events or tasks', async () => {
    vi.mocked(getCalendar).mockResolvedValue(calendar())

    render(() => <CalendarPage />)

    expect(await screen.findByText(/No events yet/)).toBeTruthy()
  })

  it('renders events and tasks and opens event details', async () => {
    vi.mocked(getCalendar).mockResolvedValue(
      calendar({
        events: [
          {
            uid: 'one',
            summary: 'Standup',
            description: 'Daily sync',
            location: 'Room 1',
            start: `${today}T09:00:00`,
            end: `${today}T09:30:00`,
            all_day: false,
            recurring: false,
          },
        ],
        tasks: [
          {
            id: 1,
            name: 'briefing',
            next_run: `${today}T08:00:00`,
            last_run: null,
            enabled: true,
          },
        ],
      })
    )

    render(() => <CalendarPage />)

    const chip = await screen.findByRole('button', { name: /Standup/ })
    expect(screen.getByRole('link', { name: /briefing/ })).toHaveAttribute(
      'href',
      '/tasks'
    )

    fireEvent.click(chip)

    expect(await screen.findByText('Daily sync')).toBeTruthy()
    expect(screen.getByText('Room 1')).toBeTruthy()
  })

  it('switches to the agenda view', async () => {
    vi.mocked(getCalendar).mockResolvedValue(
      calendar({
        events: [
          {
            uid: 'one',
            summary: 'Standup',
            description: null,
            location: null,
            start: `${today}T09:00:00`,
            end: `${today}T09:30:00`,
            all_day: false,
            recurring: false,
          },
        ],
      })
    )

    render(() => <CalendarPage />)
    await screen.findByRole('button', { name: /Standup/ })

    fireEvent.click(screen.getByRole('button', { name: 'Agenda' }))

    await waitFor(() => {
      expect(screen.getByText(/Standup/)).toBeTruthy()
    })
  })

  it('renders the month as a table a screen reader can navigate', async () => {
    vi.mocked(getCalendar).mockResolvedValue(calendar())

    render(() => <CalendarPage />)
    await screen.findByText(/No events yet/)

    // A table, not `role="grid"`: the grid role promises arrow-key handling the
    // page does not implement, while a table gives row and column navigation.
    expect(screen.getByRole('table', { name: monthLabel(new Date()) })).toBeTruthy()
    expect(screen.getAllByRole('columnheader')).toHaveLength(7)
    expect(screen.getAllByRole('cell')).toHaveLength(42)
  })

  it('reaches an event chip with Tab and opens it with Enter', async () => {
    const user = userEvent.setup()
    vi.mocked(getCalendar).mockResolvedValue(
      calendar({
        events: [
          {
            uid: 'one',
            summary: 'Standup',
            description: 'Daily sync',
            location: null,
            start: `${today}T09:00:00`,
            end: `${today}T09:30:00`,
            all_day: false,
            recurring: false,
          },
        ],
      })
    )

    render(() => <CalendarPage />)
    const chip = await screen.findByRole('button', { name: /Standup/ })

    // Walk the real tab order rather than focusing the chip directly, so a chip
    // that stops being a focusable control fails here.
    let reached = false
    for (let i = 0; i < 40 && !reached; i += 1) {
      await user.tab()
      reached = document.activeElement === chip
    }
    expect(reached).toBe(true)

    await user.keyboard('{Enter}')
    expect(await screen.findByText('Daily sync')).toBeTruthy()
  })

  it('says when the file was truncated', async () => {
    vi.mocked(getCalendar).mockResolvedValue(calendar({ truncated: true }))

    render(() => <CalendarPage />)

    expect(await screen.findByText(/Showing the first events/)).toBeTruthy()
  })

  it('reports a malformed calendar as an error', async () => {
    vi.mocked(getCalendar).mockRejectedValue(
      new Error('calendar.ics is not a valid iCalendar file')
    )

    render(() => <CalendarPage />)

    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toMatch(/not a valid iCalendar/)
  })
})

describe('CalendarPage month navigation', () => {
  beforeEach(() => vi.clearAllMocks())

  it('moves to the next and previous month and returns to today', async () => {
    vi.mocked(getCalendar).mockResolvedValue(calendar())
    render(() => <CalendarPage />)

    const now = new Date()
    const next = new Date(now.getFullYear(), now.getMonth() + 1, 1)
    await screen.findByRole('table', { name: monthLabel(now) })

    fireEvent.click(screen.getByRole('button', { name: 'Next month' }))
    expect(screen.getByRole('table', { name: monthLabel(next) })).toBeTruthy()
    expect(screen.getByText(monthLabel(next))).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Previous month' }))
    expect(screen.getByRole('table', { name: monthLabel(now) })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Next month' }))
    fireEvent.click(screen.getByRole('button', { name: 'Today' }))
    expect(screen.getByRole('table', { name: monthLabel(now) })).toBeTruthy()
  })
})

describe('CalendarPage task chips are keyboard reachable', () => {
  beforeEach(() => vi.clearAllMocks())

  it('focuses a task chip with the keyboard', async () => {
    // B-43 residual: the chip is a plain <a href="/tasks">. A link is natively
    // focusable and Enter follows it — this pins that nothing sets tabindex=-1 or
    // replaces it with a click-only element, so Tab/Enter really do reach it.
    vi.mocked(getCalendar).mockResolvedValue(
      calendar({
        tasks: [
          {
            id: 1,
            name: 'briefing',
            next_run: `${today}T08:00:00`,
            last_run: null,
            enabled: true,
          },
        ],
      })
    )

    render(() => <CalendarPage />)

    const chip = await screen.findByRole('link', { name: /briefing/ })
    chip.focus()
    expect(document.activeElement).toBe(chip)
    expect(chip.getAttribute('tabindex')).not.toBe('-1')
  })
})
