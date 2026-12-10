import { describe, expect, it } from 'vitest'
import {
  addDays,
  addMonths,
  agendaDays,
  dateKey,
  eventDayKeys,
  eventTimeLabel,
  eventsByDay,
  monthGrid,
  parseDay,
  taskDayKey,
} from './calendarGrid'
import type { CalendarEvent, CalendarTask } from '../../services/api'

function event(partial: Partial<CalendarEvent>): CalendarEvent {
  return {
    uid: 'e',
    summary: 'Event',
    description: null,
    location: null,
    start: '2026-12-10T09:00:00',
    end: null,
    all_day: false,
    recurring: false,
    ...partial,
  }
}

function task(partial: Partial<CalendarTask>): CalendarTask {
  return {
    id: 1,
    name: 'briefing',
    next_run: '2026-12-10T09:00:00',
    last_run: null,
    enabled: true,
    ...partial,
  }
}

describe('calendar date maths', () => {
  it('keys a local date, not a UTC one', () => {
    expect(dateKey(new Date(2026, 11, 25))).toBe('2026-12-25')
    expect(parseDay('2026-12-25')).toEqual(new Date(2026, 11, 25))
  })

  it('builds six weeks starting on the week containing the first', () => {
    const cells = monthGrid(new Date(2026, 11, 1), new Date(2026, 11, 10))
    expect(cells).toHaveLength(42)
    // 1 Dec 2026 is a Tuesday; a Sunday-start grid begins on 29 Nov.
    expect(cells[0].key).toBe('2026-11-29')
    expect(cells[0].inMonth).toBe(false)
    expect(cells.find((c) => c.key === '2026-12-10')?.isToday).toBe(true)
    expect(cells.find((c) => c.key === '2026-12-01')?.inMonth).toBe(true)
  })

  it('navigates months and days', () => {
    expect(dateKey(addMonths(new Date(2026, 11, 10), 1))).toBe('2027-01-01')
    expect(dateKey(addDays(new Date(2026, 11, 31), 1))).toBe('2027-01-01')
  })
})

describe('event placement', () => {
  it('an all-day end date is exclusive', () => {
    const keys = eventDayKeys(
      event({ all_day: true, start: '2026-12-24', end: '2026-12-26' })
    )
    expect(keys).toEqual(['2026-12-24', '2026-12-25'])
  })

  it('a timed event occupies each day it touches', () => {
    const keys = eventDayKeys(
      event({ start: '2026-12-10T23:00:00', end: '2026-12-11T01:00:00' })
    )
    expect(keys).toEqual(['2026-12-10', '2026-12-11'])
  })

  it('an event without an end is one day', () => {
    expect(eventDayKeys(event({ start: '2026-12-10T09:00:00' }))).toEqual([
      '2026-12-10',
    ])
  })

  it('formats all-day and timed labels', () => {
    expect(eventTimeLabel(event({ all_day: true, start: '2026-12-10' }))).toBe(
      'All day'
    )
    expect(
      eventTimeLabel(
        event({ start: '2026-12-10T09:00:00', end: '2026-12-10T10:00:00' })
      )
    ).toMatch(/9:00/)
  })

  it('groups events by day and projects tasks', () => {
    const byDay = eventsByDay([
      event({ uid: 'a', start: '2026-12-10T09:00:00' }),
      event({ uid: 'b', all_day: true, start: '2026-12-10', end: '2026-12-12' }),
    ])
    expect(byDay.get('2026-12-10')).toHaveLength(2)
    expect(byDay.get('2026-12-11')).toHaveLength(1)
    expect(taskDayKey(task({ next_run: '2026-12-10T09:00:00' }))).toBe(
      '2026-12-10'
    )
    expect(taskDayKey(task({ next_run: null }))).toBeNull()
  })
})

describe('agenda', () => {
  it('returns only days with something in the next window', () => {
    const today = new Date(2026, 11, 10)
    const days = agendaDays(
      [event({ start: '2026-12-10T09:00:00' }), event({ start: '2026-12-12T09:00:00' })],
      [task({ next_run: '2026-12-11T09:00:00' })],
      30,
      today
    )
    expect(days.map((day) => day.key)).toEqual([
      '2026-12-10',
      '2026-12-11',
      '2026-12-12',
    ])
    expect(days[0].events).toHaveLength(1)
    expect(days[1].tasks).toHaveLength(1)
  })
})
