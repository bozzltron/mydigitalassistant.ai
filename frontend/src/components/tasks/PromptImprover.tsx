import { createSignal, Show } from 'solid-js'
import { improveTaskPrompt } from '../../services/api'

/**
 * "Improve prompt": a critique and a suggested rewrite for a standing task.
 *
 * The suggestion is never applied on its own. Accept writes it into the caller's
 * field, Edit lets the user change it first, and Discard leaves the original
 * exactly as it was — the decision recorded in the P3 split.
 */
export function PromptImprover(props: {
  prompt: () => string
  onAccept: (suggestion: string) => void
  disabled?: boolean
}) {
  const [busy, setBusy] = createSignal(false)
  const [error, setError] = createSignal('')
  const [result, setResult] = createSignal<{ critique: string; suggestion: string } | null>(null)
  const [draft, setDraft] = createSignal('')
  const [editing, setEditing] = createSignal(false)

  const improve = async () => {
    const prompt = props.prompt().trim()
    if (!prompt || busy()) return
    setBusy(true)
    setError('')
    setResult(null)
    try {
      const suggestion = await improveTaskPrompt(prompt)
      setResult(suggestion)
      setDraft(suggestion.suggestion)
      setEditing(false)
    } catch (e) {
      console.error('[tasks] could not improve the prompt', e)
      setError('Could not suggest an improvement. Try again.')
    } finally {
      setBusy(false)
    }
  }

  const accept = () => {
    const current = result()
    if (!current) return
    props.onAccept(editing() ? draft() : current.suggestion)
    setResult(null)
    setEditing(false)
  }

  const discard = () => {
    setResult(null)
    setEditing(false)
  }

  return (
    <div class="prompt-improver">
      <button
        type="button"
        class="topbar-btn"
        disabled={props.disabled || busy() || !props.prompt().trim()}
        onClick={improve}
      >
        {busy() ? 'Improving…' : 'Improve prompt'}
      </button>

      <Show when={error()}>
        <p class="prompt-improver-error" role="alert">
          {error()}
        </p>
      </Show>

      <Show when={result()}>
        {(current) => (
          <div class="prompt-improver-panel">
            <p class="prompt-improver-critique">{current().critique}</p>
            <Show
              when={editing()}
              fallback={
                <p class="prompt-improver-suggestion">{current().suggestion}</p>
              }
            >
              <textarea
                class="prompt-improver-draft"
                rows="4"
                aria-label="Suggested prompt"
                spellcheck="true"
                lang="en"
                value={draft()}
                onInput={(e) => setDraft(e.currentTarget.value)}
              />
            </Show>
            <div class="prompt-improver-actions">
              <button type="button" class="topbar-btn" onClick={accept}>
                Accept
              </button>
              <Show when={!editing()}>
                <button type="button" class="topbar-btn" onClick={() => setEditing(true)}>
                  Edit
                </button>
              </Show>
              <button type="button" class="topbar-btn" onClick={discard}>
                Discard
              </button>
            </div>
          </div>
        )}
      </Show>
    </div>
  )
}
