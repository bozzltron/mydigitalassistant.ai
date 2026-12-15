import { createSignal, createEffect, onMount, onCleanup, For, Show, createMemo } from 'solid-js'
import {
  getAlerts,
  getAlertConversationOptions,
  openAlertConversation,
  acknowledgeAlert,
  reopenAlert,
  markAllAlertsAsRead,
  type Alert,
  type AlertConversationOption,
} from '../../services/api'
import { user } from '../../state/user'
import { Modal } from './Modal'
import { BellIcon } from './TopBarIcons'
import styles from './AlertsPanel.module.css'

/**
 * The agent's channel to the user.
 *
 * Alerts are memory of a type, so the set shown here is "things the agent is
 * waiting on" — not a notification log. An alert closes by being *answered*, not
 * by being read, which is why there is no read/unread state: the previous model
 * accumulated 103 unread rows precisely because reading one accomplished nothing.
 *
 * There are two exits, because there are two kinds of alert:
 *
 * - **Acknowledge** — one click, closes it, starts nothing. For the alert that
 *   needs no reply. The backend records `resolved_by = acknowledged` and writes no
 *   episode: an acknowledgement has no content of its own, so inventing a turn for
 *   it would be manufacturing memory. A mis-click is undoable for a few seconds,
 *   because a one-way one-click close is how a triage surface loses trust.
 * - **Discuss…** — choose where to talk about it, and the alert closes when the
 *   conversation moves. The picker defaults to a conversation the user already
 *   has; spawning a thread per alert would fill the conversation list with one-off
 *   threads, which is the inbox problem again.
 */

/** The inline picker is open for one alert at a time. */
type PickerState = {
  alertId: number
} | null

/** How long an acknowledged row stays on screen with its undo. */
const UNDO_WINDOW_MS = 6000

