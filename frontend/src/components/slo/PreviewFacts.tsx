import type { ReactNode } from 'react'
import type { SloPreview } from '@/api/client'
import { formatBudgetLeft, formatCoverage, formatSli, formatWhen } from '@/lib/format'
import { StatusPill } from '@/ui'
import { previewSpan } from './sloForm'
import { alertName, tooFewRequests } from './sloText'

/**
 * What a typed target would measure now, after the sentence saying what it allows: the SLI against it, the budget left
 * and the status that gives, and any alert that would fire. Modify target and Create SLO both say it.
 */
export function PreviewFacts({
  windowDays,
  preview,
  threshold,
  warningsStart = false,
}: {
  windowDays: number
  preview: SloPreview
  /** Latency only: "250 ms". */
  threshold: string | null
  /** While warming up, also say when budget warnings start. */
  warningsStart?: boolean
}) {
  if (!preview.has_data && tooFewRequests(preview.status_reason)) {
    return <> Too few requests in {windowDays} days to measure, so there is nothing to compare.</>
  }
  if (!preview.has_data) return <> No requests in {windowDays} days, so there is nothing to compare.</>
  const share: ReactNode = threshold
    ? `Over the window, ${formatSli(preview)} were under ${threshold}, so`
    : `At the current SLI of ${formatSli(preview)},`
  const firing = preview.firing_rows[0]
  const coverage = formatCoverage(preview.covered_from, windowDays)
  const measured = preview.warming_up ? `Budget measured over ${previewSpan(preview, windowDays)}.` : coverage ? `Budget ${coverage.text.charAt(0).toLowerCase()}${coverage.text.slice(1)}.` : null
  return (
    <>
      {' '}
      {share}{' '}
      {preview.budget_remaining != null && preview.budget_remaining > 0 ? (
        <>
          <b className="font-semibold text-text">{formatBudgetLeft(preview.budget_remaining)}</b> of the budget would be left
        </>
      ) : (
        'the budget would already be spent'
      )}
      {preview.status && (
        <>
          : <StatusPill status={preview.status} className="align-middle" />
        </>
      )}
      {firing && <> The {alertName(firing)} would fire.</>}
      {preview.low_traffic && <> Too few requests to act on, so no warning or freeze follows.</>}
      {warningsStart && preview.warming_up_until && <> Budget warnings start {formatWhen(preview.warming_up_until)}.</>}
      {measured && <span className="mt-0.5 block text-xs text-text-3">{measured}</span>}
    </>
  )
}
