import { render, screen } from '@solidjs/testing-library'
import { describe, expect, it } from 'vitest'
import PageHeader from './PageHeader'

describe('PageHeader', () => {
  it('puts the title and its controls on the left, the menu last on the right', () => {
    render(() => (
      <PageHeader title="Calendar" left={<span>left-control</span>}>
        <button>action</button>
      </PageHeader>
    ))

    const header = document.querySelector('.page-header')!
    const left = header.querySelector('.header-left')!
    const right = header.querySelector('.header-right') as HTMLElement

    expect(left.querySelector('h1')?.textContent).toBe('Calendar')
    expect(left.textContent).toContain('left-control')
    expect(right.textContent).toContain('action')
    // The menu is the last thing on the right, never between the title and the
    // page's own controls.
    expect(right.lastElementChild?.querySelector('[aria-label="Pages"]')).not.toBeNull()
  })

  it('renders the title only when the page has no controls', () => {
    render(() => <PageHeader title="Files" />)

    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Files')
    expect(document.querySelector('.header-left')?.children).toHaveLength(1)
  })
})
