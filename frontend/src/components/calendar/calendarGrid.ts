/**
 * Pure date maths for the calendar view.
 *
 * The backend returns ISO strings: a date (`YYYY-MM-DD`) for an all-day event, an
 * ISO datetime otherwise. All-day values must be parsed as *local* dates — `new
 * Date("2026-12-25")` is UTC midnight and can render as the 24th west of UTC.
 */

import type { CalendarEvent, CalendarTask } from '../../services/api'

export interface DayCell {
  date: Date
  key: string
  inMonth: boolean
  isToday: boolean
}

export interface AgendaDay {
  date: Date
  key: string
  events: CalendarEvent[]
  tasks: CalendarTask[]
}

export function dateKey(date: Date): string {
  const year = date.getFullYear()
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

export function parseDay(value: string): Date {
  const [year, month, day] = value.split('-').map(Number)
  return new Date(year || 1970, (month || 1) - 1, day || 1)
}

export function startOfDay(date: Date): Date {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate())
}

export function addDays(date: Date, days: number): Date {
  const next = new Date(date)
  next.setDate(next.getDate() + days)
  return next
}

export function addMonths(date: Date, months: number): Date {
  return new Date(date.getFullYear(), date.getMonth() + months, 1)
}

export function monthLabel(date: Date): string {
  return new Intl.DateTimeFormat(undefined, {
    month: 'long',
    year: 'numeric',
  }).format(date)
}

export function weekdayLabels(weekStartsOn = 0): string[] {
  // A fixed week whose first day is the chosen weekday.
  const start = addDays(new Date(2024, 0, 7), weekStartsOn)
  const format = new Intl.DateTimeFormat(undefined, { weekday: 'short' })
  return Array.from({ length: 7 }, (_, i) => format.format(addDays(start, i)))
}

export function monthGrid(
  month: Date,
  today: Date = new Date(),
  weekStartsOn = 0
): DayCell[] {
  const first = new Date(month.getFullYear(), month.getMonth(), 1)
  const offset = (first.getDay() - weekStartsOn + 7) % 7
  const start = addDays(first, -offset)
  const todayKey = dateKey(today)
  return Array.from({ length: 42 }, (_, index) => {
    const date = addDays(start, index)
    const key = dateKey(date)
    return {
      date,
      key,
      inMonth: date.getMonth() === month.getMonth(),
      isToday: key === todayKey,
    }
  })
}

export function eventStart(event: CalendarEvent): Date {
  return event.all_day ? parseDay(event.start) : new Date(event.start)
}

export function eventEnd(event: CalendarEvent): Date | null {
  if (!event.end) return null
  return event.all_day ? parseDay(event.end) : new Date(event.end)
}

/**
 * The local day keys an event occupies. All-day `DTEND` is exclusive; a timed
 * event that ends after midnight occupies each day it touches. Bounded to a
 * year so a bad `DTEND` cannot spin, while a long holiday still renders.
 */
export function eventDayKeys(event: CalendarEvent): string[] {
  const start = startOfDay(eventStart(event))
  const end = eventEnd(event)
  let last = start
  if (end) {
    last = startOfDay(end)
    if (event.all_day) last = addDays(last, -1)
  }
  const keys: string[] = []
  let cursor = start
  for (let i = 0; i < 366 && cursor <= last; i += 1) {
    keys.push(dateKey(cursor))
    cursor = addDays(cursor, 1)
  }
  return keys.length > 0 ? keys : [dateKey(start)]
}

export function eventTimeLabel(event: CalendarEvent): string {
  if (event.all_day) return 'All day'
  const format = new Intl.DateTimeFormat(undefined, {
    hour: 'numeric',
    minute: '2-digit',
  })
  const start = eventStart(event)
  const end = eventEnd(event)
  return end ? `${format.format(start)} – ${format.format(end)}` : format.format(start)
}

export function eventWhenLabel(event: CalendarEvent): string {
  const start = eventStart(event)
  const date = new Intl.DateTimeFormat(undefined, {
    weekday: 'long',
    month: 'long',
    day: 'numeric',
    year: 'numeric',
  }).format(start)
  return `${date} · ${eventTimeLabel(event)}`
}

export function taskDayKey(task: CalendarTask): string | null {
  if (!task.next_run) return null
  const date = new Date(task.next_run)
  if (Number.isNaN(date.getTime())) return null
  return dateKey(date)
}

export function taskTimeLabel(task: CalendarTask): string {
  if (!task.next_run) return 'No next run'
  const date = new Date(task.next_run)
  if (Number.isNaN(date.getTime())) return 'No next run'
  return new Intl.DateTimeFormat(undefined, {
    hour: 'numeric',
    minute: '2-digit',
  }).format(date)
}

export function eventsByDay(events: CalendarEvent[]): Map<string, CalendarEvent[]> {
  const map = new Map<string, CalendarEvent[]>()
  for (const event of events) {
    for (const key of eventDayKeys(event)) {
      const bucket = map.get(key)
      if (bucket) bucket.push(event)
      else map.set(key, [event])
    }
  }
  return map
}

export function tasksByDay(tasks: CalendarTask[]): Map<string, CalendarTask[]> {
  const map = new Map<string, CalendarTask[]>()
  for (const task of tasks) {
    const key = taskDayKey(task)
    if (!key) continue
    const bucket = map.get(key)
    if (bucket) bucket.push(task)
    else map.set(key, [task])
  }
  return map
}

/** The next `days` days from today that have at least one event or task. */
export function agendaDays(
  events: CalendarEvent[],
  tasks: CalendarTask[],
  days = 30,
  today: Date = new Date()
): AgendaDay[] {
  const byEvent = eventsByDay(events)
  const byTask = tasksByDay(tasks)
  const start = startOfDay(today)
  const out: AgendaDay[] = []
  for (let i = 0; i < days; i += 1) {
    const date = addDays(start, i)
    const key = dateKey(date)
    const dayEvents = byEvent.get(key) ?? []
    const dayTasks = byTask.get(key) ?? []
    if (dayEvents.length === 0 && dayTasks.length === 0) continue
    out.push({ date, key, events: dayEvents, tasks: dayTasks })
  }
  return out
}

export function dayHeading(date: Date): string {
  return new Intl.DateTimeFormat(undefined, {
    weekday: 'long',
    month: 'short',
    day: 'numeric',
  }).format(date)
}
