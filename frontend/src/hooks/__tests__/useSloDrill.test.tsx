import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ok, refused, stubApi, type ApiStub, type StubHandler, type StubResponse } from '@/test/apiStub'
import { AS_OF, Q, at, auditRow, bars, breakdown, chartSeries, iso, newestErrors, paymentsSlo, requestPage, serveDrill } from '@/test/drillFixtures'
import type { PageDeploys } from '../useDrillContext'
import { useSloDrill, type SloDrillInput } from '../useSloDrill'

// On a bucket still filling up, the figures and the request list read the same window at the same as_of, a moment
// apart: a span stored in between makes the list count more than the figures, "Showing 7 of 6". A list read that does
// reads the figures again, once, at the same pin, and never the chart; until they're in, the list waits as it loads,
// so no render shows more rows than its "of N". A closed bucket keeps its own path:
// the chart read again, once a panel.

const NO_PAGE_DEPLOYS: PageDeploys = { data: undefined, pending: false, from: 0, to: 0, readAt: 0 }
/** The last bucket, 16:00, still filling up at the chart's as_of. */
const live = at(12, 16)

let api: ApiStub
const refetchChart = vi.fn()

/** The live bucket's figures, `bad` of its 830 requests. */
const figures = (bad: number) =>
  breakdown({
    from: iso(live),
    to: iso(AS_OF),
    in_progress: true,
    figures: { total: 830, errors: bad, bad, sli: 1 - bad / 830, burn_rate: bad / 830 / 0.005, p99_ms: 300 },
    by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(live, 60, [bad, 0, 0]) },
  })
/** The live bucket's list: `rows` of the `matched` it counts, its By status adding up to them. */
const listed = (matched: number, rows = matched, hasMore = false) =>
  ok(
    requestPage({
      from: iso(live),
      to: iso(AS_OF),
      matched,
      spans: newestErrors(AS_OF, rows),
      stored: { spans: matched, weight: matched, capped: false },
      groups: { by: 'status', rows: [{ scheme: 'http', code: 502, spans: matched, weight: matched }], unattributed: null },
    }),
    { limit: rows, has_more: hasMore },
  )
/** Each read answered in turn, the last answer again after; an answer can be one the test gives later. */
const inTurn =
  (...answers: (StubResponse | Promise<StubResponse>)[]): StubHandler =>
  () =>
    answers[Math.min(api.callsTo('GET /api/slos/:id/breakdown').length, answers.length) - 1] as StubResponse | Promise<StubResponse>
/** A read's answer the test gives when it says. */
function later() {
  let give!: (answer: StubResponse) => void
  const answer = new Promise<StubResponse>(resolve => (give = resolve))
  return { answer, give: (a: StubResponse) => act(async () => give(a)) }
}

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

/**
 * The panel's reads on the bucket from `from`, every render kept: the rows the list shows and the figure its "of N"
 * reads, as Requests draws them (`rows` null while the list shows none), whether the list's own read is in (`listIn`,
 * not a placeholder), and whether the figures are loading (`fetching`).
 */
function drill(from = live, over: Partial<SloDrillInput> = {}) {
  const input: SloDrillInput = { slo: paymentsSlo, series: chartSeries(), from, to: from + Q, pageDeploys: NO_PAGE_DEPLOYS, refetchChart, ...over }
  const renders: { rows: number | null; of: number | null; loadingMore: boolean; listIn: boolean; fetching: boolean }[] = []
  const view = renderHook(
    () => {
      const d = useSloDrill(input)
      renders.push({
        rows: d.requests.list.data?.page.spans.length ?? null,
        of: d.breakdown.data?.figures.bad ?? null,
        loadingMore: d.requests.list.loadingMore,
        listIn: d.requests.query.data != null && !d.requests.query.isPlaceholderData,
        fetching: d.breakdown.isFetching,
      })
      return d
    },
    { wrapper },
  )
  return { ...view, renders }
}
const figureReads = () => api.callsTo('GET /api/slos/:id/breakdown').map(c => c.query.toString())
/** Lets every read already answered come in. */
const settle = () => act(async () => new Promise(resolve => setTimeout(resolve, 0)))

