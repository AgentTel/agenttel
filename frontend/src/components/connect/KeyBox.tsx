import { Button } from '@/ui'
import { copyWithToast } from '@/lib/clipboard'

/**
 * An ingest key you can copy, on one line that scrolls sideways when it can't fit.
 * Shown only where the key may be: to an admin, while the server still reveals it.
 */
export function KeyBox({ value, label = 'ingest key' }: { value: string; label?: string }) {
  return (
    <div className="flex max-w-[560px] items-center gap-2 rounded-lg border border-line bg-surface-2 py-1.5 pl-2.5 pr-1.5">
      <code
        aria-label={label}
        className="min-w-0 flex-1 overflow-x-auto whitespace-nowrap font-mono text-[12.5px] text-text [scrollbar-width:thin]"
      >
        {value}
      </code>
      <Button size="sm" onClick={() => void copyWithToast(value, label)}>
        Copy
      </Button>
    </div>
  )
}
