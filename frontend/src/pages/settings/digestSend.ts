/**
 * Digest "Send now" against the server's answer (POST /api/digest/send): only
 * status "sent" with no message is a clean send. "sent" with a message is partial,
 * and "generated" means nothing was mailed, so it never reads as sent.
 */
import type { DigestSendResult } from '@/api/client'

/** The addresses in the box: split at commas, semicolons and whitespace. */
export function recipientsFrom(text: string): string[] {
  return text.split(/[\s,;]+/).filter(Boolean)
}

export const MAX_RECIPIENTS = 50

export function sendOutcome(result: DigestSendResult): { text: string; clean: boolean } {
  if (result.status === 'sent' && !result.message) {
    const n = result.recipients_count
    return { text: `Sent to ${n} ${n === 1 ? 'recipient' : 'recipients'}.`, clean: true }
  }
  return { text: result.message || 'Nothing was sent.', clean: false }
}

/** A validation error's sentence, without the validator's own "Value error, ". */
export function refusalText(message: string): string {
  const text = message.replace(/^Value error, /, '')
  return `${text[0]?.toUpperCase() ?? ''}${text.slice(1)}`
}