beforeEach(() => {
  api = stubApi()
  refetchChart.mockReset()
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('useSloDrill: a bucket still filling up whose list counts more than its figures', () => {
  it('reads the figures again once, at the same pin, never the chart; the list waits as it loads, and no render shows more rows than its "of N"', async () => {
    const again = later()
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figures(6)), again.answer), requests: () => listed(7) } })
    const { result, renders } = drill()
    await waitFor(() => expect(figureReads()).toHaveLength(2))
    // The second read is the first's: the same window, filters and as_of
    const [first, second] = figureReads()
    expect(second).toBe(first)
    expect(new URLSearchParams(second).get('as_of')).toBe(iso(AS_OF))
    // While it's on its way: the list is in, but shows nothing yet, loading; the figures stay as they were, not loading
    // (checked at every render below)
    expect(result.current.requests.query.data?.page.matched).toBe(7)
    expect(result.current.requests.list).toEqual({ data: undefined, loadingMore: false })
    expect(result.current.breakdown.data?.figures.bad).toBe(6)
    await again.give(ok(figures(7)))
    await waitFor(() => expect(result.current.requests.list.data?.page.spans).toHaveLength(7))
    expect(result.current.breakdown.data?.figures.bad).toBe(7)
    await settle()
    expect(figureReads()).toHaveLength(2)
    expect(api.callsTo('GET /api/slos/:id/bad-requests')).toHaveLength(1)
    expect(refetchChart).not.toHaveBeenCalled()
    // Every render: never more rows shown than the figure they're of
    const shown = renders.filter(r => r.rows != null)
    expect(shown.length).toBeGreaterThan(0)
    for (const r of shown) expect(r.rows).toBeLessThanOrEqual(r.of as number)
    // Every render once the figures are in, 6 and then 7: never loading, so the figures read again went in place, with
    // no placeholder
    const withFigures = renders.filter(r => r.of != null)
    expect(new Set(withFigures.map(r => r.of))).toEqual(new Set([6, 7]))
    for (const r of withFigures) expect(r.fetching).toBe(false)
  })

  it('the figures read again still counting fewer: no third read; the list shows as it is', async () => {
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figures(6))), requests: () => listed(7) } })
    const { result } = drill()
    await waitFor(() => expect(result.current.requests.list.data?.page.spans).toHaveLength(7))
    await settle()
    expect(figureReads()).toHaveLength(2)
    expect(result.current.breakdown.data?.figures.bad).toBe(6)
    expect(refetchChart).not.toHaveBeenCalled()
  })

  it('Show more: a longer list counting more reads the figures once more, the shorter list loading more until they’re in', async () => {
    const third = later()
    serveDrill(api, {
      [live]: {
        breakdown: inTurn(ok(figures(20)), ok(figures(21)), third.answer),
        requests: req => (req.query.get('limit') === '20' ? listed(21, 20, true) : listed(24)),
      },
    })
    const { result, renders } = drill()
    // The first list, 20 of 21, read the figures again: 21
    await waitFor(() => expect(result.current.requests.list.data?.page.spans).toHaveLength(20))
    expect(result.current.breakdown.data?.figures.bad).toBe(21)
    expect(figureReads()).toHaveLength(2)
    act(() => result.current.requests.showMore())
    await waitFor(() => expect(figureReads()).toHaveLength(3))
    // The longer list is in, counting 24: the shorter one still shows, loading more, until the figures are
    expect(result.current.requests.query.data?.page.spans).toHaveLength(24)
    expect(result.current.requests.list.data?.page.spans).toHaveLength(20)
    expect(result.current.requests.list.loadingMore).toBe(true)
    await third.give(ok(figures(24)))
    await waitFor(() => expect(result.current.requests.list.data?.page.spans).toHaveLength(24))
    expect(result.current.requests.list.loadingMore).toBe(false)
    expect(result.current.breakdown.data?.figures.bad).toBe(24)
    await settle()
    expect(figureReads()).toHaveLength(3)
    expect(new Set(figureReads()).size).toBe(1)
    expect(refetchChart).not.toHaveBeenCalled()
    for (const r of renders.filter(r => r.rows != null)) expect(r.rows).toBeLessThanOrEqual(r.of as number)
  })

  it('figures counting as many as the list, or more, are left as they are: nothing read again', async () => {
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figures(7))), requests: () => listed(7) } })
    const same = drill()
    await waitFor(() => expect(same.result.current.requests.list.data?.page.spans).toHaveLength(7))
    await settle()
    expect(figureReads()).toHaveLength(1)
    same.unmount()

    api = stubApi()
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figures(9))), requests: () => listed(7) } })
    const more = drill()
    await waitFor(() => expect(more.result.current.requests.list.data?.page.spans).toHaveLength(7))
    await settle()
    expect(figureReads()).toHaveLength(1)
    expect(refetchChart).not.toHaveBeenCalled()
  })

  it('a list counting more by no more than rounding, 7 against figures of 6.6, is left as it is: nothing read again, the list never held', async () => {
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figures(6.6))), requests: () => listed(7) } })
    const { result, renders } = drill()
    await waitFor(() => expect(result.current.requests.list.data?.page.spans).toHaveLength(7))
    await settle()
    expect(figureReads()).toHaveLength(1)
    expect(api.callsTo('GET /api/slos/:id/bad-requests')).toHaveLength(1)
    expect(result.current.breakdown.data?.figures.bad).toBe(6.6)
    expect(refetchChart).not.toHaveBeenCalled()
    // Every render with the list's own read in shows it, its 7 rows: never held for figures read again
    const listIn = renders.filter(r => r.listIn)
    expect(listIn.length).toBeGreaterThan(0)
    for (const r of listIn) expect(r.rows).toBe(7)
  })

  it('the figures read again failing: the list’s rows show, and it says the figures failed; nothing more is read until asked', async () => {
    const third = later()
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figures(6)), refused(400, 'Bad range'), refused(400, 'Bad range'), third.answer), requests: () => listed(7) } })
    const { result } = drill()
    await waitFor(() => expect(result.current.requests.list.data?.page.spans).toHaveLength(7))
    await settle()
    expect(figureReads()).toHaveLength(2)
    expect(result.current.requests.figures).toBe('failed')
    expect(result.current.breakdown.isError).toBe(false)
    expect(result.current.breakdown.data?.figures.bad).toBe(6)
    // Try again, failing again: as before it
    act(() => result.current.requests.retryFigures())
    expect(result.current.requests.figures).toBe('reading')
    expect(result.current.requests.list.data?.page.spans).toHaveLength(7)
    await waitFor(() => expect(result.current.requests.figures).toBe('failed'))
    expect(figureReads()).toHaveLength(3)
    // And again, coming in: the list has its "of N" back. Every read at the same pin
    act(() => result.current.requests.retryFigures())
    await waitFor(() => expect(figureReads()).toHaveLength(4))
    await third.give(ok(figures(7)))
    await waitFor(() => expect(result.current.requests.figures).toBeNull())
    expect(result.current.breakdown.data?.figures.bad).toBe(7)
    expect(new Set(figureReads()).size).toBe(1)
    expect(refetchChart).not.toHaveBeenCalled()
  })

  it('Try again pressed with a longer list on its way, the two reads of the figures answering in the other order: the newer one’s stay', async () => {
    const [tryAgain, longer] = [later(), later()]
    serveDrill(api, {
      [live]: {
        breakdown: inTurn(ok(figures(20)), refused(400, 'Bad range'), tryAgain.answer, longer.answer),
        requests: req => (req.query.get('limit') === '20' ? listed(21, 20, true) : listed(24)),
      },
    })
    const { result } = drill()
    await waitFor(() => expect(result.current.requests.figures).toBe('failed'))
    act(() => result.current.requests.retryFigures())
    await waitFor(() => expect(figureReads()).toHaveLength(3))
    act(() => result.current.requests.showMore())
    await waitFor(() => expect(figureReads()).toHaveLength(4))
    await longer.give(ok(figures(24)))
    await waitFor(() => expect(result.current.requests.list.data?.page.spans).toHaveLength(24))
    await tryAgain.give(ok(figures(21)))
    await settle()
    expect(result.current.breakdown.data?.figures.bad).toBe(24)
    expect(result.current.requests.figures).toBeNull()
  })

  it('the figures read again refused as out of date: the chart is read again, once', async () => {
    const stale = refused(422, 'This chart is out of date. Reload it.')
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figures(6)), stale), requests: () => listed(7) } })
    const { result } = drill()
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    expect(result.current.requests.figures).toBe('failed')
    act(() => result.current.requests.retryFigures())
    await waitFor(() => expect(result.current.requests.figures).toBe('failed'))
    expect(figureReads()).toHaveLength(3)
    expect(refetchChart).toHaveBeenCalledTimes(1)
  })
})

