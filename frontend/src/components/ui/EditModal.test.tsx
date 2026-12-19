import { render, screen } from '@solidjs/testing-library'
import { describe, it, expect, vi } from 'vitest'
import { EditModal } from './EditModal'

describe('EditModal', () => {
  it('asks for native prose spelling help on the conversation title', () => {
    render(() => (
      <EditModal
        isOpen={true}
        onClose={vi.fn()}
        onSave={vi.fn()}
        sessionId="s1"
        currentTitle="Morning plan"
      />
    ))
    const input = screen.getByPlaceholderText('Conversation name')
    expect(input.getAttribute('spellcheck')).toBe('true')
    expect(input.getAttribute('lang')).toBe('en')
  })
})
