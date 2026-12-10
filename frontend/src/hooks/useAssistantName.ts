import { createSignal, onMount } from 'solid-js'
import { getAssistantName } from '../services/api'

/**
 * The assistant's own name, for the top-left of a page header.
 *
 * Page headers carry this identity rather than the page's own title — the
 * content says what the page is. Three pages had each written their own fetch
 * for it (one of them a raw `fetch('/assistant/name')`), so it lives here.
 *
 * `fallback` is what shows before the request lands, and if it fails.
 */
export function useAssistantName(fallback = 'Assistant') {
  const [name, setName] = createSignal(fallback)

  onMount(() => {
    void getAssistantName()
      .then((data) => setName(data.name || fallback))
      .catch(() => {
        // Keep the fallback; the name is decoration, not content.
      })
  })

  return name
}
