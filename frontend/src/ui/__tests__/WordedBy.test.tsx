import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { WordedBy } from '../WordedBy'
import { cardWordedBy } from '../../components/decisions/ProposalDecision'
import type { SloProposalInfo } from '../../api/client'

describe('WordedBy', () => {
  it('says the LLM wrote it, and that the decision is still the rules', () => {
    render(<WordedBy by="model" />)
    const label = screen.getByText('written by the LLM')
    expect(label).toHaveAttribute('title', "The LLM wrote this text from what the agent's rules decided. The decision is the rules'.")
  })

  it('says the rules wrote it', () => {
    render(<WordedBy by="rules" />)
    expect(screen.getByText('written by its rules')).toHaveAttribute('data-worded-by', 'rules')
  })

  it('says nothing when nobody said, or for a value it does not know', () => {
    const { container } = render(
      <>
        <WordedBy by={null} />
        <WordedBy by={undefined} />
        <WordedBy by={'guess' as never} />
      </>,
    )
    expect(container).toBeEmptyDOMElement()
  })

  it("reads a card's proposals: the LLM where it wrote any, else the rules where they said, else nothing", () => {
    const p = (worded_by: SloProposalInfo['worded_by']) => ({ worded_by }) as SloProposalInfo
    expect(cardWordedBy([p('rules'), p('model')])).toBe('model')
    expect(cardWordedBy([p('rules'), p(null)])).toBe('rules')
    expect(cardWordedBy([p(null), p(undefined)])).toBeNull()
  })
})
