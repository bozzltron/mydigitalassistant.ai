import { fireEvent, render, screen, waitFor } from '@solidjs/testing-library'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { createTask, deleteTask, getTasks, improveTaskPrompt, runTaskNow, updateTask } from '../../services/api'
import type { Task, TaskRunResult } from '../../types/task'
import TasksPage from './TasksPage'

vi.mock('../../services/api', () => ({
  getTasks: vi.fn(),
  createTask: vi.fn(),
  updateTask: vi.fn(),
  deleteTask: vi.fn(),
  runTaskNow: vi.fn(),
  improveTaskPrompt: vi.fn(),
  // The page menu reads settings to decide whether the Maps entry belongs in the list.
  getSettings: vi.fn(async () => ({ maps_enabled: false })),
}))

function task(over: Partial<Task> = {}): Task {
  return {
    id: 1,
    name: 'briefing',
    description: '',
    schedule_cron: 'daily',
    prompt: 'summarise AI news',
    enabled: true,
    use_max: false,
    last_run: null,
    next_run: '2026-10-16T09:00:00+00:00',
    last_result_summary: null,
    source_type: 'user',
    created_at: '2026-10-15T09:00:00+00:00',
    ...over,
  }
}

describe('TasksPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getTasks).mockResolvedValue([])
  })

  it('says so when there are no tasks', async () => {
    render(() => <TasksPage />)
    await waitFor(() => expect(screen.getByText(/No tasks yet/i)).toBeInTheDocument())
  })

  it('lists a task with its real state', async () => {
    vi.mocked(getTasks).mockResolvedValue([task({ name: 'briefing' })])
    render(() => <TasksPage />)
    expect(await screen.findByText('briefing')).toBeInTheDocument()
    expect(screen.getByText('Daily')).toBeInTheDocument()
  })

  it('shows a paused task as paused', async () => {
    vi.mocked(getTasks).mockResolvedValue([task({ enabled: false, next_run: null })])
    render(() => <TasksPage />)
    expect(await screen.findByText('Paused')).toBeInTheDocument()
  })

  it('edits only the prompt, and sends only the prompt', async () => {
    // The write surface is three fields with three meanings; this pins that an edit
    // cannot quietly carry the state fields too. The server forbids extras
    // (`extra="forbid"`).
    vi.mocked(getTasks).mockResolvedValue([task()])
    vi.mocked(updateTask).mockResolvedValue(task({ prompt: 'new prompt' }))
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    const editor = await screen.findByLabelText('What it runs')
    expect(editor.getAttribute('spellcheck')).toBe('true')
    expect(editor.getAttribute('lang')).toBe('en')
    fireEvent.input(editor, { target: { value: 'new prompt' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(updateTask).toHaveBeenCalled())
    expect(updateTask).toHaveBeenCalledWith(1, { prompt: 'new prompt' })
  })

  it('pauses and resumes through enabled alone', async () => {
    vi.mocked(getTasks).mockResolvedValue([task()])
    vi.mocked(updateTask).mockResolvedValue(task({ enabled: false, next_run: null }))
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    fireEvent.click(await screen.findByRole('button', { name: 'Pause' }))

    await waitFor(() => expect(updateTask).toHaveBeenCalledWith(1, { enabled: false }))
    expect(await screen.findByRole('button', { name: 'Resume' })).toBeInTheDocument()
  })

  it('lets the user pick Max for a task, sending only use_max', async () => {
    // A scheduled run is the cheap place for the big model: nobody waits on the
    // daily tick. The page may flip it, and the payload stays one field.
    vi.mocked(getTasks).mockResolvedValue([task()])
    vi.mocked(updateTask).mockResolvedValue(task({ use_max: true }))
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    fireEvent.click(await screen.findByRole('button', { name: 'Max' }))

    await waitFor(() => expect(updateTask).toHaveBeenCalledWith(1, { use_max: true }))
    const button = await screen.findByRole('button', { name: 'Max' })
    expect(button).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('Model')).toBeInTheDocument()
  })

  it('suggests a rewrite and applies it only when accepted', async () => {
    vi.mocked(improveTaskPrompt).mockResolvedValue({
      critique: 'No time window or source is given.',
      suggestion: 'Each morning at 08:00, check the BBC and summarise what changed.',
    })
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByRole('button', { name: /New task/i }))
    const prompt = screen.getByLabelText('Task prompt') as HTMLTextAreaElement
    fireEvent.input(prompt, { target: { value: 'check the news' } })

    fireEvent.click(screen.getByRole('button', { name: 'Improve prompt' }))
    expect(await screen.findByText('No time window or source is given.')).toBeInTheDocument()
    // The suggestion is shown, not applied: the original is still in the field.
    expect(prompt.value).toBe('check the news')

    fireEvent.click(screen.getByRole('button', { name: 'Accept' }))
    expect(prompt.value).toBe(
      'Each morning at 08:00, check the BBC and summarise what changed.'
    )
  })

  it('leaves the original prompt alone when the suggestion is discarded', async () => {
    vi.mocked(improveTaskPrompt).mockResolvedValue({
      critique: 'Too vague.',
      suggestion: 'A much clearer standing instruction.',
    })
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByRole('button', { name: /New task/i }))
    const prompt = screen.getByLabelText('Task prompt') as HTMLTextAreaElement
    fireEvent.input(prompt, { target: { value: 'original instruction' } })

    fireEvent.click(screen.getByRole('button', { name: 'Improve prompt' }))
    expect(await screen.findByText('Too vague.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }))

    expect(prompt.value).toBe('original instruction')
    expect(screen.queryByText('A much clearer standing instruction.')).toBeNull()
  })

  it('lets the user edit the suggestion before accepting it', async () => {
    vi.mocked(improveTaskPrompt).mockResolvedValue({
      critique: 'Too vague.',
      suggestion: 'Model suggestion.',
    })
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByRole('button', { name: /New task/i }))
    const prompt = screen.getByLabelText('Task prompt') as HTMLTextAreaElement
    fireEvent.input(prompt, { target: { value: 'original' } })

    fireEvent.click(screen.getByRole('button', { name: 'Improve prompt' }))
    await screen.findByText('Too vague.')
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))

    const draft = screen.getByLabelText('Suggested prompt') as HTMLTextAreaElement
    expect(draft.getAttribute('spellcheck')).toBe('true')
    expect(draft.getAttribute('lang')).toBe('en')
    fireEvent.input(draft, { target: { value: 'My edited version.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Accept' }))

    expect(prompt.value).toBe('My edited version.')
  })

  it('creates a task and shows it without a reload', async () => {
    vi.mocked(createTask).mockResolvedValue(task({ name: 'new one', prompt: 'do it' }))
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByRole('button', { name: /New task/i }))
    const name = screen.getByLabelText('Task name')
    const prompt = screen.getByLabelText('Task prompt')
    expect(name.getAttribute('spellcheck')).toBe('true')
    expect(name.getAttribute('lang')).toBe('en')
    expect(prompt.getAttribute('spellcheck')).toBe('true')
    expect(prompt.getAttribute('lang')).toBe('en')
    fireEvent.input(name, { target: { value: 'new one' } })
    fireEvent.input(prompt, { target: { value: 'do it' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create' }))

    await waitFor(() => expect(createTask).toHaveBeenCalledWith('new one', 'do it'))
    // It is in the list *and* open in the detail panel — without a reload, which the
    // call count below pins.
    expect(await screen.findByRole('heading', { name: 'new one' })).toBeInTheDocument()
    expect(getTasks).toHaveBeenCalledTimes(1)
  })

  it('keeps the edit on screen when a save fails', async () => {
    // Regression, reused from the map page: a failed save must not discard what the
    // user typed, and must say that it failed.
    vi.mocked(getTasks).mockResolvedValue([task()])
    vi.mocked(updateTask).mockRejectedValue(new Error('nope'))
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    const editor = await screen.findByLabelText('What it runs')
    fireEvent.input(editor, { target: { value: 'typed but unsaved' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(screen.getByText(/Could not save/i)).toBeInTheDocument())
    expect(screen.getByLabelText('What it runs')).toHaveValue('typed but unsaved')
  })

  it('renders the last run summary as markdown, not its source', async () => {
    vi.mocked(getTasks).mockResolvedValue([
      task({ last_result_summary: '## Findings\n\n- a **bold** item' }),
    ])
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))

    // It is markup now, not characters.
    expect(await screen.findByRole('heading', { name: 'Findings' })).toBeInTheDocument()
    expect(screen.getByText('bold')).toBeInTheDocument()
    expect(screen.queryByText(/## Findings/)).not.toBeInTheDocument()
  })

  it('runs the prompt for real, after saying what it costs', async () => {
    vi.mocked(getTasks).mockResolvedValue([task()])
    vi.mocked(runTaskNow).mockResolvedValue({
      name: 'briefing',
      success: true,
      result_summary: '## fresh result',
    })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }))

    // Declined: nothing ran.
    expect(confirm).toHaveBeenCalled()
    expect(runTaskNow).not.toHaveBeenCalled()

    confirm.mockReturnValue(true)
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
    await waitFor(() => expect(runTaskNow).toHaveBeenCalledWith('briefing'))
    // The list is re-read, because the run moved last_run, the summary and possibly
    // `enabled` — the page does not guess which fields changed.
    await waitFor(() => expect(getTasks).toHaveBeenCalledTimes(2))
    confirm.mockRestore()
  })

  it('says what a run costs before spending it', async () => {
    vi.mocked(getTasks).mockResolvedValue([task({ schedule_cron: 'once' })])
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }))

    // A `once` task disables itself when it runs, so the prompt says so rather than
    // calling this a harmless "test".
    expect(confirm.mock.calls[0][0]).toMatch(/switches itself off/i)
    confirm.mockRestore()
  })

  it('shows progress while the run is in flight', async () => {
    vi.mocked(getTasks).mockResolvedValue([task()])
    let release: (r: TaskRunResult) => void = () => {}
    vi.mocked(runTaskNow).mockReturnValue(new Promise((resolve) => { release = resolve }))
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }))

    // The wait is opaque, so the panel says it is working rather than looking hung,
    // and the controls are locked while it runs.
    expect(await screen.findByText(/Running/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run now' })).toBeDisabled()

    release({ name: 'briefing', success: true, result_summary: 'ok' })
    await waitFor(() => expect(screen.queryByText(/Running/)).not.toBeInTheDocument())
    confirm.mockRestore()
  })

  it('asks before deleting', async () => {
    vi.mocked(getTasks).mockResolvedValue([task()])
    vi.mocked(deleteTask).mockResolvedValue({ status: 'ok' })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    render(() => <TasksPage />)

    fireEvent.click(await screen.findByText('briefing'))
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))

    expect(confirm).toHaveBeenCalled()
    expect(deleteTask).not.toHaveBeenCalled()
    confirm.mockRestore()
  })
})
