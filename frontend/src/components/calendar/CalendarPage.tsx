import { createMemo, createSignal, For, onMount, Show } from 'solid-js'
import {
  getCalendar,
  type CalendarEvent,
  type CalendarResponse,
} from '../../services/api'
import { debug } from '../../services/logger'
import PageMenu from '../ui/PageMenu'
import {
  addMonths,
  agendaDays,
  dayHeading,
  eventTimeLabel,
  eventWhenLabel,
  eventsByDay,
  monthGrid,
  monthLabel,
  taskTimeLabel,
  tasksByDay,
  weekdayLabels,
} from './calendarGrid'
import styles from './CalendarPage.module.css'

const MAX_EVENT_CHIPS = 3
const MAX_TASK_CHIPS = 2

/**
 * `/schedule` — the calendar view over `calendar.ics` plus scheduled tasks.
 *
 * The `.ics` file is the source of truth (P7); this page is read-only. The agent
 * writes events in chat with its file tools, and they appear here on refresh.
 * The page path is `/schedule` because `/calendar` is the API path.
 */
export default function CalendarPage() {
  const [data, setData] = createSignal<CalendarResponse | null>(null)
  const [month, setMonth] = createSignal(new Date())
  const [view, setView] = createSignal<'month' | 'agenda'>('month')
  const [selected, setSelected] = createSignal<CalendarEvent | null>(null)
  const [error, setError] = createSignal('')
  const [loading, setLoading] = createSignal(true)

  const load = async () => {
    setLoading(true)
    setError('')
    try {
      const calendar = await getCalendar()
      setData(calendar)
      debug('[calendar] loaded', calendar.events.length, 'event(s)')
    } catch (e) {
      console.error('[calendar] could not load', e)
      setError(e instanceof Error ? e.message : 'Could not load the calendar.')
    } finally {
      setLoading(false)
    }
  }

  onMount(() => void load())

  const events = () => data()?.events ?? []
  const tasks = () => data()?.tasks ?? []
  const cells = createMemo(() => monthGrid(month()))
  const weeks = createMemo(() => {
    const rows = []
    for (let i = 0; i < cells().length; i += 7) rows.push(cells().slice(i, i + 7))
    return rows
  })
  const byEvent = createMemo(() => eventsByDay(events()))
  const byTask = createMemo(() => tasksByDay(tasks()))
  const agenda = createMemo(() => agendaDays(events(), tasks()))
  const isEmpty = () =>
    !loading() && !error() && events().length === 0 && tasks().length === 0

  const extraCount = (key: string): number =>
    Math.max(0, (byEvent().get(key)?.length ?? 0) - MAX_EVENT_CHIPS) +
    Math.max(0, (byTask().get(key)?.length ?? 0) - MAX_TASK_CHIPS)

  const dayLabel = (date: Date): string =>
    new Intl.DateTimeFormat(undefined, {
      weekday: 'long',
      month: 'long',
      day: 'numeric',
      year: 'numeric',
    }).format(date)

  return (
    <div class={styles.page}>
      <header class={styles.header}>
        <h1>Calendar</h1>
        <div class={styles.controls}>
          <button
            class={styles.iconButton}
            aria-label="Previous month"
            onClick={() => setMonth(addMonths(month(), -1))}
          >
            ‹
          </button>
          <span class={styles.monthLabel} aria-live="polite">
            {monthLabel(month())}
          </span>
          <button
            class={styles.iconButton}
            aria-label="Next month"
            onClick={() => setMonth(addMonths(month(), 1))}
          >
            ›
          </button>
          <button class={styles.textButton} onClick={() => setMonth(new Date())}>
            Today
          </button>
          <div class={styles.viewToggle} role="group" aria-label="Calendar view">
            <button
              class={styles.toggleButton}
              classList={{ [styles.active!]: view() === 'month' }}
              aria-pressed={view() === 'month'}
              onClick={() => setView('month')}
            >
              Month
            </button>
            <button
              class={styles.toggleButton}
              classList={{ [styles.active!]: view() === 'agenda' }}
              aria-pressed={view() === 'agenda'}
              onClick={() => setView('agenda')}
            >
              Agenda
            </button>
          </div>
          <button class={styles.textButton} onClick={() => void load()} disabled={loading()}>
            {loading() ? 'Loading…' : 'Refresh'}
          </button>
        </div>
        <PageMenu />
      </header>

      <Show when={error()}>
        <div class={styles.error} role="alert">
          {error()}
        </div>
      </Show>

      <Show when={data()?.truncated}>
        <p class={styles.notice}>
          Showing the first 2,000 events; the calendar file has more.
        </p>
      </Show>

      <Show when={isEmpty()}>
        <p class={styles.empty}>
          No events yet — ask the assistant to add one to <code>calendar.ics</code>.
        </p>
      </Show>

      <div class={styles.layout}>
        <main class={styles.main}>
          <Show when={view() === 'month'}>
            <div class={styles.month} role="grid" aria-label={monthLabel(month())}>
              <div class={styles.weekdays} role="row">
                <For each={weekdayLabels()}>
                  {(label) => (
                    <div class={styles.weekday} role="columnheader">
                      {label}
                    </div>
                  )}
                </For>
              </div>
              <div class={styles.grid}>
                <For each={weeks()}>
                  {(week) => (
                    <div class={styles.week} role="row">
                      <For each={week}>
                        {(cell) => (
                          <div
                            class={styles.day}
                            classList={{
                              [styles.outside!]: !cell.inMonth,
                              [styles.today!]: cell.isToday,
                            }}
                            role="gridcell"
                            aria-label={dayLabel(cell.date)}
                            aria-current={cell.isToday ? 'date' : undefined}
                          >
                            <div class={styles.dayNumber}>{cell.date.getDate()}</div>
                            <div class={styles.chips}>
                              <For
                                each={(byEvent().get(cell.key) ?? []).slice(
                                  0,
                                  MAX_EVENT_CHIPS
                                )}
                              >
                                {(event) => (
                                  <button
                                    class={styles.eventChip}
                                    classList={{
                                      [styles.allDay!]: event.all_day,
                                      [styles.recurring!]: event.recurring,
                                    }}
                                    title={`${event.summary} · ${eventTimeLabel(event)}`}
                                    onClick={() => setSelected(event)}
                                  >
                                    {event.all_day ? '' : `${eventTimeLabel(event)} `}
                                    {event.summary}
                                    {event.recurring ? ' ↻' : ''}
                                  </button>
                                )}
                              </For>
                              <For
                                each={(byTask().get(cell.key) ?? []).slice(
                                  0,
                                  MAX_TASK_CHIPS
                                )}
                              >
                                {(task) => (
                                  <a
                                    class={styles.taskChip}
                                    classList={{ [styles.disabled!]: !task.enabled }}
                                    href="/tasks"
                                    title={`Scheduled task: ${task.name}`}
                                  >
                                    ◷ {task.name}
                                  </a>
                                )}
                              </For>
                              <Show when={extraCount(cell.key) > 0}>
                                <button class={styles.more} onClick={() => setView('agenda')}>
                                  +{extraCount(cell.key)} more
                                </button>
                              </Show>
                            </div>
                          </div>
                        )}
                      </For>
                    </div>
                  )}
                </For>
              </div>
            </div>
          </Show>

          <Show when={view() === 'agenda'}>
            <Show
              when={agenda().length > 0}
              fallback={<p class={styles.empty}>Nothing scheduled in the next 30 days.</p>}
            >
              <div class={styles.agenda}>
                <For each={agenda()}>
                  {(day) => (
                    <section class={styles.agendaDay}>
                      <h2>{dayHeading(day.date)}</h2>
                      <For each={day.events}>
                        {(event) => (
                          <button
                            class={styles.agendaItem}
                            onClick={() => setSelected(event)}
                          >
                            <span class={styles.agendaTime}>{eventTimeLabel(event)}</span>
                            <span class={styles.agendaTitle}>
                              {event.summary}
                              {event.recurring ? ' ↻' : ''}
                            </span>
                          </button>
                        )}
                      </For>
                      <For each={day.tasks}>
                        {(task) => (
                          <a
                            class={styles.agendaItem}
                            classList={{ [styles.disabled!]: !task.enabled }}
                            href="/tasks"
                          >
                            <span class={styles.agendaTime}>{taskTimeLabel(task)}</span>
                            <span class={styles.agendaTitle}>◷ {task.name}</span>
                          </a>
                        )}
                      </For>
                    </section>
                  )}
                </For>
              </div>
            </Show>
          </Show>
        </main>

        <Show when={selected()}>
          {(event) => (
            <aside class={styles.details} aria-live="polite">
              <div class={styles.detailsHeader}>
                <h2>{event().summary}</h2>
                <button
                  class={styles.close}
                  aria-label="Close event details"
                  onClick={() => setSelected(null)}
                >
                  ×
                </button>
              </div>
              <p class={styles.when}>{eventWhenLabel(event())}</p>
              <Show when={event().location}>
                <p class={styles.meta}>
                  <span class={styles.metaLabel}>Where</span> {event().location}
                </p>
              </Show>
              <Show when={event().description}>
                <p class={styles.description}>{event().description}</p>
              </Show>
              <Show when={event().recurring}>
                <p class={styles.note}>
                  Recurring event — shown once until recurrence expansion lands.
                </p>
              </Show>
              <p class={styles.source}>From {data()?.file}</p>
            </aside>
          )}
        </Show>
      </div>
    </div>
  )
}