describe('useSloDrill: a chart that counts from inside its first bucket', () => {
  const counted = at(11, 16, 7)
  /** 100 rows read in the first bucket, and the one left out in the next bucket or a later one. */
  const log = (leftOut: number) =>
    Array.from({ length: 101 }, (_, i) => auditRow(`a-${i}`, i < 100 ? at(11, 16, 8) + i * 1000 : leftOut))

  it('pins its first bar from where the chart counts', () => {
    serveDrill(api, {})
    const { result } = drill(at(11, 16), { series: chartSeries({ from: iso(counted) }) })
    expect(result.current.pin).toMatchObject({ from: iso(counted).replace('.000Z', 'Z'), to: iso(at(11, 16, 15)).replace('.000Z', 'Z') })
  })

  it('a later start is on its buckets’ own grid, never on one measured from where it counts', async () => {
    // The row left out is at 16:17. A bucket starts at 16:15, after all 100 read; measured from 16:07 the latest start
    // before the row would be 16:07 itself, where the drag already starts
    serveDrill(api, { [at(11, 16)]: { activity: log(at(11, 16, 17)) } })
    const { result } = drill(at(11, 16), { series: chartSeries({ from: iso(counted) }), to: at(11, 16, 45) })
    await waitFor(() => expect(result.current.activity.leftOut).toBe(iso(at(11, 16, 17))))
    expect(result.current.laterLists).toBe(true)
  })
})

describe('useSloDrill: a closed bucket whose list counts apart from its figures', () => {
  it('keeps its own path: the chart read again once, the figures never read again, the list shown as soon as it’s in', async () => {
    const closed = at(12, 14, 30)
    serveDrill(api, { [closed]: { requests: requestPage({ matched: 403 }) } })
    const { result } = drill(closed)
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    expect(result.current.requests.list.data?.page.matched).toBe(403)
    expect(result.current.requests.list.data).toBe(result.current.requests.query.data)
    await settle()
    expect(figureReads()).toHaveLength(1)
    expect(refetchChart).toHaveBeenCalledTimes(1)
  })
})