export function AlertsPanel() {
  const [alerts, setAlerts] = createSignal<Alert[]>([])
  const [unreadCount, setUnreadCount] = createSignal(0)
  const [isOpen, setIsOpen] = createSignal(false)
  // `hasLoaded`, not `isLoading`: the 30s poll must not swap the list for a
  // spinner, which read as the alerts flickering away every half minute.
  const [hasLoaded, setHasLoaded] = createSignal(false)
  const [picker, setPicker] = createSignal<PickerState>(null)
  const [options, setOptions] = createSignal<AlertConversationOption[]>([])
  const [optionsLoading, setOptionsLoading] = createSignal(false)
  const [resolvingId, setResolvingId] = createSignal<number | null>(null)
  const [resolveError, setResolveError] = createSignal<string | null>(null)
  /** Alerts closed in this session, still on screen so the undo is reachable. */
  const [acknowledged, setAcknowledged] = createSignal<Set<number>>(new Set())
  /** Undo windows, keyed by alert id, so cleanup can clear a pending one. */
  const undoTimers = new Map<number, number>()

  // Per-component interval ID (not module-level)
  let intervalId: number | null = null

  const fetchAlerts = async () => {
    const u = user()
    if (!u) return

    try {
      const response = await getAlerts(u.id, 200)
      if (response) {
        setAlerts(response.alerts)
        setUnreadCount(response.unread_count)
      }
    } catch (error) {
      console.error('Failed to fetch alerts:', error)
    } finally {
      setHasLoaded(true)
    }
  }

  // `user()` arrives asynchronously, so fetch when it does rather than only once
  // on mount: the mount-time call no-opped before the user was set, and the bell
  // stayed empty until the first 30s tick (which is why a refresh showed nothing).
  createEffect(() => {
    if (user()) void fetchAlerts()
  })

  onMount(() => {
    intervalId = window.setInterval(fetchAlerts, 30000)
  })

  onCleanup(() => {
    if (intervalId !== null) {
      clearInterval(intervalId)
      intervalId = null
    }
    for (const timer of undoTimers.values()) clearTimeout(timer)
    undoTimers.clear()
  })

  /** Toggle the inline conversation picker for an alert. */
  const chooseConversation = async (alert: Alert) => {
    const u = user()
    if (!u) return

    if (picker()?.alertId === alert.id) {
      setPicker(null)
      setResolveError(null)
      return
    }

    setPicker({ alertId: alert.id })
    setResolveError(null)
    setOptionsLoading(true)
    setOptions([])
    try {
      const response = await getAlertConversationOptions(alert.id, u.id)
      setOptions(response.conversations)
    } catch (error) {
      console.error('Failed to load conversations:', error)
    } finally {
      setOptionsLoading(false)
    }
  }

  /**
   * Attach the alert to a conversation and go there.
   *
   * Optimistically removes it from the list: attaching is what resolves it, and the
   * backstop closes the alert as soon as the user replies there. Refetching would
   * also work, but the list is a view of an open set and the item has left it.
   */
  const resolveIn = async (sessionId: string | null) => {
    const u = user()
    const current = picker()
    if (!u || !current) return

    setResolvingId(current.alertId)
    try {
      const result = await openAlertConversation(
        current.alertId,
        u.id,
        sessionId ?? undefined
      )
      setAlerts((prev) => prev.filter((a) => a.id !== current.alertId))
      setUnreadCount((prev) => Math.max(0, prev - 1))
      setPicker(null)
      // Hand the chosen conversation to the chat. The message is the alert being
      // raised where the user can answer it; nothing is sent automatically.
      window.dispatchEvent(
        new CustomEvent('open-conversation', {
          detail: { sessionId: result.session_id, seeded: result.seeded },
        })
      )
      setIsOpen(false)
    } catch (error) {
      console.error('Failed to resolve alert:', error)
      setResolveError(
        'Could not open that conversation. The alert is still here — pick another, or try again.'
      )
    } finally {
      setResolvingId(null)
    }
  }

  /**
   * Close an alert without opening a conversation.
   *
   * The row stays for a few seconds in an acknowledged state rather than vanishing,
   * so the undo is where the user is looking. It is dropped from the list on a
   * timer; a refetch during that window cannot resurrect it, because the backend has
   * already moved it out of the open set.
   */
  const acknowledge = async (alert: Alert) => {
    const u = user()
    if (!u) return

    setResolvingId(alert.id)
    setResolveError(null)
    try {
      await acknowledgeAlert(alert.id, u.id)
      setAcknowledged((prev) => new Set(prev).add(alert.id))
      setUnreadCount((prev) => Math.max(0, prev - 1))
      const timer = window.setTimeout(() => dropAcknowledged(alert.id), UNDO_WINDOW_MS)
      undoTimers.set(alert.id, timer)
    } catch (error) {
      console.error('Failed to acknowledge alert:', error)
      setResolveError('Could not acknowledge that alert. It is still here — try again.')
    } finally {
      setResolvingId(null)
    }
  }

  /** Remove an acknowledged row once its undo window has passed. */
  const dropAcknowledged = (alertId: number) => {
    const timer = undoTimers.get(alertId)
    if (timer !== undefined) {
      clearTimeout(timer)
      undoTimers.delete(alertId)
    }
    setAlerts((prev) => prev.filter((a) => a.id !== alertId))
    setAcknowledged((prev) => {
      const next = new Set(prev)
      next.delete(alertId)
      return next
    })
  }

  const undoAcknowledge = async (alert: Alert) => {
    const u = user()
    if (!u) return

    const timer = undoTimers.get(alert.id)
    if (timer !== undefined) {
      clearTimeout(timer)
      undoTimers.delete(alert.id)
    }
    try {
      await reopenAlert(alert.id, u.id)
      setAcknowledged((prev) => {
        const next = new Set(prev)
        next.delete(alert.id)
        return next
      })
      setUnreadCount((prev) => prev + 1)
    } catch (error) {
      console.error('Failed to reopen alert:', error)
      setResolveError('Could not undo that. The alert is still closed.')
    }
  }

  const resolveAll = async () => {
    const u = user()
    if (!u) return

    try {
      await markAllAlertsAsRead(u.id)
      setAlerts([])
      setUnreadCount(0)
    } catch (error) {
      console.error('Failed to resolve all alerts:', error)
    }
  }

  const formatDate = (dateStr: string | null) => {
    if (!dateStr) return ''
    try {
      return new Date(dateStr).toLocaleString('en-US', {
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
      })
    } catch {
      return dateStr
    }
  }

  const getSeverityClass = (severity: string) => {
    switch (severity) {
      case 'warning': return 'alert-warning'
      case 'important': return 'alert-important'
      default: return 'alert-info'
    }
  }

  /**
   * Icons are inline SVG, not emoji — the project's UI standard. Emoji render
   * differently per platform and cannot inherit `currentColor`.
   */
  const TypeIcon = (props: { type: string }) => {
    const path = createMemo(() => {
      switch (props.type) {
        case 'task_alert':
          // bell-alert
          return 'M12 2a7 7 0 0 0-7 7v4l-1.5 3h17L19 13V9a7 7 0 0 0-7-7Zm0 20a3 3 0 0 0 3-3H9a3 3 0 0 0 3 3Z'
        case 'correction':
          // pencil
          return 'M3 17.25V21h3.75L17.8 9.94l-3.75-3.75L3 17.25ZM20.7 7.04a1 1 0 0 0 0-1.41l-2.34-2.34a1 1 0 0 0-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83Z'
        default:
          // circle-info
          return 'M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm1 15h-2v-6h2v6Zm0-8h-2V7h2v2Z'
      }
    })
    return (
      <svg class={styles.typeIcon} viewBox="0 0 24 24" aria-hidden="true">
        <path d={path()} fill="currentColor" />
      </svg>
    )
  }

  const humanType = (type: string) => type.replace(/_/g, ' ')

  return (
    <>
      {/* Nothing waiting, nothing to press. The bell used to sit in the row permanently
          and open an empty panel — an entry point to "Nothing waiting" is a worse
          affordance than no entry point. It appears as soon as the 30s poll sees
          something, so an alert raised while you are reading still surfaces.

          Gated on `hasLoaded()` as well as the list, so the button does not flash in
          and out while the first read is in flight. */}
      <Show when={hasLoaded() && alerts().length > 0}>
        <button
          class="topbar-btn"
          classList={{ 'has-alerts': unreadCount() > 0 }}
          onClick={() => setIsOpen(true)}
          aria-label={
            unreadCount() > 0
              ? `For You (${unreadCount()} waiting)`
              : 'For You'
          }
        >
          <BellIcon />
          <Show when={unreadCount() > 0}>
            <span class={styles.unreadBadge}>{unreadCount()}</span>
          </Show>
          <span class={styles.alertsLabel}>For You</span>
        </button>
      </Show>

      <Modal
        isOpen={isOpen()}
        onClose={() => {
          setIsOpen(false)
          setPicker(null)
          setResolveError(null)
        }}
        title="For You"
        size="large"
      >
        <div class={styles.alertsPanel}>
          <div class={styles.alertsHeader}>
            <h3>Things I want to tell you</h3>
            <Show when={unreadCount() > 0}>
              <button class={styles.markAllReadBtn} onClick={resolveAll}>
                Acknowledge all
              </button>
            </Show>
          </div>

          <Show when={resolveError()}>
            <p class={styles.resolveError} role="alert">
              {resolveError()}
            </p>
          </Show>

          <Show when={!hasLoaded()}>
            <div class={styles.loading}>Loading…</div>
          </Show>

          <Show when={hasLoaded() && alerts().length === 0}>
            <div class={styles.empty}>
              <p>Nothing waiting</p>
              <p class={styles.emptyHint}>
                Things land here when I learn something while you're away
              </p>
            </div>
          </Show>

          <Show when={hasLoaded() && alerts().length > 0}>
            <div class={styles.alertsList}>
              <For each={alerts()}>
                {(alert: Alert) => (
                  <div
                    class={`${styles.alertItem} ${getSeverityClass(alert.severity)}`}
                    classList={{
                      [styles.isAcknowledged as string]: acknowledged().has(alert.id),
                    }}
                  >
                    <div class={styles.alertContent}>
                      <div class={styles.alertHeader}>
                        <span class={styles.alertType}>
                          <TypeIcon type={alert.type} />
                          {humanType(alert.type)}
                        </span>
                        <span class={styles.alertTime}>
                          {formatDate(alert.created_at)}
                        </span>
                      </div>
                      {/* The question, not the report: `alert.message` is the whole
                          task output and read as a wall of text here. */}
                      <div class={styles.alertTitle}>{alert.title}</div>
                    </div>
                    <div class={styles.alertActions}>
                      <Show
                        when={acknowledged().has(alert.id)}
                        fallback={
                          <>
                            <button
                              class={styles.readBtn}
                              onClick={() => acknowledge(alert)}
                              disabled={resolvingId() === alert.id}
                              title="Close this alert. Nothing is sent."
                            >
                              Acknowledge
                            </button>
                            <button
                              class={styles.discussBtn}
                              onClick={() => chooseConversation(alert)}
                              disabled={resolvingId() === alert.id}
                              title="Pick a conversation to settle this in"
                            >
                              {picker()?.alertId === alert.id ? 'Cancel' : 'Discuss…'}
                            </button>
                          </>
                        }
                      >
                        <span class={styles.acknowledgedLabel}>Acknowledged</span>
                        <button
                          class={styles.undoBtn}
                          onClick={() => undoAcknowledge(alert)}
                        >
                          Undo
                        </button>
                      </Show>
                    </div>

                    {/* One question, then the conversation selector inline --
                        no second modal, no wall of text. */}
                    <Show when={picker()?.alertId === alert.id}>
                      <div class={styles.inlinePicker}>
                        <p class={styles.pickerHint}>
                          Pick the conversation to settle this in.
                          <Show when={options().length === 0 && !optionsLoading()}>
                            {' '}
                            You have no other conversations, so this will start one.
                          </Show>
                        </p>
                        <Show when={optionsLoading()}>
                          <div class={styles.loading}>Loading conversations...</div>
                        </Show>
                        <Show when={!optionsLoading()}>
                          <div class={styles.optionsList}>
                            <For each={options()}>
                              {(option) => (
                                <button
                                  class={styles.optionItem}
                                  onClick={() => resolveIn(option.session_id)}
                                  disabled={resolvingId() !== null}
                                >
                                  <span class={styles.optionName}>{option.name}</span>
                                  <span class={styles.optionMeta}>
                                    {option.message_count} message
                                    {option.message_count === 1 ? '' : 's'}
                                    <Show when={option.last_activity}>
                                      {' · '}
                                      {formatDate(option.last_activity)}
                                    </Show>
                                  </span>
                                </button>
                              )}
                            </For>
                            <button
                              class={`${styles.optionItem} ${styles.optionNew}`}
                              onClick={() => resolveIn(null)}
                              disabled={resolvingId() !== null}
                            >
                              <span class={styles.optionName}>New conversation</span>
                              <span class={styles.optionMeta}>
                                Starts a thread just for this alert
                              </span>
                            </button>
                          </div>
                        </Show>
                      </div>
                    </Show>
                  </div>
                )}
              </For>
              {/* The badge counts every open alert; the list is capped. When the
                  two disagree, say so rather than showing a shorter list under a
                  larger number and leaving the user to wonder where the rest
                  went. */}
              <Show when={unreadCount() > alerts().length}>
                <p class={styles.truncationNote}>
                  Showing {alerts().length} of {unreadCount()} waiting
                </p>
              </Show>
            </div>
          </Show>
        </div>
      </Modal>
    </>
  )
}

export default AlertsPanel
