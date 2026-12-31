import { cn } from '@/lib/utils'
import type { WordedBy as WordedByValue } from '@/api/client'

/** Who wrote a card's words, in the card's meta line. The decision is always the agent's rules'; an LLM only words it. */
export const WORDED_BY_LABEL: Record<WordedByValue, string> = {
  rules: 'written by its rules',
  model: 'written by the LLM',
}

const WORDED_BY_TITLE: Record<WordedByValue, string> = {
  rules: "The agent's built-in rules wrote this text.",
  model: "The LLM wrote this text from what the agent's rules decided. The decision is the rules'.",
}

/** Says who wrote what a person reads: the agent's rules or the LLM. Nothing when nobody said (a card from before). */
export function WordedBy({ by, className }: { by: WordedByValue | null | undefined; className?: string }) {
  if (by !== 'rules' && by !== 'model') return null
  return (
    <span className={cn('whitespace-nowrap', className)} title={WORDED_BY_TITLE[by]} data-worded-by={by}>
      {WORDED_BY_LABEL[by]}
    </span>
  )
}
