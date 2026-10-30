import { Button } from '@/ui'
import { copyWithToast } from '@/lib/clipboard'
import { snippetText, type SnippetPart } from '@/lib/otlp-snippets'

/**
 * A setup snippet with Copy. The values filled in for you (this server's address,
 * the key, the service name) are highlighted; long lines scroll inside the box,
 * never the page.
 */
export function Snippet({ parts, label, copyText }: {
  parts: SnippetPart[]
  label: string
  /** What Copy copies, when the snippet shows something else (a masked key). */
  copyText?: string
}) {
  return (
    <div className="relative">
      <pre
        // Scrolls sideways: focusable so the keyboard can scroll it too
        tabIndex={0}
        aria-label={label}
        // On a phone the first line starts under Copy, so no line runs beneath it
        className="m-0 overflow-x-auto whitespace-pre rounded-lg border border-line bg-surface-2 pb-2.5 pl-3 pr-3 pt-[38px] sm:pr-[76px] sm:pt-2.5 font-mono text-xs leading-[1.65] text-text focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
      >
        {parts.map((part, i) => {
          if (typeof part === 'string') return part
          if (part.kind === 'comment') {
            return (
              <span key={i} className="text-text-3">
                {part.text}
              </span>
            )
          }
          return (
            <mark key={i} className="rounded-[3px] bg-accent-soft px-0.5 text-accent-text">
              {part.text}
            </mark>
          )
        })}
      </pre>
      <Button
        size="sm"
        className="absolute right-1.5 top-1.5"
        aria-label={`Copy the ${label}`}
        onClick={() => void copyWithToast(copyText ?? snippetText(parts), label)}
      >
        Copy
      </Button>
    </div>
  )
}
