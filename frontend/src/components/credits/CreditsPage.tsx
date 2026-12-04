import { createSignal, For, onMount } from 'solid-js'
import PageMenu from '../ui/PageMenu'
import { getAssistantName } from '../../services/api'
import creditsData from '../../generated/credits.json'

interface CreditEntry {
  name: string
  version: string
  license: string
  url: string
}

interface CreditsData {
  frontend: CreditEntry[]
  backend: CreditEntry[]
  images: CreditEntry[]
  services: CreditEntry[]
}

const data = creditsData as CreditsData

/**
 * The projects this assistant is built on.
 *
 * The list is generated from the manifests (`scripts/generate_credits.py`) and a
 * test fails when the committed file goes stale, so this page cannot quietly
 * credit a dependency the app dropped or miss one it added. A license that the
 * package metadata does not record is shown as "unknown" — never guessed.
 */
export default function CreditsPage() {
  // Same top-left identity as every other page: the assistant's own name, not
  // the page's title. The content says what the page is.
  const [agentName, setAgentName] = createSignal('Assistant')

  onMount(() => {
    void getAssistantName()
      .then((nameData) => setAgentName(nameData.name || 'Assistant'))
      .catch(() => {})
  })

  const sections: Array<[string, CreditEntry[]]> = [
    ['The interface', data.frontend],
    ['The backend', data.backend],
    ['Container images', data.images],
    ['Services and tools', data.services],
  ]

  return (
    <div class="credits-page">
      <header class="credits-header">
        <h1 id="agent-name">{agentName()}</h1>
        <PageMenu />
      </header>

      <main class="credits-content">
        <p class="credits-intro">
          This assistant is assembled from open-source work. Each project below
          is listed with the version it is declared at and the license its own
          package records. Where no license could be read, the entry says
          “unknown” rather than guessing.
        </p>

        <For each={sections}>
          {([title, entries]) => (
            <section class="credits-section">
              <h2>{title}</h2>
              <ul class="credits-list">
                <For each={entries}>
                  {(entry) => (
                    <li class="credits-entry">
                      {entry.url ? (
                        <a
                          class="credits-name"
                          href={entry.url}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          {entry.name}
                        </a>
                      ) : (
                        <span class="credits-name">{entry.name}</span>
                      )}
                      <span class="credits-version">{entry.version}</span>
                      <span class="credits-license">{entry.license}</span>
                    </li>
                  )}
                </For>
              </ul>
            </section>
          )}
        </For>
      </main>
    </div>
  )
}
