import { afterAll, afterEach, beforeAll, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { Profiler, type ReactNode } from 'react'
import dayjs from 'dayjs'
import type { SloInfo, SloSeries } from '@/api/client'
import type { DrillRequestPage, SloBreakdown } from '@/api/drill'
import { sloTitle } from '@/components/slo/sloText'
import type { PageDeploys } from '@/hooks/useDrillContext'
import { RAW_READ_WAIT_MS } from '@/hooks/useSloDrill'
import { drillTime } from '@/lib/drill'
import { selectionLength, selectionText } from '@/ui/timeBuckets'
import { OFF_FACE } from '@/ui/Button'
import { failed, ok, refused, stubApi, type ApiStub, type StubHandler } from '@/test/apiStub'
import {
  AS_OF,
  DAY,
  HOUR,
  MIN,
  OUTAGE_ACTIVITY,
  OUTAGE_CORRECTION,
  OUTAGE_DEPLOY,
  OUTAGE_MINUTES,
  Q,
  SLO_UPDATED,
  at,
  auditPages,
  auditRow,
  bars,
  breakdown,
  chartSeries,
  checkoutSlo,
  clearRow,
  correctionRow,
  heldTraces,
  iso,
  newestErrors,
  paymentsSlo,
  requestPage,
  searchSlo,
  serveDrill,
  span,
} from '@/test/drillFixtures'
import tokensCss from '@/styles/tokens.css?raw'
import { SloDrillPanel } from '../SloDrillPanel'

// The SLO page's Errors and Slow requests panel, against the drill API answered here: the approved design's
// frame 1 (one bucket) and 1b (a range), its states A to F, and the limits the API can meet (coverage, the
// list's length, labels). Every count the panel prints is the breakdown's, and the sections add up to it.

const NO_PAGE_DEPLOYS: PageDeploys = { data: undefined, pending: false, from: 0, to: 0, readAt: 0 }

interface Opened {
  slo?: SloInfo
  series?: SloSeries
  from: number
  to: number
  pageDeploys?: PageDeploys
  docked?: boolean
}

let api: ApiStub
const refetchChart = vi.fn()

function panelFor({ slo = paymentsSlo, series = chartSeries(), from, to, pageDeploys = NO_PAGE_DEPLOYS, docked = true }: Opened) {
  const latency = slo.slo_type === 'latency'
  return (
    <SloDrillPanel
      slo={slo}
      series={series}
      from={from}
      to={to}
      pageDeploys={pageDeploys}
      refetchChart={refetchChart}
      panel={{
        chart: latency ? 'Slow requests' : 'Errors',
        subject: sloTitle(slo),
        when: selectionText(from, to, series.step_seconds * 1000),
        length: selectionLength(from, to, series.step_seconds * 1000),
        inProgress: to > Date.parse(series.as_of),
        docked,
        onClose: vi.fn(),
        onZoom: vi.fn(),
        onCopyLink: vi.fn(),
        returnFocus: () => null,
        handedOff: { current: false },
        heldBack: { current: null },
      }}
    />
  )
}

/** Opens the panel; `onCommit`, when given, runs on every commit of it, the page as it was just drawn. */
function open(opened: Opened, onCommit?: () => void) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const tree = (panel: ReactNode) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>{onCommit ? <Profiler id="panel" onRender={onCommit}>{panel}</Profiler> : panel}</MemoryRouter>
    </QueryClientProvider>
  )
  const view = render(tree(panelFor(opened)))
  const show = (panel: ReactNode) => view.rerender(tree(panel))
  return {
    /** Moves the panel, or hands it the chart read again, as the page does. */
    move: (next: Opened) => show(panelFor(next)),
    /** Closes the panel and opens it again, with what the page has read still held. */
    reopen: (next: Opened) => {
      show(null)
      show(panelFor(next))
    },
  }
}

const panel = () => screen.getByRole('complementary')
/** A section by its heading: the sections aren't landmarks, so their headings find them. */
const sectionOf = (heading: HTMLElement | null) => heading?.closest('section') ?? null
const region = (name: string | RegExp, inside: HTMLElement = panel()) =>
  sectionOf(within(inside).getByRole('heading', { level: 3, name })) as HTMLElement
const queryRegion = (name: string | RegExp) => sectionOf(within(panel()).queryByRole('heading', { level: 3, name }))
const findRegion = async (name: string | RegExp) => sectionOf(await screen.findByRole('heading', { level: 3, name })) as HTMLElement
/** An element's first words: its own first text, or its first child's. */
const firstText = (el: ChildNode | null): string =>
  el == null ? '' : el.nodeType === Node.TEXT_NODE ? (el.textContent ?? '') : firstText(el.firstChild)
/** The figures' three cells, each as label · value · detail. */
const cells = () => Array.from(panel().querySelectorAll('dl > div')).map(div => Array.from(div.children).map(firstText).join(' · '))
/** A section's description line. */
const describedAs = (name: string | RegExp) => region(name).querySelector('h3 + p')?.textContent
/** A timed section's rows as "time | what". */
const timedRows = (name: string | RegExp) =>
  within(region(name))
    .queryAllByRole('listitem')
    .map(li => `${li.querySelector('time')?.textContent} | ${li.querySelector(':scope > span')?.textContent}`)
/** A breakdown's rows as "label count". */
const breakdownRows = (name: string | RegExp) =>
  within(region(name))
    .getAllByRole('listitem')
    .map(li => `${li.children[0]?.textContent} ${li.children[2]?.textContent}`)
const requestLinks = (name: string | RegExp) => within(region(name)).queryAllByRole('link')
const headings = () => within(panel()).getAllByRole('heading', { level: 3 }).map(h => h.textContent)
/** Open in Traces, and its link's params. */
const traces = () => within(panel()).queryByRole('link', { name: 'Open in Traces' })
const tracesParams = () => {
  const href = traces()?.getAttribute('href')
  return href == null ? null : Object.fromEntries(new URL(href, 'http://x').searchParams)
}
beforeEach(() => {
  api = stubApi()
  refetchChart.mockReset()
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('frame 1: one bucket open', () => {
  const from = at(12, 14, 30)
  const to = at(12, 14, 45)

  beforeEach(() => {
    serveDrill(api, {
      [from]: { breakdown: breakdown(), requests: requestPage(), hasMore: true, activity: OUTAGE_ACTIVITY, deploys: [OUTAGE_DEPLOY], corrections: [OUTAGE_CORRECTION] },
    })
  })

  it('reads the bucket with the chart’s own pin', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    const [b] = api.callsTo('GET /api/slos/:id/breakdown')
    expect(b?.params.id).toBe(paymentsSlo.id)
    expect(Object.fromEntries(b?.query ?? [])).toEqual({
      from: iso(from).replace('.000Z', 'Z'),
      to: iso(to).replace('.000Z', 'Z'),
      step: '900',
      resolution: '60',
      as_of: iso(AS_OF),
    })
    const [list] = api.callsTo('GET /api/slos/:id/bad-requests')
    expect(list?.query.get('from')).toBe(b?.query.get('from'))
    expect(list?.query.get('as_of')).toBe(iso(AS_OF))
    expect(list?.query.get('limit')).toBe('20')
    // An operation's availability SLO: By status comes from the same scan as the list
    expect(list?.query.get('group')).toBe('status')
    // The agents: the bucket and the hour after; an alert raised before it; what changed: the hour before
    const audit = api.callsTo('GET /api/audit')
    // The bucket and the hour after, oldest first from the bucket's start, this SLO's rows and those naming none, 100
    // at most and the first one past them
    expect(audit.find(c => !c.query.get('action'))?.query.toString()).toBe(
      new URLSearchParams({
        service: 'checkout',
        slo: paymentsSlo.id,
        from: b?.query.get('from') as string,
        to: iso(to + HOUR).replace('.000Z', 'Z'),
        order: 'oldest',
        limit: '101',
      }).toString(),
    )
    expect(audit.find(c => c.query.get('action'))?.query.get('to')).toBe(b?.query.get('from'))
    expect(api.callsTo('GET /api/deployments')[0]?.query.get('from')).toBe(iso(from - HOUR).replace('.000Z', 'Z'))
    expect(api.callsTo('GET /api/slos/:id/correction-windows')[0]?.query.get('to')).toBe(iso(to).replace('.000Z', 'Z'))
    expect(api.unhandled).toEqual([])
  })

  it('shows the sections in the approved order: figures, By minute, agents, changes, By status, the errors', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(cells()).toEqual(['Errors · 402 · of 1,812 requests', 'SLI · 77.81% · vs 99.50%', 'Burn · 44× · in this bucket'])
    expect(headings()).toEqual(['What the agents did', 'What changed', 'By status', 'The errors'])
    const order = Array.from(panel().querySelectorAll('dl, [data-bar], section h3')).map(el => el.tagName)
    expect(order.indexOf('DL')).toBeLessThan(order.indexOf('I'))
    expect(order.indexOf('I')).toBeLessThan(order.indexOf('H3'))
  })

  it('By minute: the bucket a minute at a time, the busiest named', async () => {
    open({ from, to })
    const most = await screen.findByText('most at 14:37: 30 errors')
    expect(most.previousSibling?.previousSibling?.textContent).toBe('By\u00a0minute')
    expect(panel().querySelectorAll('[data-bar]')).toHaveLength(15)
    expect(screen.getByText('14:30', { selector: 'p > span' })).toBeInTheDocument()
    expect(screen.getByText('14:45', { selector: 'p > span' })).toBeInTheDocument()
  })

  it('a busiest minute tied with another names none: no "most at" line', async () => {
    // Two minutes at 30, and two at 30 once sampled weights are rounded as the line would print them
    const minutes = [24, 27, 25, 29, 30, 28, 27, 30, 26, 25, 28, 27, 26, 27, 23]
    const sampled = [24, 27, 25, 29, 30.4, 28, 27, 29.6, 26, 25, 28, 27, 26, 27, 23]
    const fig = (bad: number) => ({ total: 1812, errors: bad, bad, sli: 1 - bad / 1812, burn_rate: bad / 1812 / 0.005, p99_ms: 900 })
    const byMinute = (start: number, counts: number[]) => ({ bar_seconds: 60, anchored: 'epoch' as const, bars: bars(start, 60, counts) })
    serveDrill(api, { [from]: { breakdown: breakdown({ figures: fig(402), by_time: byMinute(from, minutes) }) } })
    const { move } = open({ from, to })
    expect((await screen.findByText('By minute')).nextSibling?.nextSibling?.textContent).toBe('')
    expect(within(panel()).queryByText(/^most at/)).not.toBeInTheDocument()
    expect(panel().querySelectorAll('[data-bar]')).toHaveLength(15)

    serveDrill(api, { [from - Q]: { breakdown: breakdown({ from: iso(from - Q), to: iso(from), figures: fig(402), by_time: byMinute(from - Q, sampled) }) } })
    move({ from: from - Q, to: from })
    await waitFor(() => expect(Date.parse(api.callsTo('GET /api/slos/:id/breakdown').at(-1)?.query.get('from') as string)).toBe(from - Q))
    expect(await screen.findByText('By minute')).toBeInTheDocument()
    expect(within(panel()).queryByText(/^most at/)).not.toBeInTheDocument()

    // Not tied once rounded: 30.6 reads 31, the busiest named as before
    const untied = [24, 27, 25, 29, 30.6, 28, 27, 29.6, 26, 25, 28, 27, 26, 27, 23.8]
    serveDrill(api, { [from - 2 * Q]: { breakdown: breakdown({ from: iso(from - 2 * Q), to: iso(from - Q), figures: fig(402), by_time: byMinute(from - 2 * Q, untied) }) } })
    move({ from: from - 2 * Q, to: from - Q })
    expect(await screen.findByText('most at 14:04: 31 errors')).toBeInTheDocument()
  })

  it('What the agents did: this SLO’s rows and those naming none, oldest first', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(describedAs('What the agents did')).toBe('14:30 to 15:45 · this bucket and the hour after')
    expect(timedRows('What the agents did')).toEqual([
      '14:38 | SLO agent · Raised a burn-rate alert: POST /payments availability is burning at 25.1× over the last hour, with 88.4% of its budget left. Severity: page.',
      '14:52 | sam · Added a correction window: payment-gateway outage',
    ])
  })

  it('What changed: the deploy and the correction, in time order', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(describedAs('What changed')).toBe('13:30 to 14:45 · the hour before and this bucket')
    expect(timedRows('What changed')).toEqual([
      '14:12 | Deployed v2.3.1 to checkout · 18\u00a0min before this bucket',
      '14:15 | Correction until 15:00: payment-gateway outage. Left out of the budget and burn\u2011rate alerts.',
    ])
  })

  it('By status: reason phrases, largest first, adding up to the errors', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(describedAs('By status')).toBe('All 402 errors')
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 291', '504 Gateway Timeout 88', '500 Internal Server Error 23'])
    // Read out, each row keeps its label apart from its count; the bar isn't read
    expect(within(region('By status')).getAllByRole('listitem').map(li => li.textContent)).toEqual([
      '502 Bad Gateway 291',
      '504 Gateway Timeout 88',
      '500 Internal Server Error 23',
    ])
  })

  it('adds no landmarks of its own: the sections are found by their headings', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(within(panel()).queryAllByRole('region')).toEqual([])
    expect(headings()).toEqual(['What the agents did', 'What changed', 'By status', 'The errors'])
  })

  it('the errors: newest first, each opening its trace, and Open in Traces on the same population', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    const links = requestLinks('The errors')
    expect(links).toHaveLength(20)
    const first = links[0] as HTMLElement
    expect(first).toHaveAttribute('href', `/traces/trace-${at(12, 14, 44, 58)}`)
    expect(first).toHaveTextContent('14:44:58 502 1.2 s payment-gateway: upstream timed out')
    expect(within(first).getByText('502')).toHaveClass('text-bad-text')
    expect(links[2]).toHaveTextContent('14:44:51 504 3 s Gateway Timeout')
    expect(within(region('The errors')).getByRole('button', { name: 'Show 20 more' })).toBeInTheDocument()
    const traces = within(panel()).getByRole('link', { name: 'Open in Traces' })
    const href = new URL(traces.getAttribute('href') as string, 'http://x')
    expect(href.pathname).toBe('/traces')
    expect(Object.fromEntries(href.searchParams)).toEqual({
      service: 'checkout',
      operation: 'POST /payments',
      entry: 'served',
      tab: 'errors',
      from: iso(from),
      to: iso(to),
    })
  })

  // Each row is 4 px wider each side than its words, by -mx-1 px-1, as a section's heading is
  // by -mx-0.5 px-0.5: its words stay at the heading's x, and the ring, 2 px inside the row's edges, clears them
  it('the errors: each row 4 px wider each side than its words, its ring 2 px inside its edges, as the heading is', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    const links = requestLinks('The errors')
    expect(links).toHaveLength(20)
    for (const link of links) {
      expect(link).toHaveClass(
        '-mx-1',
        'px-1',
        'block',
        'py-[7px]',
        'hover:bg-surface-2',
        'focus-visible:outline',
        'focus-visible:outline-2',
        'focus-visible:outline-offset-[-2px]',
        'focus-visible:outline-accent',
      )
      expect(link.parentElement?.tagName).toBe('LI')
    }
    // The heading the rows line up with keeps its own 2 px each side, taken back the same way
    expect(within(region('The errors')).getByRole('heading', { level: 3, name: 'The errors' })).toHaveClass('-mx-0.5', 'px-0.5')
  })

  it('holds still: nothing refreshes, and a bucket that matches its bar reads the chart no more', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    const before = api.calls.length
    await act(() => vi.advanceTimersByTimeAsync(120_000))
    expect(api.calls.length).toBe(before)
    expect(refetchChart).not.toHaveBeenCalled()
  })
})

describe('frame 1b: a range', () => {
  const from = at(12, 14, 15)
  const to = at(12, 15)
  const minutes = [0, 1, 0, 0, 1, 0, 0, 0, 1, 0, 0, 29, 30, 28, 28, ...OUTAGE_MINUTES, 27, 26, 28, 25, 27, 26, 27, 25, 26, 24, 25, 26, 24, 25, 16]

  beforeEach(() => {
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(to),
          figures: { total: 5407, errors: 897, bad: 897, sli: 0.834104, burn_rate: 33.1792, p99_ms: 3010 },
          by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(from, 60, minutes) },
        }),
        requests: requestPage({
          matched: 897,
          spans: newestErrors(to, 20),
          groups: {
            by: 'status',
            rows: [
              { scheme: 'http', code: 502, spans: 649, weight: 649 },
              { scheme: 'http', code: 504, spans: 196, weight: 196 },
              { scheme: 'http', code: 500, spans: 52, weight: 52 },
            ],
            unattributed: null,
          },
        }),
        hasMore: true,
        activity: OUTAGE_ACTIVITY,
        deploys: [OUTAGE_DEPLOY],
        corrections: [OUTAGE_CORRECTION],
      },
    })
  })

  it('adds up the picked bars and words every section for the range', async () => {
    open({ from, to })
    await screen.findByText('Showing 20 of 897 · newest first · each opens its trace')
    expect(screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a014:15 – 15:00' })).toBeInTheDocument()
    expect(within(panel()).getByRole('heading', { level: 2 })).toHaveTextContent('12 Nov 14:15 – 15:00 · 45 min')
    expect(within(panel()).getByRole('heading', { level: 2 }).textContent).toBe('12\u00a0Nov\u00a014:15 – 15:00 ·\u00a045\u00a0min')
    expect(cells()).toEqual(['Errors · 897 · of 5,407 requests', 'SLI · 83.41% · vs 99.50%', 'Burn · 33× · in this range'])
    // Its busiest minutes, 14:27 and 14:37, both have 30: no one minute is named
    expect(within(panel()).queryByText(/^most at/)).not.toBeInTheDocument()
    expect(panel().querySelectorAll('[data-bar]')).toHaveLength(45)
    expect(describedAs('What the agents did')).toBe('14:15 to 16:00 · this range and the hour after')
    expect(describedAs('What changed')).toBe('13:15 to 15:00 · the hour before and this range')
    expect(timedRows('What changed')[0]).toBe('14:12 | Deployed v2.3.1 to checkout · 3\u00a0min before this range')
    expect(describedAs('By status')).toBe('All 897 errors')
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 649', '504 Gateway Timeout 196', '500 Internal Server Error 52'])
    expect(requestLinks('The errors')[0]).toHaveTextContent(/^14:59:58 502/)
    const [b] = api.callsTo('GET /api/slos/:id/breakdown')
    expect(Date.parse(b?.query.get('from') as string)).toBe(from)
    expect(Date.parse(b?.query.get('to') as string)).toBe(to)
  })
})

describe('the same panel in other cases', () => {
  it('A: no errors in the bucket', async () => {
    const from = at(12, 10)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(from + Q),
          figures: { total: 1790, errors: 0, bad: 0, sli: 1, burn_rate: 0, p99_ms: 210 },
          by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(from, 60, Array(15).fill(0)) },
        }),
        requests: requestPage({ spans: [], matched: 0, stored: { spans: 0, weight: 0, capped: false }, groups: { by: 'status', rows: [], unattributed: null } }),
      },
    })
    open({ from, to: from + Q })
    await screen.findByText('No errors in this bucket.')
    expect(cells()).toEqual(['Errors · 0 · of 1,790 requests', 'SLI · 100.00% · vs 99.50%', 'Burn · 0× · in this bucket'])
    expect(panel().querySelectorAll('[data-bar]')).toHaveLength(0)
    expect(await within(region('What the agents did')).findByText('Nothing recorded for this SLO from 10:00 to 11:15.')).toBeInTheDocument()
    expect(await within(region('What changed')).findByText('No deploys from 09:00 to 10:15.')).toBeInTheDocument()
    expect(headings()).toEqual(['What the agents did', 'What changed', 'The errors'])
    expect(within(panel()).queryByRole('link', { name: 'Open in Traces' })).not.toBeInTheDocument()
  })

  it('B: older than 7 days, the traces have expired', async () => {
    const from = at(3, 12)
    const series = chartSeries({
      from: iso(at(13, 0) - 30 * DAY),
      step_seconds: 21_600,
      resolution_seconds: 3600,
      buckets: [{ start: iso(from), total: 41_880, errors: 1146, bad: 1146, sli: 0.97264, burn_rate: 5.4728, p99_ms: 900 }],
    })
    const quarters = [22, 31, 40, 38, 52, 61, 74, 88, 110, 150, 214, 150, 24, 12, 22, 16, 12, 9, 6, 5, 4, 3, 2, 1]
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(from + 6 * HOUR),
          figures: { total: 41_880, errors: 1146, bad: 1146, sli: 0.97264, burn_rate: 5.4728, p99_ms: 900 },
          by_time: { bar_seconds: 900, anchored: 'epoch', bars: bars(from, 900, quarters) },
          traces: heldTraces({ cut_by: 'kept', expired: true }),
        }),
        requests: requestPage({
          matched: 1146,
          spans: [],
          stored: { spans: 0, weight: 0, capped: false },
          groups: null,
          limited_by: ['expired'],
          traces: heldTraces({ cut_by: 'kept', expired: true }),
        }),
      },
    })
    open({ series, from, to: from + 6 * HOUR })
    await screen.findByText("Traces are kept for 7 days, so these errors can't be listed. The counts above still hold.")
    expect(screen.getByRole('complementary', { name: 'Errors, 3\u00a0Nov\u00a012:00 – 18:00' })).toBeInTheDocument()
    expect(cells()).toEqual(['Errors · 1,146 · of 41,880 requests', 'SLI · 97.26% · vs 99.50%', 'Burn · 5.5× · in this bucket'])
    expect(screen.getByText('By 15 minutes').textContent).toBe('By\u00a015\u00a0minutes')
    expect(screen.getByText('most at 14:30: 214 errors')).toBeInTheDocument()
    expect(describedAs('What the agents did')).toBe('12:00 to 19:00 · this bucket and the hour after')
    // Status codes come only from traces: no By status, and nothing to open
    expect(queryRegion('By status')).not.toBeInTheDocument()
    expect(within(panel()).queryByRole('link', { name: 'Open in Traces' })).not.toBeInTheDocument()
    expect(refetchChart).not.toHaveBeenCalled()
  })

  it('C: a gap, no requests in the bucket', async () => {
    const from = at(12, 3, 15)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(from + Q),
          figures: { total: 0, errors: 0, bad: 0, sli: null, burn_rate: null, p99_ms: null },
          by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(from, 60, Array(15).fill(0), 0) },
          group_by: 'status',
        }),
        requests: requestPage({ spans: [], matched: 0, stored: { spans: 0, weight: 0, capped: false }, groups: null }),
        deploys: [{ ...OUTAGE_DEPLOY, id: 'dep-230', version: 'v2.3.0', deployed_at: iso(at(12, 3, 9)) }],
      },
    })
    open({ from, to: from + Q })
    await screen.findByText('No requests in this bucket.')
    expect(panel().querySelector('dl')).toBeNull()
    expect(await within(region('What changed')).findByText(/Deployed v2.3.0/)).toBeInTheDocument()
    expect(timedRows('What changed')).toEqual(['03:09 | Deployed v2.3.0 to checkout · 6\u00a0min before this bucket'])
    expect(await within(region('What the agents did')).findByText('Nothing recorded for this SLO from 03:15 to 04:30.')).toBeInTheDocument()
    expect(headings()).toEqual(['What the agents did', 'What changed'])
    expect(within(panel()).queryByRole('link', { name: 'Open in Traces' })).not.toBeInTheDocument()
  })

  describe('D: a latency SLO, Slow requests', () => {
    const from = at(12, 14, 30)
    const latencySeries = () =>
      chartSeries({
        slo_id: searchSlo.id,
        buckets: [{ start: iso(from), total: 3912, errors: 7, bad: 61, sli: 0.984407, burn_rate: 1.5593, p99_ms: 1489.36 }],
      })
    const latencyBreakdown = (overrides: Partial<SloBreakdown> = {}) =>
      breakdown({
        slo_id: searchSlo.id,
        figures: { total: 3912, errors: 7, bad: 61, sli: 0.984407, burn_rate: 1.5593, p99_ms: 1489.36 },
        rule: { slow_over_ms: 304.437, sli_set: 'served', entry_lookback_days: 90 },
        by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(from, 60, [2, 3, 4, 3, 5, 4, 6, 12, 5, 4, 3, 4, 2, 2, 2]) },
        group_by: 'duration',
        durations: [
          { label_from_ms: 300, label_to_ms: 1000, from_ms: 304.437, to_ms: 1002.058, bad: 42 },
          { label_from_ms: 1000, label_to_ms: 3000, from_ms: 1002.058, to_ms: 3024.54, bad: 15 },
          { label_from_ms: 3000, label_to_ms: null, from_ms: 3024.54, to_ms: null, bad: 4 },
        ],
        ...overrides,
      })

    it('words its cells as the chart does and lists the slowest first', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown(),
          requests: requestPage({
            order: 'slowest',
            matched: 61,
            spans: [
              span(at(12, 14, 41, 12), { operation: 'GET /search', code: 200, status: 'ok', error: null, duration_ms: 4810 }),
              span(at(12, 14, 33, 40), { operation: 'GET /search', code: 404, status: 'ok', error: null, duration_ms: 3590 }),
              span(at(12, 14, 39, 5), { operation: 'GET /search', code: 503, error: 'search-index: shard 4 unavailable', duration_ms: 2910 }),
            ],
            stored: { spans: 61, weight: 61, capped: false },
            groups: null,
            traces_link: {
              service: 'checkout',
              operation: 'GET /search',
              entry: 'served',
              tab: 'slow',
              min_duration: 300,
              from: iso(from),
              to: iso(from + Q),
            },
          }),
        },
      })
      open({ slo: searchSlo, series: latencySeries(), from, to: from + Q })
      await screen.findByText('Showing 3 of 61 · slowest first · each opens its trace')
      expect(screen.getByText('Slow requests · GET /search latency')).toBeInTheDocument()
      // The threshold and each duration keep their number with its unit, as the panel's own words do
      expect(cells()).toEqual(['Over 300\u00a0ms · 61 · of 3,912 requests', 'Under 300\u00a0ms · 98.44% · vs 99%', 'Burn · 1.56× · in this bucket'])
      // The cell counts the histogram's edge, and says so as the SLO page does
      expect(screen.getByText('Over 300 ms')).toHaveAttribute('title', expect.stringMatching(/^Requests within about 2% of the threshold/))
      expect(screen.getByText('most at 14:37: 12 over 300 ms').textContent).toBe('most at 14:37: 12 over 300\u00a0ms')
      expect(headings()).toEqual(['What the agents did', 'What changed', 'By duration', 'The slow requests'])
      expect(describedAs('By duration')).toBe('All 61 over 300\u00a0ms')
      expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 42', '1\u00a0s to 3\u00a0s 15', 'Over 3\u00a0s 4'])
      const rows = requestLinks('The slow requests')
      expect(rows[0]).toHaveTextContent(/^14:41:12 200 4.8 s$/)
      // A slow request that didn't fail: its status is grey, and it has no second line
      expect(within(rows[0] as HTMLElement).getByText('200')).toHaveClass('text-text-2')
      expect(within(rows[0] as HTMLElement).getByText('4.8 s')).toHaveClass('font-semibold')
      expect(within(rows[0] as HTMLElement).getByText('4.8 s').textContent).toBe('4.8\u00a0s')
      // Grey too with a status By status doesn't call OK, as a 404 the server answered without failing
      expect(rows[1]).toHaveTextContent(/^14:33:40 404 3.6 s$/)
      expect(within(rows[1] as HTMLElement).getByText('404')).toHaveClass('font-medium', 'text-text-2')
      expect(within(rows[1] as HTMLElement).getByText('404')).not.toHaveClass('text-bad-text')
      expect(rows[2]).toHaveTextContent('14:39:05 503 2.9 s search-index: shard 4 unavailable')
      expect(within(rows[2] as HTMLElement).getByText('503')).toHaveClass('text-bad-text')
      // No By status for latency
      expect(api.callsTo('GET /api/slos/:id/bad-requests')[0]?.query.get('group')).toBeNull()
      const traces = new URL(within(panel()).getByRole('link', { name: 'Open in Traces' }).getAttribute('href') as string, 'http://x')
      // The SLO's own threshold, as the link gives it: the number its user set, not the edge the cells count above
      expect(traces.searchParams.get('tab')).toBe('slow')
      expect(traces.searchParams.get('min_duration')).toBe('300')
    })

    it('shows an empty band at 0, keeping its shape', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown({
            durations: [
              { label_from_ms: 300, label_to_ms: 1000, from_ms: 304.437, to_ms: 1002.058, bad: 57 },
              { label_from_ms: 1000, label_to_ms: 3000, from_ms: 1002.058, to_ms: 3024.54, bad: 4 },
              { label_from_ms: 3000, label_to_ms: null, from_ms: 3024.54, to_ms: null, bad: 0 },
            ],
          }),
          requests: requestPage({ order: 'slowest', matched: 61, groups: null }),
        },
      })
      open({ slo: searchSlo, series: latencySeries(), from, to: from + Q })
      await screen.findByText('All 61 over 300 ms')
      expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 57', '1\u00a0s to 3\u00a0s 4', 'Over 3\u00a0s 0'])
    })

    it('on a service-wide SLO each row names its operation first, then any error', async () => {
      const wideSlo: SloInfo = { ...searchSlo, id: 'slo-checkout-latency', operation_name: null }
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown({ slo_id: wideSlo.id }),
          requests: requestPage({
            order: 'slowest',
            matched: 61,
            spans: [
              span(at(12, 14, 41, 12), { operation: 'GET /search', code: 200, status: 'ok', error: null, duration_ms: 4810 }),
              span(at(12, 14, 39, 5), { operation: 'GET /cart', code: 503, error: 'CartStore: read timed out', duration_ms: 2910 }),
            ],
            stored: { spans: 61, weight: 61, capped: false },
            groups: null,
          }),
        },
      })
      open({ slo: wideSlo, series: latencySeries(), from, to: from + Q })
      await screen.findByText('Showing 2 of 61 · slowest first · each opens its trace')
      // Still By duration, as any latency SLO
      expect(headings()).toEqual(['What the agents did', 'What changed', 'By duration', 'The slow requests'])
      const rows = requestLinks('The slow requests')
      expect(rows[0]).toHaveTextContent(/^14:41:12 200 4.8 s GET \/search$/)
      expect(within(rows[0] as HTMLElement).getByText('200')).toHaveClass('text-text-2')
      expect(rows[1]).toHaveTextContent(/^14:39:05 503 2.9 s GET \/cart · CartStore: read timed out$/)
    })

    it('says so when a latency bucket has none slow', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown({ figures: { total: 3912, errors: 0, bad: 0, sli: 1, burn_rate: 0, p99_ms: 210 }, durations: [] }),
          requests: requestPage({ spans: [], matched: 0, groups: null, stored: { spans: 0, weight: 0, capped: false } }),
        },
      })
      open({
        slo: searchSlo,
        series: chartSeries({ buckets: [{ start: iso(from), total: 3912, errors: 0, bad: 0, sli: 1, burn_rate: 0, p99_ms: 210 }] }),
        from,
        to: from + Q,
      })
      expect((await screen.findByText('No requests over 300 ms in this bucket.')).textContent).toBe('No requests over 300\u00a0ms in this bucket.')
      expect(queryRegion('By duration')).not.toBeInTheDocument()
    })

    // The list's limits name what a latency SLO counts, as its heading does; By duration counts from the rollups
    it('a few slow requests have no kept trace: the list says so in its words', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown(),
          requests: requestPage({
            order: 'slowest',
            matched: 61,
            limited_by: ['not_kept'],
            stored: { spans: 57, weight: 57, capped: false },
            groups: null,
          }),
        },
      })
      open({ slo: searchSlo, series: latencySeries(), from, to: from + Q })
      expect(
        await within(await findRegion('The slow requests')).findByText("4 of these slow requests have no kept trace, so they can't be listed."),
      ).toBeInTheDocument()
      expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 42', '1\u00a0s to 3\u00a0s 15', 'Over 3\u00a0s 4'])
    })

    it('one slow request has no kept trace: the list says so in the singular', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown(),
          requests: requestPage({
            order: 'slowest',
            matched: 61,
            limited_by: ['not_kept'],
            stored: { spans: 60, weight: 60, capped: false },
            groups: null,
          }),
        },
      })
      open({ slo: searchSlo, series: latencySeries(), from, to: from + Q })
      expect(
        await within(await findRegion('The slow requests')).findByText("1 of these slow requests has no kept trace, so it can't be listed."),
      ).toBeInTheDocument()
    })

    it('the traces have expired: the list says so in its words', async () => {
      const traces = heldTraces({ cut_by: 'kept', held_from: iso(from + Q), expired: true })
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown({ traces }),
          requests: requestPage({
            order: 'slowest',
            matched: 61,
            spans: [],
            limited_by: ['expired'],
            stored: { spans: 0, weight: 0, capped: false },
            groups: null,
            traces,
          }),
        },
      })
      open({ slo: searchSlo, series: latencySeries(), from, to: from + Q })
      expect(
        await within(await findRegion('The slow requests')).findByText(
          "Traces are kept for 7 days, so these slow requests can't be listed. The counts above still hold.",
        ),
      ).toBeInTheDocument()
      expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 42', '1\u00a0s to 3\u00a0s 15', 'Over 3\u00a0s 4'])
    })

    it('traces kept for a day: the list says 1 day, never as a length', async () => {
      const traces = heldTraces({ kept_days: 1, cut_by: 'kept', held_from: iso(from + Q), expired: true })
      serveDrill(api, {
        [from]: {
          breakdown: latencyBreakdown({ traces }),
          requests: requestPage({
            order: 'slowest',
            matched: 61,
            spans: [],
            limited_by: ['expired'],
            stored: { spans: 0, weight: 0, capped: false },
            groups: null,
            traces,
          }),
        },
      })
      open({ slo: searchSlo, series: latencySeries(), from, to: from + Q })
      expect(
        await within(await findRegion('The slow requests')).findByText(
          "Traces are kept for 1 day, so these slow requests can't be listed. The counts above still hold.",
        ),
      ).toBeInTheDocument()
      expect(within(panel()).queryByText(/24 h/)).not.toBeInTheDocument()
    })

    it('a list refused as too costly says so in its words', async () => {
      serveDrill(api, { [from]: { breakdown: latencyBreakdown(), requests: () => failed(422, 'The read is too costly: narrow it') } })
      open({ slo: searchSlo, series: latencySeries(), from, to: from + Q })
      // One bucket, which can't be picked shorter: the page zoomed to it can, in minutes
      expect(
        await within(await findRegion('The slow requests')).findByText(
          'Too many slow requests to list for this bucket. Zoom the page to it for shorter buckets.',
        ),
      ).toBeInTheDocument()
      expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 42', '1\u00a0s to 3\u00a0s 15', 'Over 3\u00a0s 4'])
    })
  })

  it('E: a service-wide SLO, By operation, each request naming its operation', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          slo_id: checkoutSlo.id,
          figures: { total: 11_426, errors: 455, bad: 455, sli: 0.96018, burn_rate: 7.96, p99_ms: 1300 },
          group_by: 'operation',
          operations: {
            rows: [
              { operation: 'POST /payments', total: 1812, bad: 402, sli: 0.778146 },
              { operation: 'GET /cart', total: 7410, bad: 41, sli: 0.994467 },
              { operation: 'POST /orders', total: 2204, bad: 12, sli: 0.994555 },
              { operation: 'reserve-stock', total: 0, bad: 0, sli: null },
            ],
            others: null,
          },
        }),
        requests: requestPage({
          matched: 455,
          spans: [span(at(12, 14, 44, 58)), span(at(12, 14, 44, 51), { operation: 'GET /cart', code: 500, error: 'CartStore: read timed out' })],
          groups: null,
        }),
      },
    })
    open({
      slo: checkoutSlo,
      series: chartSeries({ buckets: [{ start: iso(from), total: 11_426, errors: 455, bad: 455, sli: 0.96018, burn_rate: 7.96, p99_ms: 1300 }] }),
      from,
      to: from + Q,
    })
    await screen.findByText('Showing 2 of 455 · newest first · each opens its trace')
    expect(screen.getByText('Errors · checkout availability')).toBeInTheDocument()
    expect(describedAs('By operation')).toBe('All 455 errors')
    expect(breakdownRows('By operation')).toEqual(['POST /payments 402', 'GET /cart 41', 'POST /orders 12'])
    // The rows don't open their requests in v1
    expect(within(region('By operation')).queryAllByRole('link')).toEqual([])
    const rows = requestLinks('The errors')
    expect(rows[0]).toHaveTextContent('14:44:58 502 1.2 s POST /payments · payment-gateway: upstream timed out')
    expect(rows[1]).toHaveTextContent('14:44:51 500 1.2 s GET /cart · CartStore: read timed out')
    expect(api.callsTo('GET /api/slos/:id/bad-requests')[0]?.query.get('group')).toBeNull()
  })

  describe('one bad request: the breakdown says "1 error", not "All 1 error"', () => {
    const from = at(12, 14, 30)
    const one = (bad: Partial<SloBreakdown['figures']> = {}) => ({ total: 798, errors: 1, bad: 1, sli: 0.998747, burn_rate: 0.25, p99_ms: 250, ...bad })
    const oneSeries = (slo: SloInfo) => chartSeries({ slo_id: slo.id, buckets: [{ start: iso(from), ...one() }] })

    it('By status', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({ figures: one(), by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(from, 60, [0, 1, ...Array<number>(13).fill(0)]) } }),
          requests: requestPage({
            matched: 1,
            spans: [span(at(12, 14, 31, 32))],
            stored: { spans: 1, weight: 1, capped: false },
            groups: { by: 'status', rows: [{ scheme: 'http', code: 502, spans: 1, weight: 1 }], unattributed: null },
          }),
        },
      })
      open({ series: oneSeries(paymentsSlo), from, to: from + Q })
      await screen.findByText('Showing 1 of 1 · newest first · each opens its trace')
      expect(describedAs('By status')).toBe('1 error')
      expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 1'])
    })

    it('By operation', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({
            slo_id: checkoutSlo.id,
            figures: one(),
            group_by: 'operation',
            operations: { rows: [{ operation: 'POST /payments', total: 798, bad: 1, sli: 0.998747 }], others: null },
          }),
          requests: requestPage({ matched: 1, spans: [span(at(12, 14, 31, 32))], stored: { spans: 1, weight: 1, capped: false }, groups: null }),
        },
      })
      open({ slo: checkoutSlo, series: oneSeries(checkoutSlo), from, to: from + Q })
      await screen.findByText('Showing 1 of 1 · newest first · each opens its trace')
      expect(describedAs('By operation')).toBe('1 error')
    })

    it('By duration, in the slow requests’ words', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({
            slo_id: searchSlo.id,
            figures: one({ errors: 0 }),
            rule: { slow_over_ms: 304.437, sli_set: 'served', entry_lookback_days: 90 },
            group_by: 'duration',
            durations: [
              { label_from_ms: 300, label_to_ms: 1000, from_ms: 304.437, to_ms: 1002.058, bad: 1 },
              { label_from_ms: 1000, label_to_ms: null, from_ms: 1002.058, to_ms: null, bad: 0 },
            ],
          }),
          requests: requestPage({
            order: 'slowest',
            matched: 1,
            spans: [span(at(12, 14, 31, 32), { operation: 'GET /search', code: 200, status: 'ok', error: null, duration_ms: 480 })],
            stored: { spans: 1, weight: 1, capped: false },
            groups: null,
          }),
        },
      })
      open({ slo: searchSlo, series: oneSeries(searchSlo), from, to: from + Q })
      await screen.findByText('Showing 1 of 1 · slowest first · each opens its trace')
      expect(describedAs('By duration')).toBe('1 over 300\u00a0ms')
    })
  })

  it('an operation named as its service is one operation’s SLO: By status, read once, rows without the operation', async () => {
    const from = at(12, 14, 30)
    const sameName: SloInfo = { ...paymentsSlo, id: 'slo-same', operation_name: 'checkout' }
    serveDrill(api, { [from]: {} })
    open({ slo: sameName, from, to: from + Q })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(api.callsTo('GET /api/slos/:id/bad-requests').map(c => c.query.get('group'))).toEqual(['status'])
    expect(requestLinks('The errors')[0]).toHaveTextContent('14:44:58 502 1.2 s payment-gateway: upstream timed out')
  })

  it('E: the operations past the named ones are one grey row', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          slo_id: checkoutSlo.id,
          figures: { total: 20_000, errors: 478, bad: 478, sli: 0.9761, burn_rate: 4.78, p99_ms: 1300 },
          group_by: 'operation',
          operations: {
            rows: [
              { operation: 'POST /payments', total: 1812, bad: 402, sli: 0.778146 },
              { operation: 'GET /cart', total: 7410, bad: 41, sli: 0.994467 },
            ],
            others: { operations: 12, total: 10_778, bad: 35 },
          },
        }),
        requests: requestPage({ matched: 478, groups: null }),
      },
    })
    open({
      slo: checkoutSlo,
      series: chartSeries({ buckets: [{ start: iso(from), total: 20_000, errors: 478, bad: 478, sli: 0.9761, burn_rate: 4.78, p99_ms: 1300 }] }),
      from,
      to: from + Q,
    })
    await screen.findByText('All 478 errors')
    expect(breakdownRows('By operation')).toEqual(['POST /payments 402', 'GET /cart 41', '12 other operations 35'])
    expect(within(region('By operation')).getByText('12 other operations')).toHaveClass('text-text-3')
  })

  it('F: the last bucket, still in progress, with one section that failed', async () => {
    vi.useFakeTimers({ now: AS_OF + 40_000, toFake: ['Date'] })
    const from = at(12, 16)
    let activityFails = true
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(AS_OF),
          in_progress: true,
          // More than the frozen bar: spans that ended before as_of, stored since the chart was read. Never a reason to read it again
          figures: { total: 830, errors: 4, bad: 4, sli: 0.995181, burn_rate: 0.9639, p99_ms: 300 },
          by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(from, 60, [1, 2, 1]) },
        }),
        requests: requestPage({
          from: iso(from),
          to: iso(AS_OF),
          matched: 4,
          spans: newestErrors(AS_OF, 4),
          groups: { by: 'status', rows: [{ scheme: 'http', code: 502, spans: 4, weight: 4 }], unattributed: null },
        }),
        activity: () => (activityFails ? refused(400, 'Bad range') : ok([auditRow('late', at(12, 16, 1))])),
      },
    })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    await screen.findByText('Showing 4 of 4 · newest first · each opens its trace')
    expect(screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a016:00 – 16:15 ·\u00a0in\u00a0progress' })).toBeInTheDocument()
    expect(cells()).toEqual(['Errors · 4 · of 830 requests so\u00a0far', 'SLI · 99.52% · vs 99.50%', 'Burn · 0.96× · so\u00a0far'])
    // "so far" is kept together, a no-break space between its words, so it moves to the next line whole in a narrow cell:
    // "of 830 requests" / "so far", never "of 830 requests so" / "far". The space before it breaks
    const detail = panel().querySelector('dl > div > dd + dd') as HTMLElement
    expect(detail.textContent).toBe('of 830 requests so\u00a0far')
    expect(detail.textContent?.split(' ')).toEqual(['of', '830', 'requests', 'so\u00a0far'])
    // Each cell's words wrap within it, a third of a phone's sheet, never running past its edge to be clipped there:
    // the line under each value isn't held to one line
    for (const detail of Array.from(panel().querySelectorAll('dl > div > dd + dd'))) {
      expect(detail).not.toHaveClass('whitespace-nowrap')
      expect(detail).toHaveClass('break-words')
    }
    // The pin ends where the chart does
    expect(api.callsTo('GET /api/slos/:id/breakdown')[0]?.query.get('to')).toBe(iso(AS_OF))
    // The list stops at the chart's as_of too, and Open in Traces where the list does
    const traces = new URL(within(panel()).getByRole('link', { name: 'Open in Traces' }).getAttribute('href') as string, 'http://x')
    expect([traces.searchParams.get('from'), traces.searchParams.get('to')]).toEqual([iso(from), iso(AS_OF)])
    expect(describedAs('What the agents did')).toBe('16:00 to now · this bucket and after')
    // What changed ends at now too, its line with it
    expect(describedAs('What changed')).toBe('15:00 to now · the hour before and this bucket')
    expect(await within(region('What changed')).findByText('No deploys from 15:00 to now.')).toBeInTheDocument()
    const agents = region('What the agents did')
    await within(agents).findByText("Couldn't load this.")
    // The others still show
    expect(describedAs('By status')).toBe('All 4 errors')
    expect(refetchChart).not.toHaveBeenCalled()
    activityFails = false
    await user.click(within(agents).getByRole('button', { name: 'Try again' }))
    expect(await within(agents).findByText(/Raised a burn-rate alert/)).toBeInTheDocument()
    expect(timedRows('What the agents did')[0]).toMatch(/^16:01 \| SLO agent/)
    // Clamped to now, which the API asks of its end
    const asked = api.callsTo('GET /api/audit').filter(c => !c.query.get('action'))
    expect(Date.parse(asked[0]?.query.get('to') as string)).toBe(AS_OF + 40_000)
  })
})

describe('when the stored traces can’t reach every request', () => {
  const from = at(12, 14, 30)
  const to = from + Q
  // One 15-minute bucket, which can't be picked shorter: the page zoomed to it can, in minutes
  const SORT_BUCKET = 'Too many errors to sort by status for this bucket. Zoom the page to it for shorter buckets.'
  const LIST_BUCKET = 'Too many errors to list for this bucket. Zoom the page to it for shorter buckets.'

  it('G: sampled: whole numbers that still add up, and one line', async () => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          stored: { spans: 134, weight: 402, capped: false },
          limited_by: ['sampled'],
          groups: {
            by: 'status',
            rows: [
              // Rounded on their own these would come to 403
              { scheme: 'http', code: 502, spans: 97, weight: 290.5 },
              { scheme: 'http', code: 504, spans: 29, weight: 88.5 },
              { scheme: 'http', code: 500, spans: 8, weight: 23 },
            ],
            unattributed: null,
          },
        }),
      },
    })
    open({ from, to })
    expect(
      await within(await findRegion('The errors')).findByText(
        'Only some traces are kept here, so the list holds fewer than 402. The counts above are complete.',
      ),
    ).toBeInTheDocument()
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 291', '504 Gateway Timeout 88', '500 Internal Server Error 23'])
    expect(describedAs('The errors')).toBe('Showing 20 of 402 · newest first · each opens its trace')
  })

  it('G: sampled, rows the kept traces weigh short of the figure: scaled up to it, with no No trace kept row, since no line says so', async () => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          stored: { spans: 133, weight: 399, capped: false },
          limited_by: ['sampled'],
          groups: {
            by: 'status',
            rows: [
              // 399 found where the figure counts 402: 292.18, 88.66 and 21.16
              { scheme: 'http', code: 502, spans: 97, weight: 290 },
              { scheme: 'http', code: 504, spans: 29, weight: 88 },
              { scheme: 'http', code: 500, spans: 7, weight: 21 },
            ],
            unattributed: { weight: 3, reason: 'sampled' },
          },
        }),
      },
    })
    open({ from, to })
    expect(
      await within(await findRegion('The errors')).findByText(
        'Only some traces are kept here, so the list holds fewer than 402. The counts above are complete.',
      ),
    ).toBeInTheDocument()
    expect(describedAs('By status')).toBe('All 402 errors')
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 292', '504 Gateway Timeout 89', '500 Internal Server Error 21'])
    expect(within(panel()).queryByText('No trace kept')).not.toBeInTheDocument()
    expect(within(panel()).queryByText(/no kept trace/)).not.toBeInTheDocument()
  })

  it('G: sampled, rows the kept traces weigh past the figure: scaled down to it, largest remainders rounding up', async () => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          stored: { spans: 139, weight: 415.2, capped: false },
          limited_by: ['sampled'],
          groups: {
            by: 'status',
            rows: [
              // 415.2 found where the figure counts 402: 290.85, 87.33 and 23.82. Rounded on their own they'd come to 415
              { scheme: 'http', code: 502, spans: 100, weight: 300.4 },
              { scheme: 'http', code: 504, spans: 30, weight: 90.2 },
              { scheme: 'http', code: 500, spans: 9, weight: 24.6 },
            ],
            unattributed: null,
          },
        }),
      },
    })
    open({ from, to })
    await within(await findRegion('The errors')).findByText(/^Only some traces are kept here/)
    expect(describedAs('By status')).toBe('All 402 errors')
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 291', '504 Gateway Timeout 87', '500 Internal Server Error 24'])
  })

  it('G: sampled, a row scaled down to 0 isn’t shown', async () => {
    // 15 found where the figure counts 3: 1.8, 0.6 and 0.6, the tie going to the earlier row
    const three = { total: 1812, errors: 3, bad: 3, sli: 0.998344, burn_rate: 0.33, p99_ms: 900 }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ figures: three }),
        requests: requestPage({
          matched: 3,
          spans: newestErrors(to, 5),
          stored: { spans: 5, weight: 15, capped: false },
          limited_by: ['sampled'],
          groups: {
            by: 'status',
            rows: [
              { scheme: 'http', code: 502, spans: 3, weight: 9 },
              { scheme: 'http', code: 504, spans: 1, weight: 3 },
              { scheme: 'http', code: 500, spans: 1, weight: 3 },
            ],
            unattributed: null,
          },
        }),
      },
    })
    open({ series: chartSeries({ buckets: [{ start: iso(from), ...three }] }), from, to })
    await screen.findByText('All 3 errors')
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 2', '500 Internal Server Error 1'])
  })

  describe('G: sampled, with the server’s rest row: it keeps its own count, and only what’s left of the figure is scaled', () => {
    it('part of the bucket is past the traces kept: Traces expired', async () => {
      // 240.6 found and 161.4 expired, 402 in all: Traces expired 161, and 241 shared out as 180.6 and 60.4
      serveDrill(api, {
        [from]: {
          requests: requestPage({
            limited_by: ['expired_before', 'sampled'],
            traces: heldTraces({ cut_by: 'kept', held_from: iso(at(12, 14, 38)), partly_expired: true }),
            link: { from: iso(at(12, 14, 38)) },
            stored: { spans: 81, weight: 240.6, capped: false },
            groups: {
              by: 'status',
              rows: [
                { scheme: 'http', code: 502, spans: 61, weight: 180.3 },
                { scheme: 'http', code: 504, spans: 20, weight: 60.3 },
              ],
              unattributed: { weight: 161.4, reason: 'expired_before' },
            },
          }),
        },
      })
      open({ from, to })
      await within(await findRegion('The errors')).findByText(/^Only some traces are kept here/)
      expect(describedAs('By status')).toBe('All 402 errors')
      expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 181', '504 Gateway Timeout 60', 'Traces expired 161'])
    })

    it('a few requests have no kept trace: the J row', async () => {
      // The server gives not_kept only when no other reason holds: this is the panel's rule for whichever rest it words.
      // 397.4 found and 4.6 with no kept trace, 402 in all: No trace kept 5, and 397 shared out as 289.51, 85.71 and 21.78
      serveDrill(api, {
        [from]: {
          requests: requestPage({
            limited_by: ['not_kept', 'sampled'],
            stored: { spans: 133, weight: 397.4, capped: false },
            groups: {
              by: 'status',
              rows: [
                { scheme: 'http', code: 502, spans: 97, weight: 289.8 },
                { scheme: 'http', code: 504, spans: 29, weight: 85.8 },
                { scheme: 'http', code: 500, spans: 7, weight: 21.8 },
              ],
              unattributed: { weight: 4.6, reason: 'not_kept' },
            },
          }),
        },
      })
      open({ from, to })
      expect(await screen.findByText("5 of these errors have no kept trace, so they can't be listed.")).toBeInTheDocument()
      expect(describedAs('By status')).toBe('All 402 errors')
      expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 289', '504 Gateway Timeout 86', '500 Internal Server Error 22', 'No trace kept 5'])
    })

    it.each([
      ['Traces expired', 'expired_before', heldTraces({ cut_by: 'kept', held_from: iso(at(12, 14, 38)), partly_expired: true })],
      ['Before 12 Nov 14:38', 'expired_before', heldTraces({ kept_days: null, cut_by: 'reach', held_from: iso(at(12, 14, 38)), partly_expired: true })],
      ['No trace kept', 'not_kept', heldTraces()],
    ] as const)('a rest that rounds to 0 isn’t shown, as a row scaled down to 0 isn’t: %s', async (_label, reason, traces) => {
      // 401.6 found and 0.4 the server can't attribute, 402 in all: no rest row, and all 402 shared out as 301.2 and 100.8
      serveDrill(api, {
        [from]: {
          requests: requestPage({
            limited_by: [reason, 'sampled'],
            traces,
            link: { from: traces.cut_by ? traces.held_from : iso(from) },
            stored: { spans: 134, weight: 401.6, capped: false },
            groups: {
              by: 'status',
              rows: [
                { scheme: 'http', code: 502, spans: 100, weight: 300.9 },
                { scheme: 'http', code: 504, spans: 34, weight: 100.7 },
              ],
              unattributed: { weight: 0.4, reason },
            },
          }),
        },
      })
      open({ from, to })
      await within(await findRegion('The errors')).findByText(/^Only some traces are kept here/)
      expect(describedAs('By status')).toBe('All 402 errors')
      expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 301', '504 Gateway Timeout 101'])
    })
  })

  it('H: part of the bucket is past the 7 days traces are kept', async () => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          limited_by: ['expired_before'],
          traces: heldTraces({ cut_by: 'kept', held_from: iso(at(12, 14, 38)), partly_expired: true }),
          link: { from: iso(at(12, 14, 38)) },
          stored: { spans: 240, weight: 240, capped: false },
          groups: {
            by: 'status',
            rows: [
              { scheme: 'http', code: 502, spans: 180, weight: 180 },
              { scheme: 'http', code: 504, spans: 60, weight: 60 },
            ],
            unattributed: { weight: 162, reason: 'expired_before' },
          },
        }),
      },
    })
    open({ from, to })
    expect(
      await screen.findByText('Traces are kept for 7 days, so this list starts at 12 Nov 14:38. The counts above cover the whole bucket.'),
    ).toBeInTheDocument()
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 180', '504 Gateway Timeout 60', 'Traces expired 162'])
    expect(within(region('By status')).getByText('Traces expired')).toHaveClass('text-text-3')
    // Open in Traces starts where the list does, at the traces still held, not at the bucket's start
    const traces = new URL(within(panel()).getByRole('link', { name: 'Open in Traces' }).getAttribute('href') as string, 'http://x')
    expect([traces.searchParams.get('from'), traces.searchParams.get('to')]).toEqual([iso(at(12, 14, 38)), iso(to)])
  })

  it('H: traces kept for a day, part of the bucket past them: the line says 1 day, in the approved singular', async () => {
    const kept = heldTraces({ kept_days: 1, cut_by: 'kept', held_from: iso(at(12, 14, 38)), partly_expired: true })
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          limited_by: ['expired_before'],
          traces: kept,
          link: { from: iso(at(12, 14, 38)) },
          stored: { spans: 240, weight: 240, capped: false },
          groups: {
            by: 'status',
            rows: [{ scheme: 'http', code: 502, spans: 240, weight: 240 }],
            unattributed: { weight: 162, reason: 'expired_before' },
          },
        }),
      },
    })
    open({ from, to })
    const line = await screen.findByText('Traces are kept for 1 day, so this list starts at 12 Nov 14:38. The counts above cover the whole bucket.')
    expect(line.textContent).toBe('Traces are kept for 1\u00a0day, so this list starts at 12\u00a0Nov\u00a014:38. The counts above cover the whole bucket.')
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 240', 'Traces expired 162'])
  })

  describe('H: a drag past the 7 days one list reaches, by what cut it', () => {
    // 3 Nov 12:00 to 12 Nov 12:00 on the 30-day chart's 6-hour buckets: the list reads its last 7 days
    const drag = at(3, 12)
    const end = at(12, 12)
    const figures = { total: 2_000_000, errors: 4906, bad: 4906, sli: 0.997547, burn_rate: 0.49, p99_ms: 900 }
    const series = chartSeries({
      from: iso(at(13, 0) - 30 * DAY),
      step_seconds: 21_600,
      resolution_seconds: 3600,
      buckets: [{ start: iso(drag), ...figures }],
    })
    const answers = (traces: ReturnType<typeof heldTraces>) => ({
      breakdown: breakdown({ from: iso(drag), to: iso(end), figures, by_time: { bar_seconds: 21_600, anchored: 'epoch', bars: [] }, traces }),
      // The page's ends are the selection's; where the list reads, the traces still held on, is its link's
      requests: requestPage({
        from: iso(drag),
        to: iso(end),
        link: { from: traces.held_from },
        matched: 4906,
        spans: newestErrors(end, 20),
        stored: { spans: 3860, weight: 3860, capped: false },
        limited_by: ['expired_before'],
        groups: {
          by: 'status',
          rows: [
            { scheme: 'http', code: 502, spans: 2861, weight: 2861 },
            { scheme: 'http', code: 504, spans: 902, weight: 902 },
            { scheme: 'http', code: 500, spans: 97, weight: 97 },
          ],
          unattributed: { weight: 1046, reason: 'expired_before' },
        },
        traces,
      }),
    })

    it('traces kept 7 days: the approved line, and By status’s rest is Traces expired', async () => {
      serveDrill(api, { [drag]: answers(heldTraces({ kept_days: 7, cut_by: 'kept', held_from: iso(at(5, 16, 8)), partly_expired: true })) })
      open({ series, from: drag, to: end })
      expect(
        await within(await findRegion('The errors')).findByText(
          'Traces are kept for 7 days, so this list starts at 5 Nov 16:08. The counts above cover the whole range.',
        ),
      ).toBeInTheDocument()
      expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 2,861', '504 Gateway Timeout 902', '500 Internal Server Error 97', 'Traces expired 1,046'])
      // Open in Traces starts where the list does, the link's start, not the drag's
      const traces = new URL(within(panel()).getByRole('link', { name: 'Open in Traces' }).getAttribute('href') as string, 'http://x')
      expect([traces.searchParams.get('from'), traces.searchParams.get('to')]).toEqual([iso(at(5, 16, 8)), iso(end)])
    })

    it('nothing deleted, the list’s reach cut it: the reach’s line, and By status’s rest is before the list’s start', async () => {
      serveDrill(api, { [drag]: answers(heldTraces({ kept_days: null, cut_by: 'reach', held_from: iso(at(5, 12)), partly_expired: true })) })
      open({ series, from: drag, to: end })
      expect(
        await within(await findRegion('The errors')).findByText(
          'A list covers at most the last 7 days of a range, so this one starts at 5 Nov 12:00. The counts above cover the whole range.',
        ),
      ).toBeInTheDocument()
      expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 2,861', '504 Gateway Timeout 902', '500 Internal Server Error 97', 'Before 5\u00a0Nov\u00a012:00 1,046'])
      expect(within(region('By status')).getByText('Before 5 Nov 12:00')).toHaveClass('text-text-3')
      // Open in Traces starts where the list does, as the server gives it
      const traces = new URL(within(panel()).getByRole('link', { name: 'Open in Traces' }).getAttribute('href') as string, 'http://x')
      expect([traces.searchParams.get('from'), traces.searchParams.get('to')]).toEqual([iso(at(5, 12)), iso(end)])
      // Neither says the traces were kept for some time: nothing is deleted
      expect(within(panel()).queryByText(/Traces are kept|Traces expired/)).not.toBeInTheDocument()
    })

    it('traces kept 30 days, the reach cut it: the reach’s words, not the 30 days', async () => {
      serveDrill(api, { [drag]: answers(heldTraces({ kept_days: 30, cut_by: 'reach', held_from: iso(at(5, 12)), partly_expired: true })) })
      open({ series, from: drag, to: end })
      expect(
        await within(await findRegion('The errors')).findByText(
          'A list covers at most the last 7 days of a range, so this one starts at 5 Nov 12:00. The counts above cover the whole range.',
        ),
      ).toBeInTheDocument()
      expect(breakdownRows('By status').slice(-1)).toEqual(['Before 5\u00a0Nov\u00a012:00 1,046'])
      expect(within(panel()).queryByText(/30 days/)).not.toBeInTheDocument()
    })
  })

  it('J: a few requests have no kept trace', async () => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          limited_by: ['not_kept'],
          stored: { spans: 398, weight: 398, capped: false },
          groups: {
            by: 'status',
            rows: [
              { scheme: 'http', code: 502, spans: 289, weight: 289 },
              { scheme: 'http', code: 504, spans: 86, weight: 86 },
              { scheme: 'http', code: 500, spans: 23, weight: 23 },
            ],
            unattributed: { weight: 4, reason: 'not_kept' },
          },
        }),
      },
    })
    open({ from, to })
    expect(await screen.findByText("4 of these errors have no kept trace, so they can't be listed.")).toBeInTheDocument()
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 289', '504 Gateway Timeout 86', '500 Internal Server Error 23', 'No trace kept 4'])
  })

  it('J: one request has no kept trace, in the singular', async () => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          limited_by: ['not_kept'],
          stored: { spans: 401, weight: 401, capped: false },
          groups: {
            by: 'status',
            rows: [
              { scheme: 'http', code: 502, spans: 290, weight: 290 },
              { scheme: 'http', code: 504, spans: 88, weight: 88 },
              { scheme: 'http', code: 500, spans: 23, weight: 23 },
            ],
            unattributed: { weight: 1, reason: 'not_kept' },
          },
        }),
      },
    })
    open({ from, to })
    expect(await screen.findByText("1 of these errors has no kept trace, so it can't be listed.")).toBeInTheDocument()
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 290', '504 Gateway Timeout 88', '500 Internal Server Error 23', 'No trace kept 1'])
  })

  describe('nothing kept to list: the line stands alone under the heading, with no "Showing 0 of …"', () => {
    const one = { total: 4911, errors: 1, bad: 1, sli: 0.999796, burn_rate: 0.04, p99_ms: 66 }
    const noneKept = (unattributed: { weight: number; reason: 'not_kept' | 'expired_before' }, more: Partial<DrillRequestPage> = {}) =>
      requestPage({
        matched: unattributed.weight,
        spans: [],
        stored: { spans: 0, weight: 0, capped: false },
        limited_by: [unattributed.reason],
        groups: { by: 'status', rows: [], unattributed },
        ...more,
      })

    it('the only error has no kept trace', async () => {
      serveDrill(api, { [from]: { breakdown: breakdown({ figures: one }), requests: noneKept({ weight: 1, reason: 'not_kept' }) } })
      open({ from, to })
      const line = await within(await findRegion('The errors')).findByText("1 of these errors has no kept trace, so it can't be listed.")
      // The heading, then the line: no list, and nothing heading one
      expect(region('The errors').querySelector('h3 + p')).toBe(line)
      expect(within(panel()).queryByText(/^Showing/)).not.toBeInTheDocument()
      expect(requestLinks('The errors')).toEqual([])
      expect(breakdownRows('By status')).toEqual(['No trace kept 1'])
    })

    it('none of the slow requests has a kept trace, in their words', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({
            slo_id: searchSlo.id,
            figures: { total: 3912, errors: 0, bad: 4, sli: 0.998977, burn_rate: 0.1, p99_ms: 900 },
            rule: { slow_over_ms: 304.437, sli_set: 'served', entry_lookback_days: 90 },
            group_by: 'duration',
            durations: [{ label_from_ms: 300, label_to_ms: null, from_ms: 304.437, to_ms: null, bad: 4 }],
          }),
          requests: noneKept({ weight: 4, reason: 'not_kept' }, { order: 'slowest', groups: null }),
        },
      })
      open({ slo: searchSlo, from, to })
      const line = await within(await findRegion('The slow requests')).findByText("4 of these slow requests have no kept trace, so they can't be listed.")
      expect(region('The slow requests').querySelector('h3 + p')).toBe(line)
      expect(within(panel()).queryByText(/^Showing/)).not.toBeInTheDocument()
    })

    it('every error is before where the list starts, past the traces kept', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({ figures: { ...one, errors: 3, bad: 3 } }),
          requests: noneKept(
            { weight: 3, reason: 'expired_before' },
            { traces: heldTraces({ cut_by: 'kept', held_from: iso(at(12, 14, 38)), partly_expired: true }), link: { from: iso(at(12, 14, 38)) } },
          ),
        },
      })
      open({ from, to })
      const line = await within(await findRegion('The errors')).findByText(
        'Traces are kept for 7 days, so this list starts at 12 Nov 14:38. The counts above cover the whole bucket.',
      )
      expect(region('The errors').querySelector('h3 + p')).toBe(line)
      expect(within(panel()).queryByText(/^Showing/)).not.toBeInTheDocument()
    })

    it('a list with a row keeps its "Showing" line over the J line', async () => {
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({ figures: { ...one, errors: 2, bad: 2 } }),
          requests: requestPage({
            matched: 2,
            spans: [span(at(12, 14, 40))],
            stored: { spans: 1, weight: 1, capped: false },
            limited_by: ['not_kept'],
            groups: { by: 'status', rows: [{ scheme: 'http', code: 502, spans: 1, weight: 1 }], unattributed: { weight: 1, reason: 'not_kept' } },
          }),
        },
      })
      open({ from, to })
      await within(await findRegion('The errors')).findByText("1 of these errors has no kept trace, so it can't be listed.")
      expect(describedAs('The errors')).toBe('Showing 1 of 2 · newest first · each opens its trace')
    })
  })

  describe('a bucket still filling up', () => {
    const last = at(12, 16)
    const filling = breakdown({
      from: iso(last),
      to: iso(AS_OF),
      in_progress: true,
      figures: { total: 830, errors: 40, bad: 40, sli: 0.9518, burn_rate: 9.6, p99_ms: 300 },
      by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(last, 60, [12, 14, 14]) },
    })
    /** The list's scan, to the chart's as_of: its rows add up to its own count, `matched`. */
    const scan = (rows: { code: number; weight: number }[]) =>
      requestPage({
        from: iso(last),
        to: iso(AS_OF),
        matched: rows.reduce((total, r) => total + r.weight, 0),
        spans: newestErrors(AS_OF, 4),
        groups: { by: 'status', rows: rows.map(r => ({ scheme: 'http', spans: r.weight, ...r })), unattributed: null },
      })

    it('By status rows that come to the figure, both counted to as_of: no No trace kept row, and no line under the errors', async () => {
      serveDrill(api, { [last]: { breakdown: filling, requests: scan([{ code: 502, weight: 30 }, { code: 504, weight: 10 }]) } })
      open({ from: last, to: last + Q })
      await screen.findByText('All 40 errors')
      await waitFor(() => expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 30', '504 Gateway Timeout 10']))
      expect(within(panel()).queryByText('No trace kept')).not.toBeInTheDocument()
      expect(within(panel()).queryByText(/no kept trace/)).not.toBeInTheDocument()
    })

    it('By status rows the scan found fewer of, with no reason from the server, are shown as found: the panel makes no row of its own', async () => {
      serveDrill(api, { [last]: { breakdown: filling, requests: scan([{ code: 502, weight: 25 }, { code: 504, weight: 5 }]) } })
      open({ from: last, to: last + Q })
      await screen.findByText('All 40 errors')
      await waitFor(() => expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 25', '504 Gateway Timeout 5']))
      expect(within(panel()).queryByText('No trace kept')).not.toBeInTheDocument()
      expect(within(panel()).queryByText(/no kept trace/)).not.toBeInTheDocument()
      expect(refetchChart).not.toHaveBeenCalled()
    })

    it('the server says some have no kept trace: its row and the line under the errors come together', async () => {
      serveDrill(api, {
        [last]: {
          breakdown: filling,
          requests: requestPage({
            from: iso(last),
            to: iso(AS_OF),
            matched: 40,
            spans: newestErrors(AS_OF, 4),
            stored: { spans: 36, weight: 36, capped: false },
            limited_by: ['not_kept'],
            groups: {
              by: 'status',
              rows: [
                { scheme: 'http', code: 502, spans: 26, weight: 26 },
                { scheme: 'http', code: 504, spans: 10, weight: 10 },
              ],
              unattributed: { weight: 4, reason: 'not_kept' },
            },
          }),
        },
      })
      open({ from: last, to: last + Q })
      expect(await within(await findRegion('The errors')).findByText("4 of these errors have no kept trace, so they can't be listed.")).toBeInTheDocument()
      expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 26', '504 Gateway Timeout 10', 'No trace kept 4'])
      expect(within(region('By status')).getByText('No trace kept')).toHaveClass('text-text-3')
    })

    it('By status rows from sampled traces the scan found fewer of are scaled up to the figure, as the line says only some are kept', async () => {
      // 35 found where the figure counts 40: 29.14 and 10.86
      serveDrill(api, {
        [last]: {
          breakdown: filling,
          requests: requestPage({
            from: iso(last),
            to: iso(AS_OF),
            matched: 40,
            spans: newestErrors(AS_OF, 4),
            stored: { spans: 14, weight: 35, capped: false },
            limited_by: ['sampled'],
            groups: {
              by: 'status',
              rows: [
                { scheme: 'http', code: 502, spans: 10, weight: 25.5 },
                { scheme: 'http', code: 504, spans: 4, weight: 9.5 },
              ],
              unattributed: { weight: 5, reason: 'sampled' },
            },
          }),
        },
      })
      open({ from: last, to: last + Q })
      expect(await within(await findRegion('The errors')).findByText(/^Only some traces are kept here/)).toBeInTheDocument()
      await waitFor(() => expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 29', '504 Gateway Timeout 11']))
    })

    it('By status rows the scan found more of are scaled to the figure, largest remainders rounding up; the chart isn’t read again', async () => {
      // 51 found where the figure counts 40: 23.53, 11.76 and 4.71. Rounded on their own they'd come to 41
      serveDrill(api, {
        [last]: { breakdown: filling, requests: scan([{ code: 502, weight: 30 }, { code: 504, weight: 15 }, { code: 500, weight: 6 }]) },
      })
      open({ from: last, to: last + Q })
      await screen.findByText('All 40 errors')
      await waitFor(() => expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 23', '504 Gateway Timeout 12', '500 Internal Server Error 5']))
      // The list still names what it read. Its count above the figure on a live bucket reads the figures again, once, and
      // never the chart: these count 40 again, so that's where it stops
      expect(await screen.findByText('Showing 4 of 40 · newest first · each opens its trace')).toBeInTheDocument()
      await act(async () => {})
      expect(api.callsTo('GET /api/slos/:id/breakdown')).toHaveLength(2)
      expect(refetchChart).not.toHaveBeenCalled()
    })

    it('a By status row scaled down to 0 isn’t shown: the figure hasn’t counted its requests yet', async () => {
      // 50 found where the figure counts 3: 2.4, 0.3, 0.18, 0.06 and 0.06. Only 502 reaches a whole request
      const three = { ...filling, figures: { ...filling.figures, errors: 3, bad: 3 }, by_time: { ...filling.by_time, bars: bars(last, 60, [1, 1, 1]) } }
      serveDrill(api, {
        [last]: {
          breakdown: three,
          requests: scan([
            { code: 502, weight: 40 },
            { code: 504, weight: 5 },
            { code: 500, weight: 3 },
            { code: 503, weight: 1 },
            { code: 404, weight: 1 },
          ]),
        },
      })
      open({ from: last, to: last + Q })
      await screen.findByText('All 3 errors')
      await waitFor(() => expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 3']))
      expect(refetchChart).not.toHaveBeenCalled()
    })

    describe('the sections read from the rollups, a moment apart from the figure', () => {
      const wide = (operations: SloBreakdown['operations']) => ({ ...filling, slo_id: checkoutSlo.id, group_by: 'operation' as const, operations })
      const slow = (durations: SloBreakdown['durations']) => ({
        ...filling,
        slo_id: searchSlo.id,
        figures: { total: 830, errors: 2, bad: 10, sli: 0.987952, burn_rate: 1.2048, p99_ms: 1300 },
        rule: { slow_over_ms: 304.437, sli_set: 'served' as const, entry_lookback_days: 90 },
        group_by: 'duration' as const,
        durations,
      })
      const band = (from: number, to: number | null, bad: number) => ({ label_from_ms: from, label_to_ms: to, from_ms: from, to_ms: to, bad })
      const listed = (matched: number) => requestPage({ from: iso(last), to: iso(AS_OF), matched, spans: newestErrors(AS_OF, 4), groups: null })

      it('By operation counted short of the figure is scaled up to it, largest remainders rounding up', async () => {
        // 30 where the figure counts 40: 26.67 and 13.33
        serveDrill(api, {
          [last]: {
            breakdown: wide({
              rows: [
                { operation: 'POST /payments', total: 400, bad: 20, sli: 0.95 },
                { operation: 'GET /cart', total: 430, bad: 10, sli: 0.976744 },
              ],
              others: null,
            }),
            requests: listed(40),
          },
        })
        open({ slo: checkoutSlo, from: last, to: last + Q })
        await screen.findByText('All 40 errors')
        expect(breakdownRows('By operation')).toEqual(['POST /payments 27', 'GET /cart 13'])
      })

      it('By operation counted past the figure is scaled down to it, the others too', async () => {
        // 60 where the figure counts 40: 26.67, 10 and 3.33
        serveDrill(api, {
          [last]: {
            breakdown: wide({
              rows: [
                { operation: 'POST /payments', total: 400, bad: 40, sli: 0.9 },
                { operation: 'GET /cart', total: 300, bad: 15, sli: 0.95 },
              ],
              others: { operations: 3, total: 130, bad: 5 },
            }),
            requests: listed(40),
          },
        })
        open({ slo: checkoutSlo, from: last, to: last + Q })
        await screen.findByText('All 40 errors')
        expect(breakdownRows('By operation')).toEqual(['POST /payments 27', 'GET /cart 10', '3 other operations 3'])
      })

      it('By duration counted past the figure is scaled down to it', async () => {
        // 15 where the figure counts 10: 6, 2.67 and 1.33
        serveDrill(api, { [last]: { breakdown: slow([band(300, 1000, 9), band(1000, 3000, 4), band(3000, null, 2)]), requests: listed(10) } })
        open({ slo: searchSlo, from: last, to: last + Q })
        await screen.findByText('All 10 over 300 ms')
        expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 6', '1\u00a0s to 3\u00a0s 3', 'Over 3\u00a0s 1'])
      })

      it('By duration counted short of the figure is scaled up to it, a band with none still shown at 0', async () => {
        // 5 where the figure counts 10: 6, 4 and 0
        serveDrill(api, { [last]: { breakdown: slow([band(300, 1000, 3), band(1000, 3000, 2), band(3000, null, 0)]), requests: listed(10) } })
        open({ slo: searchSlo, from: last, to: last + Q })
        await screen.findByText('All 10 over 300 ms')
        expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 6', '1\u00a0s to 3\u00a0s 4', 'Over 3\u00a0s 0'])
      })

      it('a band By duration scales down to 0 still shows, at 0, so the shape stays the same', async () => {
        // 20 where the figure counts 10: 9, 0.5 and 0.5, the tie going to the earlier band
        serveDrill(api, { [last]: { breakdown: slow([band(300, 1000, 18), band(1000, 3000, 1), band(3000, null, 1)]), requests: listed(10) } })
        open({ slo: searchSlo, from: last, to: last + Q })
        await screen.findByText('All 10 over 300 ms')
        expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 9', '1\u00a0s to 3\u00a0s 1', 'Over 3\u00a0s 0'])
      })

      it('a race leaving every band at 0 under a figure above 0 still shows the bands, each as found', async () => {
        serveDrill(api, { [last]: { breakdown: slow([band(300, 1000, 0), band(1000, 3000, 0), band(3000, null, 0)]), requests: listed(10) } })
        open({ slo: searchSlo, from: last, to: last + Q })
        await screen.findByText('All 10 over 300 ms')
        expect(breakdownRows('By duration')).toEqual(['300\u00a0ms to 1\u00a0s 0', '1\u00a0s to 3\u00a0s 0', 'Over 3\u00a0s 0'])
      })

      it('a settled bucket’s rows aren’t scaled: each is rounded as it is', async () => {
        serveDrill(api, {
          [from]: {
            breakdown: breakdown({
              slo_id: checkoutSlo.id,
              group_by: 'operation',
              operations: {
                rows: [
                  { operation: 'POST /payments', total: 1812, bad: 380, sli: 0.790287 },
                  { operation: 'GET /cart', total: 7410, bad: 41, sli: 0.994467 },
                ],
                others: null,
              },
            }),
            requests: requestPage({ groups: null }),
          },
        })
        open({ slo: checkoutSlo, from, to })
        await screen.findByText('All 402 errors')
        expect(breakdownRows('By operation')).toEqual(['POST /payments 380', 'GET /cart 41'])
      })
    })
  })

  it('I: too many to count in time: By status says so, the list shows what it found', async () => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({ limited_by: ['uncounted'], stored: { spans: null, weight: null, capped: false }, groups: null }),
      },
    })
    open({ from, to })
    expect(await screen.findByText(SORT_BUCKET)).toBeInTheDocument()
    expect(within(region('By status')).queryAllByRole('listitem')).toEqual([])
    expect(describedAs('The errors')).toBe('Showing 20 of 402 · newest first · each opens its trace')
    expect(requestLinks('The errors')).toHaveLength(20)
  })

  it('I: a capped count hides By status the same way', async () => {
    serveDrill(api, { [from]: { requests: requestPage({ limited_by: ['capped'], stored: { spans: 10_000, weight: 10_000, capped: true } }) } })
    open({ from, to })
    expect(await screen.findByText(SORT_BUCKET)).toBeInTheDocument()
  })

  it('I: a list refused as too costly says so in both places; the counts above stay', async () => {
    serveDrill(api, { [from]: { requests: () => failed(422, 'The read is too costly: narrow it') } })
    open({ from, to })
    expect(await screen.findByText(LIST_BUCKET)).toBeInTheDocument()
    expect(within(region('By status')).getByText(SORT_BUCKET)).toBeInTheDocument()
    expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests')
    // Open in Traces stays, from the selection's own start, as for a list nothing cut short
    expect(tracesParams()).toMatchObject({ from: drillTime(from), to: drillTime(to), tab: 'errors' })
  })

  it('a list that fails otherwise says so in its own place, and Try again reads it again', async () => {
    let fails = true
    serveDrill(api, { [from]: { requests: () => (fails ? refused(404, 'Not found') : ok(requestPage())) } })
    const user = userEvent.setup()
    open({ from, to })
    const list = await findRegion('The errors')
    await within(list).findByRole('button', { name: 'Try again' })
    expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests')
    fails = false
    await user.click(within(list).getByRole('button', { name: 'Try again' }))
    expect(await within(list).findByText('Showing 20 of 402 · newest first · each opens its trace')).toBeInTheDocument()
  })
})

describe('busy or down: each section that can’t read says so in its own place', () => {
  const from = at(12, 14, 30)
  const NOT_LOADED = "Couldn't load this."

  it('a store that can’t answer (503): the figures, By status and the list say so, and Try again reads them again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let down = true
    serveDrill(api, { [from]: { breakdown: () => (down ? failed(503, 'The telemetry store is not answering') : ok(breakdown())) } })
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    open({ from, to: from + Q })
    // A read is tried twice more, a second and then two apart, before it gives up
    await act(() => vi.advanceTimersByTimeAsync(3_000))
    await waitFor(() => expect(within(panel()).getAllByText(NOT_LOADED)).toHaveLength(3))
    expect(panel().querySelector('dl')).toBeNull()
    expect(within(region('By status')).getByRole('button', { name: 'Try again' })).toBeInTheDocument()
    expect(within(region('The errors')).getByRole('button', { name: 'Try again' })).toBeInTheDocument()
    // The sections that read elsewhere still show
    expect(await within(region('What the agents did')).findByText('Nothing recorded for this SLO from 14:30 to 15:45.')).toBeInTheDocument()
    down = false
    await user.click(within(region('The errors')).getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')).toBeInTheDocument()
    expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests')
    expect(within(panel()).queryByText(NOT_LOADED)).not.toBeInTheDocument()
  })

  it('a server turned away as busy (429): asked once more after 2 s, then the list and By status say so', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let busy = true
    serveDrill(api, { [from]: { requests: () => (busy ? failed(429, 'Too many drill reads at once') : ok(requestPage())) } })
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    open({ from, to: from + Q })
    await waitFor(() => expect(api.callsTo('GET /api/slos/:id/bad-requests')).toHaveLength(1))
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    await waitFor(() => expect(within(region('The errors')).getByText(NOT_LOADED)).toBeInTheDocument())
    expect(api.callsTo('GET /api/slos/:id/bad-requests')).toHaveLength(2)
    expect(within(region('By status')).getByText(NOT_LOADED)).toBeInTheDocument()
    // The figures, from the rollups, still hold
    expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests')
    busy = false
    await user.click(within(region('The errors')).getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')).toBeInTheDocument()
  })
})

// Try again goes as its section reads again, so focus goes to that section's heading
// (outside the Tab order), with the ring only when Try again was pressed by a key; it stays there as the read ends, in
// or failed again, and nothing moves it a second time. The figures have no heading of their own: the panel's
describe('Try again puts focus on its section’s heading', () => {
  const from = at(12, 14, 30)
  const heading = (name: string) => within(region(name)).getByRole('heading', { level: 3 })

  it.each([
    ['a mouse click', false],
    ['Enter', true],
    ['Space', true],
  ] as [string, boolean][])('the list’s Try again by %s: its heading has focus, the ring as it was pressed, and keeps it as the list comes in', async (how, ring) => {
    let fails = true
    serveDrill(api, { [from]: { requests: () => (fails ? refused(404, 'Not found') : ok(requestPage())) } })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const list = await findRegion('The errors')
    const again = await within(list).findByRole('button', { name: 'Try again' })
    const title = heading('The errors')
    expect(title).toHaveAttribute('tabindex', '-1')
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    fails = false
    if (how === 'a mouse click') await user.click(again)
    else {
      act(() => again.focus())
      focus.mockClear()
      await user.keyboard(how === 'Enter' ? '{Enter}' : ' ')
    }
    expect(title).toHaveFocus()
    expect(await within(list).findByText('Showing 20 of 402 · newest first · each opens its trace')).toBeInTheDocument()
    expect(title).toHaveFocus()
    // Told once, as it was pressed, and nothing since
    expect(focus.mock.calls.filter((_, i) => focus.mock.contexts[i] === title)).toEqual([[{ focusVisible: ring }]])
    // (a mouse press puts focus on the button itself first, as a browser does)
    expect(focus.mock.contexts.filter(c => c !== title && c !== again)).toEqual([])
  })

  it('What the agents did’s Try again, its read failing again: its heading keeps focus, and the new Try again takes none', async () => {
    serveDrill(api, { [from]: { activity: () => refused(400, 'Bad range') } })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const agents = await findRegion('What the agents did')
    await user.click(await within(agents).findByRole('button', { name: 'Try again' }))
    const title = heading('What the agents did')
    expect(title).toHaveFocus()
    expect(await within(agents).findByRole('button', { name: 'Try again' })).toBeInTheDocument()
    await act(() => new Promise(resolve => setTimeout(resolve, 50)))
    expect(title).toHaveFocus()
  })

  it('the figures’ Try again, with no heading of their own: the panel’s heading has focus, and keeps it as they come in', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let down = true
    serveDrill(api, { [from]: { breakdown: () => (down ? failed(503, 'The telemetry store is not answering') : ok(breakdown())) } })
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    open({ from, to: from + Q })
    await act(() => vi.advanceTimersByTimeAsync(3_000))
    await waitFor(() => expect(within(panel()).getAllByText("Couldn't load this.").length).toBeGreaterThan(1))
    // The figures' line is the first, above every section
    const figuresAgain = within(panel()).getAllByRole('button', { name: 'Try again' })[0]!
    expect(figuresAgain.closest('section')).toBeNull()
    down = false
    await user.click(figuresAgain)
    const title = within(panel()).getByRole('heading', { level: 2 })
    expect(title).toHaveFocus()
    await waitFor(() => expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests'))
    expect(title).toHaveFocus()
  })
})

// After Try again a section shows exactly what a first load would show, its usual line when it has
// nothing to list included ("No deploys from …", "Nothing recorded for this SLO from …"), and it never goes where a
// first load would show it: its heading keeps focus. Where a first load would show no section at all (By status with
// nothing bad, the list with no requests at all), it goes as it would have, and focus goes to the panel's heading,
// never to nothing, with the ring only when Try again was pressed by a key. Each read failing first, then in with
// nothing and with rows, by a mouse click and by Enter
describe('Try again, then what a first load would show', () => {
  const from = at(12, 14, 30)
  const ways = [
    ['a mouse click', false],
    ['Enter', true],
  ] as [string, boolean][]
  const none = { total: 1812, errors: 0, bad: 0, sli: 1, burn_rate: 0, p99_ms: 180 }
  const noRequests = { total: 0, errors: 0, bad: 0, sli: null, burn_rate: null, p99_ms: null }
  type User = ReturnType<typeof userEvent.setup>

  // Forced colours outline what has focus, and nothing else. Each section's heading, where Try again
  // puts focus, has Tailwind's focus:outline-none (a transparent outline only while it has focus, which forced colours
  // draw), never the unconditional outline-none, which they drew round it with focus anywhere; its ring after a key stays
  it('every section’s heading has Tailwind’s focus:outline-none and the ring after a key, never the unconditional outline-none', async () => {
    open({ from, to: from + Q })
    await findRegion('What the agents did')
    const titles = within(panel()).getAllByRole('heading', { level: 3 })
    expect(titles.length).toBeGreaterThan(1)
    for (const title of titles) {
      expect(title).toHaveAttribute('tabindex', '-1')
      expect(title).toHaveClass('focus:outline-none', 'focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-0', 'focus-visible:outline-accent')
      expect(title).not.toHaveClass('outline-none')
    }
  })
  /** Try again in `scope`, pressed `how`; the focus() calls from then on. */
  async function tryAgain(user: User, scope: HTMLElement, how: string, index = 0) {
    const again = (await within(scope).findAllByRole('button', { name: 'Try again' }))[index]!
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    if (how === 'a mouse click') await user.click(again)
    else {
      act(() => again.focus())
      focus.mockClear()
      await user.keyboard('{Enter}')
    }
    return { focus, again }
  }
  /** What focus() was told on `el`, and on anything but `el` and Try again. */
  const told = (focus: { mock: { calls: unknown[][]; contexts: unknown[] } }, el: Element, again: Element) => ({
    on: focus.mock.calls.filter((_, i) => focus.mock.contexts[i] === el),
    elsewhere: focus.mock.contexts.filter(c => c !== el && c !== again),
  })
  const panelHeading = () => within(panel()).getByRole('heading', { level: 2 })
  const sectionHeading = (name: string | RegExp) => within(region(name)).getByRole('heading', { level: 3 })
  /** The breakdown failing until `down` says otherwise, then answering `figures` (the list, its rows). */
  function breakdownDown(figures: SloBreakdown['figures'] | null) {
    const state = { down: true }
    serveDrill(api, {
      [from]: {
        breakdown: () => (state.down ? refused(400, 'Bad range') : ok(breakdown(figures ? { figures } : {}))),
      },
    })
    return state
  }

  it.each(ways)('What the agents did, its read in with nothing, by %s: its line on nothing recorded, its heading keeping focus', async (how, ring) => {
    let fails = true
    serveDrill(api, { [from]: { activity: req => (fails ? refused(400, 'Bad range') : auditPages([])(req)) } })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const agents = await findRegion('What the agents did')
    fails = false
    const { focus, again } = await tryAgain(user, agents, how)
    const title = sectionHeading('What the agents did')
    expect(await within(agents).findByText('Nothing recorded for this SLO from 14:30 to 15:45.')).toBeInTheDocument()
    expect(title).toHaveFocus()
    expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  it.each(ways)('What the agents did, its read in with rows, by %s: the rows, its heading keeping focus', async (how, ring) => {
    let fails = true
    serveDrill(api, { [from]: { activity: req => (fails ? refused(400, 'Bad range') : auditPages(OUTAGE_ACTIVITY)(req)) } })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const agents = await findRegion('What the agents did')
    fails = false
    const { focus, again } = await tryAgain(user, agents, how)
    const title = sectionHeading('What the agents did')
    // As a first load lists them: this SLO's rows, the other SLO's alert left out by the API
    await waitFor(() => expect(timedRows('What the agents did')).toHaveLength(2))
    expect(timedRows('What the agents did')[1]).toBe('14:52 | sam · Added a correction window: payment-gateway outage')
    expect(within(agents).queryByText(/^Nothing recorded/)).not.toBeInTheDocument()
    expect(title).toHaveFocus()
    expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  it.each(ways)('What changed, its read in with no deploys, by %s: its line on no deploys, its heading keeping focus', async (how, ring) => {
    let fails = true
    serveDrill(api, { [from]: { deploys: () => (fails ? refused(400, 'Bad range') : ok([])) } })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const changes = await findRegion('What changed')
    fails = false
    const { focus, again } = await tryAgain(user, changes, how)
    const title = sectionHeading('What changed')
    expect(await within(changes).findByText('No deploys from 13:30 to 14:45.')).toBeInTheDocument()
    expect(title).toHaveFocus()
    expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  it.each(ways)('What changed, its read in with a deploy, by %s: the deploy, its heading keeping focus', async (how, ring) => {
    let fails = true
    serveDrill(api, { [from]: { deploys: () => (fails ? refused(400, 'Bad range') : ok([OUTAGE_DEPLOY])) } })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const changes = await findRegion('What changed')
    fails = false
    const { focus, again } = await tryAgain(user, changes, how)
    const title = sectionHeading('What changed')
    expect(await within(changes).findByText('Deployed v2.3.1')).toBeInTheDocument()
    expect(within(changes).queryByText(/^No deploys/)).not.toBeInTheDocument()
    expect(title).toHaveFocus()
    expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  it.each(ways)('By status, the figures’ read in with nothing bad, by %s: no section, as a first load shows none, and focus on the panel’s heading', async (how, ring) => {
    const state = breakdownDown(none)
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const byStatus = await findRegion('By status')
    state.down = false
    const { focus, again } = await tryAgain(user, byStatus, how)
    await screen.findByText('No errors in this bucket.')
    expect(queryRegion('By status')).toBeNull()
    expect(panelHeading()).toHaveFocus()
    // Its own heading first, as Try again went; then the panel's, as the section went with it, the ring the same, and
    // nothing else (a mouse press puts focus on Try again itself first, as a browser does)
    expect(told(focus, panelHeading(), again).on).toEqual([[{ focusVisible: ring }]])
    expect(focus.mock.calls.filter((_, i) => (focus.mock.contexts[i] as Element).tagName === 'H3')).toEqual([[{ focusVisible: ring }]])
    expect(focus.mock.contexts.filter(c => c !== again)).toHaveLength(2)
  })

  it.each(ways)('By status, the figures’ read in with rows, by %s: its rows, its heading keeping focus', async (how, ring) => {
    const state = breakdownDown(null)
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const byStatus = await findRegion('By status')
    state.down = false
    const { focus, again } = await tryAgain(user, byStatus, how)
    const title = sectionHeading('By status')
    expect(await within(byStatus).findByRole('list', { name: 'By status' })).toBeInTheDocument()
    expect(title).toHaveFocus()
    expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  // By operation on a service-wide SLO, By duration on a latency SLO: the same breakdown section, in its other forms
  const forms = [
    [
      'By operation',
      checkoutSlo,
      { group_by: 'operation', operations: { rows: [{ operation: 'POST /payments', total: 1812, bad: 402, sli: 0.778146 }], others: null } },
    ],
    [
      'By duration',
      searchSlo,
      {
        rule: { slow_over_ms: 304.437, sli_set: 'served', entry_lookback_days: 90 },
        group_by: 'duration',
        durations: [
          { label_from_ms: 300, label_to_ms: 1000, from_ms: 304.437, to_ms: 1002.058, bad: 302 },
          { label_from_ms: 1000, label_to_ms: null, from_ms: 1002.058, to_ms: null, bad: 100 },
        ],
      },
    ],
  ] as [string, SloInfo, Partial<SloBreakdown>][]
  const outcomes = [
    ['with nothing bad: no section, as a first load shows none, and focus on the panel’s heading', true],
    ['with rows: its rows, its heading keeping focus', false],
  ] as [string, boolean][]
  it.each(forms.flatMap(([name, slo, form]) => outcomes.flatMap(([then, nothingBad]) => ways.map(([how, ring]) => [name, then, how, slo, form, ring, nothingBad] as const))))(
    '%s, the figures’ read in %s (by %s)',
    async (name, _, how, slo, form, ring, nothingBad) => {
      const state = { down: true }
      serveDrill(api, {
        [from]: {
          breakdown: () =>
            state.down ? refused(400, 'Bad range') : ok(breakdown({ slo_id: slo.id, ...form, ...(nothingBad ? { figures: none, operations: null, durations: [] } : {}) })),
          requests: requestPage({ groups: null }),
        },
      })
      const user = userEvent.setup()
      open({ slo, from, to: from + Q })
      const section = await findRegion(name)
      state.down = false
      const { focus, again } = await tryAgain(user, section, how)
      if (nothingBad) {
        // The list's line on none, as a first load has it
        await screen.findByText(/^No (errors|requests over \S+ ms) in this bucket\.$/)
        expect(queryRegion(name)).toBeNull()
        expect(panelHeading()).toHaveFocus()
        expect(told(focus, panelHeading(), again).on).toEqual([[{ focusVisible: ring }]])
      } else {
        const title = sectionHeading(name)
        expect(await within(section).findByRole('list', { name })).toBeInTheDocument()
        expect(title).toHaveFocus()
        expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
      }
    },
  )

  it.each(ways)('the list, the figures’ read in with no requests at all, by %s: no section, as a first load shows none, and focus on the panel’s heading', async (how, ring) => {
    const state = breakdownDown(noRequests)
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const list = await findRegion('The errors')
    state.down = false
    const { focus, again } = await tryAgain(user, list, how)
    await screen.findByText('No requests in this bucket.')
    expect(queryRegion('The errors')).toBeNull()
    expect(queryRegion('By status')).toBeNull()
    expect(panelHeading()).toHaveFocus()
    expect(told(focus, panelHeading(), again).on).toEqual([[{ focusVisible: ring }]])
    expect(focus.mock.calls.filter((_, i) => (focus.mock.contexts[i] as Element).tagName === 'H3')).toEqual([[{ focusVisible: ring }]])
    expect(focus.mock.contexts.filter(c => c !== again)).toHaveLength(2)
  })

  it.each(ways)('the list, the figures’ read in with requests and none bad, by %s: its line on none, its heading keeping focus', async (how, ring) => {
    const state = breakdownDown(none)
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const list = await findRegion('The errors')
    state.down = false
    const { focus, again } = await tryAgain(user, list, how)
    const title = sectionHeading('The errors')
    expect(await within(list).findByText('No errors in this bucket.')).toBeInTheDocument()
    expect(title).toHaveFocus()
    expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  it.each(ways)('the list, the figures’ read in with rows, by %s: its rows, its heading keeping focus', async (how, ring) => {
    const state = breakdownDown(null)
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const list = await findRegion('The errors')
    state.down = false
    const { focus, again } = await tryAgain(user, list, how)
    const title = sectionHeading('The errors')
    expect(await within(list).findByText('Showing 20 of 402 · newest first · each opens its trace')).toBeInTheDocument()
    expect(title).toHaveFocus()
    expect(told(focus, title, again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  it.each(ways)('the figures, their read in with no requests, by %s: their line on none, the panel’s heading keeping focus', async (how, ring) => {
    const state = breakdownDown(noRequests)
    const user = userEvent.setup()
    open({ from, to: from + Q })
    // The figures' line is the first, above every section
    await waitFor(() => expect(within(panel()).getAllByText("Couldn't load this.").length).toBeGreaterThan(1))
    state.down = false
    const { focus, again } = await tryAgain(user, panel(), how)
    expect(again.closest('section')).toBeNull()
    expect(await within(panel()).findByText('No requests in this bucket.')).toBeInTheDocument()
    expect(panelHeading()).toHaveFocus()
    expect(told(focus, panelHeading(), again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })

  it.each(ways)('the figures, their read in with rows, by %s: the cells, the panel’s heading keeping focus', async (how, ring) => {
    const state = breakdownDown(null)
    const user = userEvent.setup()
    open({ from, to: from + Q })
    await waitFor(() => expect(within(panel()).getAllByText("Couldn't load this.").length).toBeGreaterThan(1))
    state.down = false
    const { focus, again } = await tryAgain(user, panel(), how)
    await waitFor(() => expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests'))
    expect(panelHeading()).toHaveFocus()
    expect(told(focus, panelHeading(), again)).toEqual({ on: [[{ focusVisible: ring }]], elsewhere: [] })
  })
})

describe('Open in Traces, whatever the list’s read is doing', () => {
  const from = at(12, 14, 30)
  const to = from + Q
  /** A read that answers only once it's let go. */
  const held = () => {
    let release = () => {}
    const gate = new Promise<void>(resolve => (release = resolve))
    return {
      release,
      answer: (response: () => ReturnType<typeof ok>) => async () => {
        await gate
        return response()
      },
    }
  }
  /** The list's link, its range as the server writes one: to the second, its as_of as the chart gave it. */
  const listPage = (overrides: Parameters<typeof requestPage>[0] = {}) =>
    requestPage({ ...overrides, link: { from: drillTime(from), to: drillTime(to), ...overrides.link } })
  const UNCUT = { service: 'checkout', operation: 'POST /payments', entry: 'served', tab: 'errors', from: drillTime(from), to: drillTime(to) }

  it('loading, then in and nothing cut it: from the selection’s own start, the same link the list then gives', async () => {
    const list = held()
    serveDrill(api, { [from]: { requests: list.answer(() => ok(listPage(), { has_more: true })) } })
    open({ from, to })
    await waitFor(() => expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests'))
    expect(within(region('The errors')).queryByText(/^Showing/)).not.toBeInTheDocument()
    const loading = traces()?.getAttribute('href')
    expect(tracesParams()).toEqual(UNCUT)
    list.release()
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(traces()?.getAttribute('href')).toBe(loading)
  })

  it('loading, then in and cut by the traces kept: from where the figures’ traces say the list reads, the same link it then gives', async () => {
    const list = held()
    // The server's own time, as both reads write held_from
    const kept = heldTraces({ cut_by: 'kept', held_from: drillTime(at(12, 14, 38)), partly_expired: true })
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ traces: kept }),
        requests: list.answer(() => ok(listPage({ limited_by: ['expired_before'], traces: kept, link: { from: drillTime(at(12, 14, 38)) } }))),
      },
    })
    open({ from, to })
    await waitFor(() => expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests'))
    const loading = traces()?.getAttribute('href')
    expect(tracesParams()).toEqual({ ...UNCUT, from: drillTime(at(12, 14, 38)) })
    list.release()
    await screen.findByText(/^Traces are kept for 7/)
    expect(traces()?.getAttribute('href')).toBe(loading)
  })

  it('loading, then in holding none because nothing of it is kept: there from the figures, gone with the list', async () => {
    const list = held()
    const one = { total: 4911, errors: 1, bad: 1, sli: 0.999796, burn_rate: 0.04, p99_ms: 66 }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ figures: one }),
        requests: list.answer(() =>
          ok(
            listPage({
              matched: 1,
              spans: [],
              stored: { spans: 0, weight: 0, capped: false },
              limited_by: ['not_kept'],
              groups: { by: 'status', rows: [], unattributed: { weight: 1, reason: 'not_kept' } },
            }),
          ),
        ),
      },
    })
    open({ from, to })
    await waitFor(() => expect(cells()[0]).toBe('Errors · 1 · of 4,911 requests'))
    // While the list is read the figures can't tell: it's there, as ever, and a keyboard can be on it
    expect(tracesParams()).toEqual(UNCUT)
    act(() => traces()?.focus())
    list.release()
    await screen.findByText("1 of these errors has no kept trace, so it can't be listed.")
    // No control that does nothing: the Traces page would list none of it
    expect(traces()).toBeNull()
    // Focus it had goes on to the next control, not to the page
    expect(within(panel()).getByRole('button', { name: 'Zoom page to this' })).toHaveFocus()
    expect(within(panel()).getByRole('button', { name: 'Copy link' })).toBeInTheDocument()
  })

  it('in with one row and the rest not kept: it stays, from where the list reads', async () => {
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ figures: { total: 4911, errors: 2, bad: 2, sli: 0.9996, burn_rate: 0.08, p99_ms: 66 } }),
        requests: listPage({
          matched: 2,
          spans: [span(at(12, 14, 40))],
          stored: { spans: 1, weight: 1, capped: false },
          limited_by: ['not_kept'],
          groups: { by: 'status', rows: [{ scheme: 'http', code: 502, spans: 1, weight: 1 }], unattributed: { weight: 1, reason: 'not_kept' } },
        }),
      },
    })
    open({ from, to })
    await screen.findByText("1 of these errors has no kept trace, so it can't be listed.")
    expect(tracesParams()).toEqual(UNCUT)
  })

  describe('a drag past the 7 days one list reaches back: never longer than the Traces page lists', () => {
    // 3 Nov 12:00 to 12 Nov 12:00 on the 30-day chart's 6-hour buckets, read in hours: the list reads its last 7 days.
    // Each on a bucket's edge, as a real drag's is: the buckets fall every 6 hours from the epoch, in UTC, and the link
    // rounds the list's end up to the hour from the epoch, as the server does. A local 12:00 in a zone off the UTC hour
    // (+05:30, -03:30) isn't on one, so it's taken back to the edge before it, still before the chart's as_of
    const edge = (t: number) => Math.floor(t / (6 * HOUR)) * 6 * HOUR
    const drag = edge(at(3, 12))
    const end = edge(at(12, 12))
    const figures = { total: 2_000_000, errors: 4906, bad: 4906, sli: 0.997547, burn_rate: 0.49, p99_ms: 900 }
    const series = () => chartSeries({ from: iso(edge(at(13, 0) - 30 * DAY)), step_seconds: 21_600, resolution_seconds: 3600, buckets: [{ start: iso(drag), ...figures }] })
    const reach = heldTraces({ kept_days: null, cut_by: 'reach', held_from: drillTime(end - 7 * DAY), partly_expired: true })
    const READS = { ...UNCUT, from: drillTime(end - 7 * DAY), to: drillTime(end) }
    const page = () =>
      ok(requestPage({ from: iso(drag), to: iso(end), matched: 4906, limited_by: ['expired_before'], traces: reach, link: { from: READS.from, to: READS.to } }))
    const serve = (requests: StubHandler) =>
      serveDrill(api, {
        [drag]: {
          breakdown: breakdown({ from: iso(drag), to: iso(end), figures, by_time: { bar_seconds: 21_600, anchored: 'epoch', bars: [] }, traces: reach }),
          requests,
        },
      })
    /** How long the link's range is. */
    const linkLength = () => {
      const params = tracesParams() as { from: string; to: string }
      return Date.parse(params.to) - Date.parse(params.from)
    }

    it('loading, then in: from where the list reads, never the drag’s start, the same link the list then gives', async () => {
      const list = held()
      serve(list.answer(page))
      open({ series: series(), from: drag, to: end })
      await waitFor(() => expect(cells()[0]).toBe('Errors · 4,906 · of 2,000,000 requests'))
      expect(tracesParams()).toEqual(READS)
      expect(linkLength()).toBe(7 * DAY)
      list.release()
      await screen.findByText(/^A list covers at most the last 7/)
      expect(tracesParams()).toEqual(READS)
    })

    it('refused as too costly: the same, for good', async () => {
      serve(() => failed(422, 'The read is too costly: narrow it'))
      open({ series: series(), from: drag, to: end })
      expect(await screen.findByText('Too many errors to list for this range. Pick a shorter one.')).toBeInTheDocument()
      expect(tracesParams()).toEqual(READS)
      expect(linkLength()).toBe(7 * DAY)
    })
  })

  it('a list that failed: from the selection’s own start, until Try again reads it', async () => {
    let down = true
    serveDrill(api, { [from]: { requests: () => (down ? refused(404, 'Not found') : ok(listPage({ link: { from: '2026-11-12T14:31:00Z' } }))) } })
    const user = userEvent.setup()
    open({ from, to })
    await within(await findRegion('The errors')).findByRole('button', { name: 'Try again' })
    expect(tracesParams()).toEqual(UNCUT)
    down = false
    await user.click(within(region('The errors')).getByRole('button', { name: 'Try again' }))
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(tracesParams()).toEqual({ ...UNCUT, from: '2026-11-12T14:31:00Z' })
  })

  it('none before the figures, as for the list’s own section: they say whether there’s anything to open, and which requests the SLO counts', async () => {
    const figures = held()
    serveDrill(api, { [from]: { breakdown: figures.answer(() => ok(breakdown())), requests: () => new Promise(() => {}) } })
    open({ from, to })
    await findRegion('The errors')
    expect(traces()).toBeNull()
    figures.release()
    await waitFor(() => expect(cells()[0]).toBe('Errors · 402 · of 1,812 requests'))
    expect(tracesParams()).toEqual(UNCUT)
  })

  it('none on an old bucket the chart drew with errors whose traces expired, before its figures are in as after: it never shows only to go', async () => {
    const old = at(3, 12)
    const series = chartSeries({
      from: iso(at(13, 0) - 30 * DAY),
      step_seconds: 21_600,
      resolution_seconds: 3600,
      buckets: [{ start: iso(old), total: 41_880, errors: 1146, bad: 1146, sli: 0.97264, burn_rate: 5.4728, p99_ms: 900 }],
    })
    const expired = heldTraces({ cut_by: 'kept', expired: true })
    const figures = held()
    serveDrill(api, {
      [old]: {
        breakdown: figures.answer(() =>
          ok(breakdown({ from: iso(old), to: iso(old + 6 * HOUR), figures: { total: 41_880, errors: 1146, bad: 1146, sli: 0.97264, burn_rate: 5.4728, p99_ms: 900 }, traces: expired })),
        ),
        requests: () => new Promise(() => {}),
      },
    })
    open({ series, from: old, to: old + 6 * HOUR })
    await findRegion('The errors')
    expect(traces()).toBeNull()
    figures.release()
    await screen.findByText("Traces are kept for 7 days, so these errors can't be listed. The counts above still hold.")
    expect(traces()).toBeNull()
  })

  it('none on a bucket the chart drew with nothing bad, before its figures are in as after', async () => {
    const quiet = at(12, 10)
    const figures = held()
    serveDrill(api, {
      [quiet]: {
        breakdown: figures.answer(() => ok(breakdown({ from: iso(quiet), to: iso(quiet + Q), figures: { total: 1790, errors: 0, bad: 0, sli: 1, burn_rate: 0, p99_ms: 250 } }))),
      },
    })
    open({ from: quiet, to: quiet + Q })
    expect(traces()).toBeNull()
    figures.release()
    expect(await screen.findByText('No errors in this bucket.')).toBeInTheDocument()
    expect(traces()).toBeNull()
  })
})

describe('the list’s length', () => {
  const from = at(12, 14, 30)

  it('K: Show 20 more reads a longer list, up to 100, moving focus to the first row it added', async () => {
    serveDrill(api, {
      [from]: {
        requests: req => ok(requestPage({ spans: newestErrors(at(12, 14, 45), Number(req.query.get('limit'))) }), { has_more: true }),
      },
    })
    const user = userEvent.setup()
    open({ from, to: from + Q })
    const list = await findRegion('The errors')
    await within(list).findByText('Showing 20 of 402 · newest first · each opens its trace')
    await user.click(within(list).getByRole('button', { name: 'Show 20 more' }))
    await within(list).findByText('Showing 40 of 402 · newest first · each opens its trace')
    await waitFor(() => expect(requestLinks('The errors')[20]).toHaveFocus())
    for (const shown of [60, 80, 100]) {
      await user.click(within(list).getByRole('button', { name: 'Show 20 more' }))
      await within(list).findByText(`Showing ${shown} of 402 · newest first · each opens its trace`)
    }
    expect(within(list).queryByRole('button', { name: 'Show 20 more' })).not.toBeInTheDocument()
    expect(within(list).getByText('The list stops at 100. Zoom the page to this bucket for shorter ones.')).toBeInTheDocument()
    expect(api.callsTo('GET /api/slos/:id/bad-requests').map(c => c.query.get('limit'))).toEqual(['20', '40', '60', '80', '100'])
  })

  describe('a reader who moves on while the longer list loads', () => {
    const end = at(12, 14, 45)
    /** The list open on 20 of 402, its longer one answered when the test says, with Show 20 more pressed. */
    async function pressed(longer: () => ReturnType<typeof requestPage>, hasMore = true) {
      let release = () => {}
      const gate = new Promise<void>(resolve => (release = resolve))
      serveDrill(api, {
        [from]: {
          requests: async req => {
            if (req.query.get('limit') === '20') return ok(requestPage({ spans: newestErrors(end, 20) }), { has_more: true })
            await gate
            return ok(longer(), { has_more: hasMore })
          },
        },
      })
      const user = userEvent.setup()
      const view = open({ from, to: from + Q })
      const list = await findRegion('The errors')
      await within(list).findByText('Showing 20 of 402 · newest first · each opens its trace')
      const more = within(list).getByRole('button', { name: 'Show 20 more' })
      await user.click(more)
      await waitFor(() => expect(more).toHaveAttribute('aria-disabled', 'true'))
      const focus = vi.spyOn(HTMLElement.prototype, 'focus')
      const arrive = async (rows: number) => {
        await act(async () => release())
        await within(list).findByText(`Showing ${rows} of 402 · newest first · each opens its trace`)
        await act(async () => {})
      }
      return { user, list, more, focus, arrive, ...view }
    }
    const forty = () => requestPage({ spans: newestErrors(end, 40) })
    afterEach(() => vi.restoreAllMocks())

    it('nothing done meanwhile: focus goes to the first row added, scrolled to as ever', async () => {
      const { focus, arrive } = await pressed(forty)
      await arrive(40)
      expect(requestLinks('The errors')[20]).toHaveFocus()
      expect(focus.mock.calls).toEqual([[]])
    })

    it('Tab: focus stays where it went, and nothing scrolls', async () => {
      const { user, more, focus, arrive } = await pressed(forty)
      await user.tab({ shift: true })
      const went = document.activeElement
      expect(went).not.toBe(more)
      focus.mockClear()
      await arrive(40)
      expect(went).toHaveFocus()
      expect(focus).not.toHaveBeenCalled()
    })

    it.each([
      ['the wheel', (el: HTMLElement) => fireEvent.wheel(el)],
      ['a pointer pressed', (el: HTMLElement) => fireEvent.pointerDown(el)],
      ['a touch', (el: HTMLElement) => fireEvent.touchStart(el)],
      ['a second press on the button', (el: HTMLElement) => fireEvent.keyDown(el, { key: 'Enter' })],
    ])('%s: focus stays on the button, and nothing scrolls', async (_, input) => {
      const { more, focus, arrive } = await pressed(forty)
      input(more)
      await arrive(40)
      expect(more).toHaveFocus()
      expect(focus).not.toHaveBeenCalled()
    })

    it.each([
      ['a held key’s repeats', { key: 'Enter', repeat: true }],
      ['Escape', { key: 'Escape' }],
    ])('%s isn’t moving on', async (_, key) => {
      const { arrive } = await pressed(forty)
      fireEvent.keyDown(document.body, key)
      await arrive(40)
      expect(requestLinks('The errors')[20]).toHaveFocus()
    })

    it('the button gone with focus on it: the first row added takes focus, and nothing scrolls', async () => {
      const { focus, arrive } = await pressed(() => requestPage({ spans: newestErrors(end, 31) }), false)
      fireEvent.wheel(document.body)
      await arrive(31)
      expect(screen.queryByRole('button', { name: 'Show 20 more' })).not.toBeInTheDocument()
      expect(requestLinks('The errors')[20]).toHaveFocus()
      expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
    })

    it('the button gone with focus elsewhere: focus stays there', async () => {
      const { user, focus, arrive } = await pressed(() => requestPage({ spans: newestErrors(end, 31) }), false)
      await user.tab({ shift: true })
      const went = document.activeElement
      focus.mockClear()
      await arrive(31)
      expect(went).toHaveFocus()
      expect(focus).not.toHaveBeenCalled()
    })

    it('focus moved elsewhere with no input the page hears of, as a screen reader can: it stays there', async () => {
      const { focus, arrive } = await pressed(forty)
      const close = screen.getByRole('button', { name: 'Close' })
      act(() => close.focus())
      focus.mockClear()
      await arrive(40)
      expect(close).toHaveFocus()
      expect(focus).not.toHaveBeenCalled()
    })

    it.each([
      ['focus on the button: the section’s heading takes it, as the rows and the button go', false],
      ['focus elsewhere: it stays there', true],
    ])('the longer list failing, %s', async (_, away) => {
      let release = () => {}
      const gate = new Promise<void>(resolve => (release = resolve))
      serveDrill(api, {
        [from]: {
          requests: async req => {
            if (req.query.get('limit') === '20') return ok(requestPage({ spans: newestErrors(end, 20) }), { has_more: true })
            await gate
            return refused(400, 'Bad range')
          },
        },
      })
      const user = userEvent.setup()
      open({ from, to: from + Q })
      const list = await findRegion('The errors')
      const more = await within(list).findByRole('button', { name: 'Show 20 more' })
      const close = screen.getByRole('button', { name: 'Close' })
      await user.click(more)
      await waitFor(() => expect(more).toHaveAttribute('aria-disabled', 'true'))
      if (away) act(() => close.focus())
      await act(async () => release())
      expect(await within(list).findByRole('button', { name: 'Try again' })).toBeInTheDocument()
      expect(more).not.toBeInTheDocument()
      expect(away ? close : within(list).getByRole('heading', { level: 3 })).toHaveFocus()
    })

    it('requests that came meanwhile, at the top: focus goes to the row after the one that was last', async () => {
      const { arrive } = await pressed(() => requestPage({ spans: [...newestErrors(end + 7000, 2), ...newestErrors(end, 38)] }))
      const last = requestLinks('The errors')[19]
      await arrive(40)
      expect(requestLinks('The errors')[21]).toBe(last)
      expect(requestLinks('The errors')[22]).toHaveFocus()
    })

    it('the row that was last gone from the list: focus goes by its place', async () => {
      const { arrive } = await pressed(() => requestPage({ spans: newestErrors(end, 40).filter((_, i) => i !== 19) }))
      await arrive(39)
      expect(requestLinks('The errors')[20]).toHaveFocus()
    })

    it('another bucket opened meanwhile: its list takes no focus, and input is no longer listened for', async () => {
      const remove = vi.spyOn(document, 'removeEventListener')
      const { move, focus, list } = await pressed(forty)
      remove.mockClear()
      move({ from: from - Q, to: from })
      expect(remove.mock.calls.map(([type]) => type)).toEqual(expect.arrayContaining(['pointerdown', 'wheel', 'touchstart', 'keydown']))
      await within(list).findByText(/^Showing 20 of/)
      await act(async () => {})
      expect(focus).not.toHaveBeenCalled()
    })
  })

  it('has no Show 20 more when the list has all there is', async () => {
    serveDrill(api, { [from]: { requests: requestPage({ spans: newestErrors(at(12, 14, 45), 12) }), hasMore: false } })
    open({ from, to: from + Q })
    await screen.findByText('Showing 12 of 402 · newest first · each opens its trace')
    expect(screen.queryByRole('button', { name: 'Show 20 more' })).not.toBeInTheDocument()
    expect(screen.queryByText(/The list stops at/)).not.toBeInTheDocument()
  })
})

describe('agents and changes, at their edges', () => {
  it('L: an alert raised before the bucket and still in its window comes first, with a line', async () => {
    const from = at(12, 15)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
        alerts: [auditRow('alert-1438', at(12, 14, 38)), auditRow('alert-older', at(12, 9), { input_data: { slo_id: paymentsSlo.id, alert_window: { long_window_hours: 1 } } })],
        activity: [
          auditRow('freeze', at(12, 15, 21), {
            agent_id: 'error-budget-agent',
            action_type: 'deployment_freeze',
            actor_label: 'Error Budget agent',
            action_label: 'Recorded a freeze',
            description: 'checkout is frozen while its budget recovers',
            input_data: { service: 'checkout' },
          }),
        ],
      },
    })
    open({ from, to: from + Q })
    await screen.findByText(/Recorded a freeze/)
    expect(timedRows('What the agents did')).toEqual([
      "14:38 | SLO agent · Raised a burn-rate alert: POST /payments availability is burning at 25.1× over the last hour, with 88.4% of its budget left. Severity: page.Raised before this bucket. It isn't raised again within 1\u00a0h.",
      '15:21 | Error Budget agent · Recorded a freeze: checkout is frozen while its budget recovers',
    ])
  })

  // A person's freeze or lift row reads its label alone, whether or not
  // it names an SLO, by hand or through the chat's tools, unless the person gave a reason: then their words follow the
  // label, as a correction's reason does. Their words are read from the row's input, never from its description: the
  // note by hand (api/error_budget.py), or the reason given to the chat's tool, which the tool keeps there as their note
  // too (error_budget/tools.py, persons_note). The tool's own reason, standing in where they gave none, isn't kept as
  // theirs. A description by hand ("Manual freeze: checkout by admin") only says the service and the person again. A row
  // that isn't a person's keeps its words, its input's note or not
  it('a person’s freeze and lift, by hand or through the chat’s tools, read their label alone, or with the reason they gave after it; a row that isn’t a person’s keeps its words', async () => {
    const from = at(12, 15)
    const byHand = { agent_id: 'error-budget-agent', actor_kind: 'person', actor: 'admin', actor_label: 'admin' }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
        activity: [
          // A freeze by hand (api/error_budget.py, manual_freeze), with a note: it names no SLO
          auditRow('hand-freeze', at(12, 15, 1), {
            ...byHand,
            action_type: 'enforce_deployment_freeze',
            action_label: 'Recorded a freeze',
            description: 'Manual freeze: checkout by admin',
            input_data: { note: 'holding deploys for the release' },
          }),
          // One from before the tool raised the name, with no note, naming an SLO all the same
          auditRow('hand-freeze-old', at(12, 15, 2), {
            ...byHand,
            action_type: 'enforce_deploy_freeze',
            action_label: 'Recorded a freeze',
            description: 'Manual freeze: checkout by admin',
            input_data: { note: null, slo_id: paymentsSlo.id },
          }),
          // Its lift by hand with a note, naming none; then one with a note naming the SLO its freeze named; then one
          // with a note of spaces, and one with an empty note, naming it too
          auditRow('hand-unfreeze', at(12, 15, 3), {
            ...byHand,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by admin',
            input_data: { note: 'release is out' },
          }),
          auditRow('hand-unfreeze-named', at(12, 15, 4), {
            ...byHand,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by admin',
            input_data: { note: ' the canary is clean ', slo_id: paymentsSlo.id },
          }),
          auditRow('hand-unfreeze-spaces', at(12, 15, 5), {
            ...byHand,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by admin',
            input_data: { note: '   ', slo_id: paymentsSlo.id },
          }),
          auditRow('hand-unfreeze-empty', at(12, 15, 6), {
            ...byHand,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by admin',
            input_data: { note: '', slo_id: paymentsSlo.id },
          }),
          // A freeze a person asked for through the chat's tool with a reason, run at once under a policy that lets it
          // (platform/actions.py): the person's own row, their reason in the tool's words and on its input as their note
          auditRow('tool-freeze', at(12, 15, 7), {
            ...byHand,
            action_type: 'enforce_deployment_freeze',
            action_label: 'Recorded a freeze',
            description: 'Enforce deploy freeze on checkout: holding for the release',
            input_data: { service: 'checkout', reason: 'holding for the release', requested_by: 'admin', note: 'holding for the release', slo_id: paymentsSlo.id },
            output_data: { success: true, message: 'Deploy freeze enforced on checkout' },
          }),
          // One with no reason given: the tool's own stands in, in its words and its input, not as the person's note
          auditRow('tool-freeze-none', at(12, 15, 8), {
            ...byHand,
            action_type: 'enforce_deployment_freeze',
            action_label: 'Recorded a freeze',
            description: 'Enforce deploy freeze on checkout: Budget critical',
            input_data: { service: 'checkout', reason: 'Budget critical', requested_by: 'admin', slo_id: paymentsSlo.id },
            output_data: { success: true, message: 'Deploy freeze enforced on checkout' },
          }),
          // A lift through the tool, done as the person's row, with a reason and with none
          auditRow('tool-unfreeze', at(12, 15, 9), {
            ...byHand,
            action_type: 'lift_deploy_freeze',
            action_label: 'Lifted a freeze',
            description: 'Lift deploy freeze on checkout: release is out',
            input_data: { service: 'checkout', reason: 'release is out', note: 'release is out', slo_id: paymentsSlo.id },
            output_data: { success: true, message: 'Deploy freeze lifted on checkout' },
          }),
          auditRow('tool-unfreeze-none', at(12, 15, 10), {
            ...byHand,
            action_type: 'lift_deploy_freeze',
            action_label: 'Lifted a freeze',
            description: 'Lift deploy freeze on checkout: Budget recovered',
            input_data: { service: 'checkout', reason: 'Budget recovered', slo_id: paymentsSlo.id },
            output_data: { success: true, message: 'Deploy freeze lifted on checkout' },
          }),
          // Not a person's: the agent's own freeze, and a freeze a person asked for through the tool and another
          // approved, run as the agent's row with the asker's note on its input: each keeps its words
          auditRow('agent-freeze', at(12, 15, 11), {
            agent_id: 'error-budget-agent',
            action_type: 'enforce_deployment_freeze',
            actor_label: 'Error Budget agent',
            action_label: 'Recorded a freeze',
            description: 'checkout is frozen while its budget recovers',
            input_data: { service: 'checkout', slo_id: paymentsSlo.id },
          }),
          auditRow('approved-freeze', at(12, 15, 12), {
            agent_id: 'error-budget-agent',
            action_type: 'enforce_deployment_freeze',
            actor_label: 'Error Budget agent',
            action_label: 'Recorded a freeze',
            description: 'Enforce deploy freeze on checkout: pausing for the audit',
            input_data: { service: 'checkout', reason: 'pausing for the audit', requested_by: 'sam', note: 'pausing for the audit', slo_id: paymentsSlo.id },
          }),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/frozen while its budget recovers/)
    expect(timedRows('What the agents did')).toEqual([
      '15:01 | admin · Recorded a freeze: holding deploys for the release',
      '15:02 | admin · Recorded a freeze',
      '15:03 | admin · Lifted a freeze: release is out',
      '15:04 | admin · Lifted a freeze: the canary is clean',
      '15:05 | admin · Lifted a freeze',
      '15:06 | admin · Lifted a freeze',
      '15:07 | admin · Recorded a freeze: holding for the release',
      '15:08 | admin · Recorded a freeze',
      '15:09 | admin · Lifted a freeze: release is out',
      '15:10 | admin · Lifted a freeze',
      '15:11 | Error Budget agent · Recorded a freeze: checkout is frozen while its budget recovers',
      '15:12 | Error Budget agent · Recorded a freeze: Enforce deploy freeze on checkout: pausing for the audit',
    ])
    // Never the description by hand, nor the tool's own reason where none was given
    expect(screen.queryByText(/Manual|Budget critical|Budget recovered/)).not.toBeInTheDocument()
  })

  // A person's freeze or lift through the chat's tool written before the tool kept their note has
  // their reason only in the tool's own words (input_data.reason, and the description). It reads its label alone: the
  // reason is never read from there, nor parsed from the description, since the tool's own stands in there too
  it('a person’s freeze or lift through the chat’s tool from before their note was kept reads its label alone, never its input’s reason or its description', async () => {
    const from = at(12, 15)
    const byHand = { agent_id: 'error-budget-agent', actor_kind: 'person', actor: 'admin', actor_label: 'admin' }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
        activity: [
          auditRow('old-tool-freeze', at(12, 15, 1), {
            ...byHand,
            action_type: 'enforce_deployment_freeze',
            action_label: 'Recorded a freeze',
            description: 'Enforce deploy freeze on checkout: holding for the release',
            input_data: { service: 'checkout', reason: 'holding for the release', requested_by: 'admin', slo_id: paymentsSlo.id },
            output_data: { success: true, message: 'Deploy freeze enforced on checkout' },
          }),
          auditRow('old-tool-unfreeze', at(12, 15, 2), {
            ...byHand,
            action_type: 'lift_deploy_freeze',
            action_label: 'Lifted a freeze',
            description: 'Lift deploy freeze on checkout: release is out',
            input_data: { service: 'checkout', reason: 'release is out', slo_id: paymentsSlo.id },
            output_data: { success: true, message: 'Deploy freeze lifted on checkout' },
          }),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Lifted a freeze/)
    expect(timedRows('What the agents did')).toEqual(['15:01 | admin · Recorded a freeze', '15:02 | admin · Lifted a freeze'])
    expect(screen.queryByText(/holding for the release|release is out|Enforce deploy freeze|Lift deploy freeze/)).not.toBeInTheDocument()
  })

  it('What changed with a correction and no deploys says so above the correction', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, { [from]: { breakdown: breakdown(), corrections: [OUTAGE_CORRECTION] } })
    open({ from, to: from + Q })
    const changes = await findRegion('What changed')
    const line = await within(changes).findByText('No deploys from 13:30 to 14:45.')
    const list = within(changes).getByRole('list')
    expect(line.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(timedRows('What changed')).toEqual([
      '14:15 | Correction until 15:00: payment-gateway outage. Left out of the budget and burn\u2011rate alerts.',
    ])
  })

  it('a correction’s rows read its reason after the label; another SLO’s correction is left out', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        activity: [
          auditRow('added', at(12, 14, 52), correctionRow('payment-gateway outage')),
          auditRow(
            'cart',
            at(12, 14, 55),
            correctionRow('cart cache warm-up', {
              description: 'Correction window for SLO cart-availability: cart cache warm-up',
              input_data: { slo_id: 'slo-cart', reason: 'cart cache warm-up' },
            }),
          ),
          auditRow(
            'removed',
            at(12, 15, 10),
            correctionRow('payment-gateway outage', {
              action_type: 'correction_window_removed',
              action_label: 'Removed a correction',
              description: `Removed the correction window for SLO ${paymentsSlo.name}: payment-gateway outage`,
              input_data: { slo_id: paymentsSlo.id, window_id: 'cw-1', reason: 'payment-gateway outage', created_by: 'sam' },
            }),
          ),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Removed a correction/)
    expect(timedRows('What the agents did')).toEqual([
      '14:52 | sam · Added a correction window: payment-gateway outage',
      '15:10 | sam · Removed a correction: payment-gateway outage',
    ])
  })

  // A reason or a note that's empty after trimming reads the label alone, wherever "{label}: {reason}"
  // is used, a correction's rows as a person's freeze or lift: never "{label}:" with nothing after it, nor the
  // description, which names the SLO again (the API asks for three characters or more, spaces included). One helper reads
  // both (inputWords). Words with something in them read with their ends trimmed, a correction's reason as a person's
  // note, the API keeping what it stored
  it('a correction’s reason of only spaces, or none, reads the label alone, not “Added a correction window:” nor its description', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        activity: [
          auditRow('blank', at(12, 14, 52), correctionRow('   ')),
          auditRow('empty', at(12, 14, 53), correctionRow('')),
          auditRow(
            'removed-blank',
            at(12, 15, 10),
            correctionRow('   ', {
              action_type: 'correction_window_removed',
              action_label: 'Removed a correction',
              description: `Removed the correction window for SLO ${paymentsSlo.name}:    `,
              input_data: { slo_id: paymentsSlo.id, window_id: 'cw-1', reason: '   ', created_by: 'sam' },
            }),
          ),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Removed a correction/)
    expect(timedRows('What the agents did')).toEqual([
      '14:52 | sam · Added a correction window',
      '14:53 | sam · Added a correction window',
      '15:10 | sam · Removed a correction',
    ])
    expect(screen.queryByText(/Correction window for SLO|Removed the correction window/)).not.toBeInTheDocument()
  })

  it('a correction’s padded reason reads trimmed after the label, a removed one’s too, as a person’s padded note does; one of only spaces the label alone', async () => {
    const from = at(12, 14, 30)
    const byHand = { agent_id: 'error-budget-agent', actor_kind: 'person', actor: 'admin', actor_label: 'admin' }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        activity: [
          auditRow('padded', at(12, 14, 52), correctionRow('  payment-gateway outage  ')),
          auditRow(
            'removed-padded',
            at(12, 14, 53),
            correctionRow(' \t payment-gateway outage \n', {
              action_type: 'correction_window_removed',
              action_label: 'Removed a correction',
              description: `Removed the correction window for SLO ${paymentsSlo.name}:  payment-gateway outage `,
              input_data: { slo_id: paymentsSlo.id, window_id: 'cw-1', reason: ' \t payment-gateway outage \n', created_by: 'sam' },
            }),
          ),
          auditRow('note-padded', at(12, 14, 54), {
            ...byHand,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by admin',
            input_data: { note: '  release is out  ' },
          }),
          auditRow('note-spaces', at(12, 14, 55), {
            ...byHand,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by admin',
            input_data: { note: ' \t ' },
          }),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Added a correction window/)
    expect(timedRows('What the agents did')).toEqual([
      '14:52 | sam · Added a correction window: payment-gateway outage',
      '14:53 | sam · Removed a correction: payment-gateway outage',
      '14:54 | admin · Lifted a freeze: release is out',
      '14:55 | admin · Lifted a freeze',
    ])
  })

  // The same rule in What changed, through the same helper (wordsAfterLabel): a correction there reads "Correction until
  // {to}: {reason}. Left out of the budget and burn-rate alerts." (its "burn-rate" with U+2011, the non-breaking hyphen).
  // With a reason empty after trimming, its label alone,
  // "Correction until 15:00.", then the rest, never "until 15:00:   ."; a padded reason with its ends trimmed, as the
  // agents line reads it, never "until 15:00:   payment-gateway outage  ."
  it('What changed: a correction’s reason of only spaces reads its label alone, then the rest; a padded one trimmed', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        corrections: [
          { ...OUTAGE_CORRECTION, id: 'cw-spaces', reason: '   ' },
          { ...OUTAGE_CORRECTION, id: 'cw-blank', start: iso(at(12, 14, 20)), reason: ' \t\n\u00a0' },
          { ...OUTAGE_CORRECTION, id: 'cw-padded', start: iso(at(12, 14, 25)), reason: '  payment-gateway outage  ' },
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What changed')).findByRole('list')
    expect(timedRows('What changed')).toEqual([
      '14:15 | Correction until 15:00. Left out of the budget and burn\u2011rate alerts.',
      '14:20 | Correction until 15:00. Left out of the budget and burn\u2011rate alerts.',
      '14:25 | Correction until 15:00: payment-gateway outage. Left out of the budget and burn\u2011rate alerts.',
    ])
  })

  // The correction row keeps "burn-rate" whole with U+2011, as the panel keeps "so far" with
  // U+00A0, so it never breaks as "burn-" and "rate". A plain hyphen there fails this
  it('What changed: a correction keeps “burn‑rate” whole with a non-breaking hyphen, never a plain one', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, { [from]: { breakdown: breakdown(), corrections: [OUTAGE_CORRECTION] } })
    open({ from, to: from + Q })
    const changes = await findRegion('What changed')
    const row = await within(changes).findByText(/Left out of the budget/)
    const text = row.closest('li')?.textContent ?? ''
    expect(text).toContain('burn\u2011rate alerts.')
    expect(text).not.toContain('burn-rate')
    expect(text.match(/burn.rate/g)).toEqual(['burn\u2011rate'])
  })

  it('a request closed, or a lift a person approved, reads as the agent page’s row does, not its label and then the same again', async () => {
    const from = at(12, 14, 30)
    const budgetAgent = { agent_id: 'error-budget-agent', actor: 'error-budget-agent', actor_label: 'Error Budget agent' }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        activity: [
          // As the approval workflow records a close (platform/approval.py), naming its request's SLO
          auditRow('freeze-closed', at(12, 14, 50), {
            ...budgetAgent,
            action_type: 'close_freeze_request',
            action_label: 'Closed a freeze request',
            description: 'Closed the freeze request on checkout: budget recovered',
            input_data: { service: 'checkout', approval_id: 'ap-1', slo_id: paymentsSlo.id },
            output_data: { approval_id: 'ap-1', closed_reason: 'budget recovered' },
          }),
          auditRow('lift-closed', at(12, 15, 5), {
            ...budgetAgent,
            action_type: 'close_lift_request',
            action_label: 'Closed a request to lift a freeze',
            description: 'Closed the request to lift the freeze on checkout: freeze already ended',
            input_data: { service: 'checkout', approval_id: 'ap-2' },
            output_data: { approval_id: 'ap-2', closed_reason: 'freeze already ended' },
          }),
          // The run of a lift the agent asked about, once a person approved it
          auditRow('lifted', at(12, 15, 20), {
            ...budgetAgent,
            action_type: 'lift_deploy_freeze',
            action_label: 'Lifted a freeze',
            approved_by: 'priya',
            description: 'Lifted the deployment freeze on checkout: approved by priya.',
            input_data: { service: 'checkout', freeze_id: 'f1' },
            output_data: { service: 'checkout', freeze_active: false },
          }),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/approved by priya/)
    expect(timedRows('What the agents did')).toEqual([
      '14:50 | Error Budget agent · Closed the freeze request: budget recovered',
      '15:05 | Error Budget agent · Closed the request to lift the freeze on checkout: freeze already ended',
      '15:20 | Error Budget agent · Lifted the deployment freeze on checkout: approved by priya.',
    ])
  })

  it('the agent’s own lift, done, recorded, refused or lifting nothing, and a person’s lift by hand, naming its freeze’s SLO or none, read their label alone; other lifts keep their words', async () => {
    const from = at(12, 14, 30)
    const budgetAgent = { agent_id: 'error-budget-agent', actor: 'error-budget-agent', actor_label: 'Error Budget agent' }
    // The budget the agent's own lift was decided on, naming the SLO its freeze named (error_budget/agent.py, _lift)
    const decided = { service: 'checkout', zone: 'orange', budget_remaining: 0.184, burn_rate: 0.6, slo_id: paymentsSlo.id }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        activity: [
          // Only recorded, under record-only (BaseAgent.record_only): its notice's first sentence
          auditRow('recorded-lift', at(12, 14, 35), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Would have lifted a freeze',
            status: 'skipped',
            outcome: 'skipped',
            description: 'Its budget is back to 18.4% left.',
            input_data: decided,
            output_data: { action_id: 'act-1', result: "Recorded only: the agent's policy is record-only, so nothing was done" },
          }),
          // Refused by its policy (ErrorBudgetAgent.act, DENY): the notice's first sentence, as only recorded
          auditRow('refused-lift', at(12, 14, 40), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Tried to lift a freeze',
            status: 'denied',
            outcome: 'denied',
            outcome_detail: 'Denied by policy',
            description: 'Its budget is back to 18.4% left.',
            input_data: decided,
            output_data: {},
          }),
          // Its run raised before it lifted (ErrorBudgetAgent.execute): the question it's decided with, and nothing
          // in its output says the freeze isn't on
          auditRow('raised-lift', at(12, 14, 45), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Tried to lift a freeze',
            status: 'failed',
            outcome: 'failed',
            outcome_detail: 'The action failed',
            description: 'Lift the deployment freeze on checkout?',
            input_data: decided,
            output_data: { result: 'The action failed' },
          }),
          // A person's lift by hand (api/error_budget.py, manual_unfreeze), naming no SLO: from before lifts by hand named
          // their freeze's, or of a freeze that named none, it's on each SLO's panel of the service, and reads its label
          // alone all the same: its description only says the service and the person again
          auditRow('hand-lift', at(12, 14, 50), {
            agent_id: 'error-budget-agent',
            actor_kind: 'person',
            actor: 'sam',
            actor_label: 'sam',
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by sam',
            input_data: { note: null },
          }),
          // A person's lift by hand naming the SLO its freeze named, which is this one: on this SLO's panel alone
          auditRow('hand-lift-named', at(12, 14, 52), {
            agent_id: 'error-budget-agent',
            actor_kind: 'person',
            actor: 'sam',
            actor_label: 'sam',
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Manual unfreeze: checkout by sam',
            input_data: { note: null, slo_id: paymentsSlo.id },
          }),
          // Its ask, under a policy that asks (ErrorBudgetAgent.act, REQUIRE_APPROVAL): the question
          auditRow('asked-lift', at(12, 14, 55), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Asked to lift a freeze',
            status: 'pending_approval',
            outcome: 'pending',
            outcome_detail: 'Waiting for approval',
            description: 'Lift the deployment freeze on checkout?',
            input_data: decided,
            output_data: {},
          }),
          // An override's run, once a person approved it: the agent lifts the freeze, recorded as a lift with the
          // override's words (error_budget/agent.py, _execute_override_freeze)
          auditRow('override-lift', at(12, 15, 5), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            approved_by: 'priya',
            description: 'Override freeze for checkout',
            input_data: { service: 'checkout' },
            output_data: { service: 'checkout', freeze_active: false, freeze_duration_started: iso(at(12, 13)) },
          }),
          // Its own lift run once a person approved it, under a policy that asks (platform/approval.py, _run): the
          // same row as done by itself, with who approved it
          auditRow('approved-own-lift', at(12, 15, 10), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            approved_by: 'priya',
            description: 'Its budget is back to 18.4% left: deploy fixes only.',
            input_data: decided,
            output_data: { service: 'checkout', freeze_active: false, freeze_duration_started: iso(at(12, 13)) },
          }),
          // Its own lift that lifted nothing, the freeze already gone (handlers.py, execute_lift_freeze): the notice's
          // first sentence, and its output says the freeze isn't on
          auditRow('tried-lift', at(12, 15, 20), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Tried to lift a freeze',
            status: 'failed',
            outcome: 'failed',
            outcome_detail: "checkout wasn't frozen",
            description: 'Its budget is back to 18.4% left.',
            input_data: decided,
            output_data: { service: 'checkout', freeze_active: false, result: "checkout wasn't frozen" },
          }),
          // Done: as the agent records a lift of its own once it lifts (handlers.py, execute_lift_freeze), its
          // notice's body
          auditRow('own-lift', at(12, 15, 25), {
            ...budgetAgent,
            action_type: 'lift_deployment_freeze',
            action_label: 'Lifted a freeze',
            description: 'Its budget is back to 18.4% left: deploy fixes only.',
            input_data: decided,
            output_data: { service: 'checkout', freeze_active: false, freeze_duration_started: iso(at(12, 13)) },
          }),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Override freeze for checkout/)
    // The notice's "Its budget" would read as this SLO's here, where it's the service's least budget left
    expect(timedRows('What the agents did')).toEqual([
      '14:35 | Error Budget agent · Would have lifted a freeze',
      '14:40 | Error Budget agent · Tried to lift a freeze',
      '14:45 | Error Budget agent · Tried to lift a freeze: Lift the deployment freeze on checkout?',
      '14:50 | sam · Lifted a freeze',
      '14:52 | sam · Lifted a freeze',
      '14:55 | Error Budget agent · Asked to lift a freeze: Lift the deployment freeze on checkout?',
      '15:05 | Error Budget agent · Lifted a freeze: Override freeze for checkout',
      '15:10 | Error Budget agent · Lifted a freeze',
      '15:20 | Error Budget agent · Tried to lift a freeze',
      '15:25 | Error Budget agent · Lifted a freeze',
    ])
  })

  it('a lift that names its freeze’s SLO, an override’s run, one asked for through a tool or the run of the agent’s ask, is on that SLO’s panel alone, in its own words, a person’s own by its label alone', async () => {
    const from = at(12, 14, 30)
    const budgetAgent = { agent_id: 'error-budget-agent', actor: 'error-budget-agent', actor_label: 'Error Budget agent' }
    const lifted = { service: 'checkout', freeze_active: false, freeze_duration_started: iso(at(12, 13)) }
    // Each lift as its row is written once it lifts, naming the SLO its freeze named: this one, or another of checkout's
    const lifts = (slo: string, minute: number) => [
      // An override's run, once a person approved it (error_budget/agent.py, _execute_override_freeze)
      auditRow(`override-${slo}`, at(12, 15, minute), {
        ...budgetAgent,
        action_type: 'lift_deployment_freeze',
        action_label: 'Lifted a freeze',
        approved_by: 'priya',
        description: 'Override freeze for checkout',
        input_data: { service: 'checkout', slo_id: slo },
        output_data: lifted,
      }),
      // A lift asked for through a tool, run once a person approved it (platform/actions.py, _execute_action)
      auditRow(`tool-${slo}`, at(12, 15, minute + 1), {
        ...budgetAgent,
        action_type: 'lift_deploy_freeze',
        action_label: 'Lifted a freeze',
        description: 'Lift deploy freeze on checkout: Release train',
        input_data: { service: 'checkout', reason: 'Release train', slo_id: slo },
        output_data: { success: true, message: 'Deploy freeze lifted on checkout' },
      }),
      // The same, run at once under a policy that lets it: the person's own row, which reads its label alone, as every
      // freeze row of a person's does
      auditRow(`tool-by-${slo}`, at(12, 15, minute + 2), {
        agent_id: 'error-budget-agent',
        actor_kind: 'person',
        actor: 'sam',
        actor_label: 'sam',
        action_type: 'lift_deploy_freeze',
        action_label: 'Lifted a freeze',
        description: 'Lift deploy freeze on checkout: Release train',
        input_data: { service: 'checkout', reason: 'Release train', slo_id: slo },
        output_data: { success: true, message: 'Deploy freeze lifted on checkout' },
      }),
      // The run of a lift the agent asked a person about, once they approved it (error_budget/agent.py, _execute_asked_lift)
      auditRow(`asked-${slo}`, at(12, 15, minute + 3), {
        ...budgetAgent,
        action_type: 'lift_deploy_freeze',
        action_label: 'Lifted a freeze',
        approved_by: 'priya',
        description: 'Lifted the deployment freeze on checkout: approved by priya.',
        input_data: { service: 'checkout', budget_remaining: 0.9, freeze_id: 'f1', slo_id: slo },
        output_data: lifted,
      }),
    ]
    serveDrill(api, { [from]: { breakdown: breakdown(), activity: [...lifts(paymentsSlo.id, 5), ...lifts('slo-cart', 10)] } })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/approved by priya/)
    // The read keeps the rows that name this SLO or none (GET /api/audit slo=), so another SLO's lifts are left out;
    // each keeps its words, as before it named an SLO
    const asked = api.callsTo('GET /api/audit').filter(c => !c.query.get('action'))
    expect(asked.length).toBeGreaterThan(0)
    expect(new Set(asked.map(c => c.query.get('slo')))).toEqual(new Set([paymentsSlo.id]))
    expect(timedRows('What the agents did')).toEqual([
      '15:05 | Error Budget agent · Lifted a freeze: Override freeze for checkout',
      '15:06 | Error Budget agent · Lifted a freeze: Lift deploy freeze on checkout: Release train',
      '15:07 | sam · Lifted a freeze',
      '15:08 | Error Budget agent · Lifted the deployment freeze on checkout: approved by priya.',
    ])
  })

  it('an override’s ask and its approval, and the approval of a lift asked for through a tool, are on their freeze’s SLO’s panel alone, in their own words; naming none, on every SLO’s', async () => {
    const from = at(12, 14, 30)
    const priya = { agent_id: 'error-budget-agent', actor_kind: 'person', actor: 'priya', actor_label: 'priya', approved_by: 'priya', status: 'approved' } as const
    // Each as its row is written, naming the SLO its ask named, the freeze's (this one, or another of checkout's), or none
    const rows = (slo: string | null, minute: number) => {
      const named = slo ? { slo_id: slo } : {}
      return [
        // A person's ask to override a freeze, naming the SLO its request keeps (error_budget/agent.py, ask_slo)
        auditRow(`ask-${slo}`, at(12, 15, minute), {
          agent_id: 'error-budget-agent',
          actor: 'error-budget-agent',
          actor_label: 'Error Budget agent',
          action_type: 'override_deployment_freeze',
          action_label: 'Asked to override a freeze',
          status: 'pending_approval',
          outcome: 'pending',
          outcome_detail: 'Waiting for approval',
          description: 'Override freeze for checkout',
          input_data: { service: 'checkout', ...named },
          output_data: {},
        }),
        // The person's approval of it, naming what its ask named (platform/approval.py)
        auditRow(`approved-${slo}`, at(12, 15, minute + 1), {
          ...priya,
          action_type: 'override_deployment_freeze',
          action_label: 'Approved a request to override a freeze',
          description: 'Approved by priya: Override freeze for checkout',
          input_data: { service: 'checkout', ...named },
          output_data: { approval_id: `ap-o-${slo}`, comment: '', run_logged: true, execution_status: 'executed', execution_result: 'Deployment freeze overridden for checkout' },
        }),
        // The person's approval of a lift asked for through a tool, the same
        auditRow(`tool-${slo}`, at(12, 15, minute + 2), {
          ...priya,
          action_type: 'lift_deploy_freeze',
          action_label: 'Approved a request to lift a freeze',
          description: 'Approved by priya: Lift deploy freeze on checkout: Release train',
          input_data: { service: 'checkout', reason: 'Release train', ...named },
          output_data: { approval_id: `ap-t-${slo}`, comment: '', run_logged: true, execution_status: 'executed', execution_result: 'Deploy freeze lifted on checkout' },
        }),
      ]
    }
    serveDrill(api, {
      [from]: { breakdown: breakdown(), activity: [...rows(paymentsSlo.id, 5), ...rows('slo-cart', 10), ...rows(null, 15)] },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findAllByText(/Approved a request to lift a freeze/)
    // The read keeps the rows that name this SLO or none (GET /api/audit slo=), so another SLO's are left out
    const asked = api.callsTo('GET /api/audit').filter(c => !c.query.get('action'))
    expect(asked.length).toBeGreaterThan(0)
    expect(new Set(asked.map(c => c.query.get('slo')))).toEqual(new Set([paymentsSlo.id]))
    expect(timedRows('What the agents did')).toEqual([
      '15:05 | Error Budget agent · Asked to override a freeze: Override freeze for checkout',
      '15:06 | priya · Approved a request to override a freeze',
      '15:07 | priya · Approved a request to lift a freeze',
      '15:15 | Error Budget agent · Asked to override a freeze: Override freeze for checkout',
      '15:16 | priya · Approved a request to override a freeze',
      '15:17 | priya · Approved a request to lift a freeze',
    ])
  })

  it('a rejection, a lift approved once its freeze had ended, and the agent’s own ask, the answers to it and its close follow their ask onto its SLO’s panel alone, in their own words; naming none, on every SLO’s', async () => {
    const from = at(12, 14, 30)
    const budgetAgent = { agent_id: 'error-budget-agent', actor: 'error-budget-agent', actor_label: 'Error Budget agent' }
    const priya = { agent_id: 'error-budget-agent', actor_kind: 'person', actor: 'priya', actor_label: 'priya' } as const
    const approved = { ...priya, approved_by: 'priya', status: 'approved' } as const
    const rejected = { ...priya, status: 'rejected', outcome: 'denied', outcome_detail: 'Rejected by priya' } as const
    const notRun = { execution_status: null, execution_result: null }
    // The params of the agent's own ask to lift (error_budget/agent.py, _lift)
    const ask = { service: 'checkout', zone: 'green', budget_remaining: 0.9, freeze_id: 'f1' }
    const ended = 'Nothing lifted: the freeze on checkout had already ended.'
    // Each as its row is written, naming the SLO its ask named, which its request keeps (platform/approval.py): this
    // one, another of checkout's, or none, as for an ask about a freeze made by hand
    const rows = (slo: string | null, minute: number) => {
      const named = slo ? { slo_id: slo } : {}
      return [
        // A person's rejection of an override
        auditRow(`o-rejected-${slo}`, at(12, 15, minute), {
          ...rejected,
          action_type: 'override_deployment_freeze',
          action_label: 'Rejected a request to override a freeze',
          description: 'Rejected by priya: Override freeze for checkout',
          input_data: { service: 'checkout', ...named },
          output_data: { approval_id: `ap-o1-${slo}`, comment: '', ...notRun },
        }),
        // An override saved before requests kept their freeze, approved once its freeze had ended: its run, which
        // lifted nothing (handlers.py, execute_lift_freeze), and the person's approval
        auditRow(`o-tried-${slo}`, at(12, 15, minute + 1), {
          ...budgetAgent,
          action_type: 'lift_deployment_freeze',
          action_label: 'Tried to lift a freeze',
          status: 'failed',
          outcome: 'failed',
          outcome_detail: "checkout wasn't frozen",
          description: 'Override freeze for checkout',
          input_data: { service: 'checkout', ...named },
          output_data: { service: 'checkout', freeze_active: false, result: "checkout wasn't frozen" },
        }),
        auditRow(`o-late-${slo}`, at(12, 15, minute + 2), {
          ...approved,
          action_type: 'override_deployment_freeze',
          action_label: 'Approved a request to override a freeze',
          description: 'Approved by priya: Override freeze for checkout',
          input_data: { service: 'checkout', ...named },
          output_data: { approval_id: `ap-o2-${slo}`, comment: '', run_logged: true, execution_status: 'failed', execution_result: "checkout wasn't frozen" },
        }),
        // A person's rejection of a lift asked for through a tool
        auditRow(`t-rejected-${slo}`, at(12, 15, minute + 3), {
          ...rejected,
          action_type: 'lift_deploy_freeze',
          action_label: 'Rejected a request to lift a freeze',
          description: 'Rejected by priya: Lift deploy freeze on checkout: Release train',
          input_data: { service: 'checkout', reason: 'Release train', ...named },
          output_data: { approval_id: `ap-t-${slo}`, comment: '', ...notRun },
        }),
        // The agent's own ask to lift (error_budget/agent.py, act), a person's approval of it and a rejection of
        // another, and an approved one that lifted nothing, its freeze having ended (lift_found_nothing): it fails with
        // the freeze it asked about not on (freeze_active), and the budget it asked on, but isn't a lift_deployment_freeze
        // row, so it keeps the question it asked (ownLift reads only those)
        auditRow(`a-ask-${slo}`, at(12, 15, minute + 4), {
          ...budgetAgent,
          action_type: 'lift_deploy_freeze',
          action_label: 'Asked to lift a freeze',
          status: 'pending_approval',
          outcome: 'pending',
          outcome_detail: 'Waiting for approval',
          description: 'Lift the deployment freeze on checkout?',
          input_data: { ...ask, ...named },
          output_data: {},
        }),
        auditRow(`a-approved-${slo}`, at(12, 15, minute + 5), {
          ...approved,
          action_type: 'lift_deploy_freeze',
          action_label: 'Approved a request to lift a freeze',
          description: 'Approved by priya: Lift the deployment freeze on checkout?',
          input_data: { ...ask, ...named },
          output_data: { approval_id: `ap-a1-${slo}`, comment: '', run_logged: true, execution_status: 'executed', execution_result: 'Deployment freeze lifted on checkout' },
        }),
        auditRow(`a-rejected-${slo}`, at(12, 15, minute + 6), {
          ...rejected,
          action_type: 'lift_deploy_freeze',
          action_label: 'Rejected a request to lift a freeze',
          description: 'Rejected by priya: Lift the deployment freeze on checkout?',
          input_data: { ...ask, ...named },
          output_data: { approval_id: `ap-a2-${slo}`, comment: '', ...notRun },
        }),
        auditRow(`a-tried-${slo}`, at(12, 15, minute + 7), {
          ...budgetAgent,
          action_type: 'lift_deploy_freeze',
          action_label: 'Tried to lift a freeze',
          status: 'failed',
          outcome: 'failed',
          outcome_detail: ended,
          description: 'Lift the deployment freeze on checkout?',
          input_data: { ...ask, ...named },
          output_data: { service: 'checkout', freeze_active: false, result: ended },
        }),
        // The close of another of the agent's asks, its freeze having ended (platform/approval.py, _record_closed),
        // and, under record-only, the close it would have made (error_budget/agent.py, _lift_requests_to_close)
        auditRow(`a-closed-${slo}`, at(12, 15, minute + 8), {
          ...budgetAgent,
          action_type: 'close_lift_request',
          action_label: 'Closed a request to lift a freeze',
          description: 'Closed the request to lift the freeze on checkout: freeze already ended',
          input_data: { service: 'checkout', approval_id: `ap-a3-${slo}`, ...named },
          output_data: { approval_id: `ap-a3-${slo}`, closed_reason: 'freeze already ended' },
        }),
        auditRow(`a-would-close-${slo}`, at(12, 15, minute + 9), {
          ...budgetAgent,
          action_type: 'close_lift_request',
          action_label: 'Would have closed a request to lift a freeze',
          status: 'skipped',
          outcome: 'skipped',
          description: 'Close the request to lift the freeze on checkout: freeze already ended',
          input_data: { service: 'checkout', approval_id: `ap-a4-${slo}`, closed_reason: 'freeze already ended', budget_remaining: 0.9, ...named },
          output_data: { action_id: `act-${slo}`, result: "Recorded only: the agent's policy is record-only, so nothing was done" },
        }),
      ]
    }
    serveDrill(api, {
      [from]: { breakdown: breakdown(), activity: [...rows(paymentsSlo.id, 0), ...rows('slo-cart', 10), ...rows(null, 20)] },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findAllByText(/Asked to lift a freeze/)
    // The read keeps the rows that name this SLO or none (GET /api/audit slo=), so another SLO's are left out
    const asked = api.callsTo('GET /api/audit').filter(c => !c.query.get('action'))
    expect(asked.length).toBeGreaterThan(0)
    expect(new Set(asked.map(c => c.query.get('slo')))).toEqual(new Set([paymentsSlo.id]))
    const words = [
      'priya · Rejected a request to override a freeze',
      'Error Budget agent · Tried to lift a freeze: Override freeze for checkout',
      'priya · Approved a request to override a freeze',
      'priya · Rejected a request to lift a freeze',
      'Error Budget agent · Asked to lift a freeze: Lift the deployment freeze on checkout?',
      'priya · Approved a request to lift a freeze',
      'priya · Rejected a request to lift a freeze',
      'Error Budget agent · Tried to lift a freeze: Lift the deployment freeze on checkout?',
      'Error Budget agent · Closed the request to lift the freeze on checkout: freeze already ended',
      'Error Budget agent · Would have closed a request to lift a freeze',
    ]
    expect(timedRows('What the agents did')).toEqual([
      ...words.map((w, i) => `15:0${i} | ${w}`),
      ...words.map((w, i) => `15:2${i} | ${w}`),
    ])
  })

  it('a close only recorded, and the SLO the gate created, read their label alone, as the agent page’s rows do; a proposal keeps its description', async () => {
    const from = at(12, 14, 30)
    const budgetAgent = { agent_id: 'error-budget-agent', actor: 'error-budget-agent', actor_label: 'Error Budget agent' }
    // Under record-only the gate writes the action's own row, outcome skipped, with its params and nothing closed (platform/actions.py)
    const recorded = { status: 'skipped', outcome: 'skipped' as const, output_data: { action_id: 'act-1', result: "Recorded only: the agent's policy is record-only, so nothing was done" } }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        activity: [
          auditRow('freeze-close-recorded', at(12, 14, 40), {
            ...budgetAgent,
            ...recorded,
            action_type: 'close_freeze_request',
            action_label: 'Would have closed a freeze request',
            description: 'Close the freeze request on checkout: budget recovered',
            input_data: { service: 'checkout', approval_id: 'ap-1', closed_reason: 'budget recovered', slo_id: paymentsSlo.id },
          }),
          auditRow('lift-close-recorded', at(12, 14, 50), {
            ...budgetAgent,
            ...recorded,
            action_type: 'close_lift_request',
            action_label: 'Would have closed a request to lift a freeze',
            description: 'Close the request to lift the freeze on checkout: freeze already ended',
            input_data: { service: 'checkout', approval_id: 'ap-2', closed_reason: 'freeze already ended' },
          }),
          // The gate's run names the SLO it created (platform/actions.py), so the row is on this SLO's panel alone
          auditRow('created', at(12, 15), {
            action_type: 'create_slo',
            action_label: 'Created an SLO',
            description: 'Create SLO: checkout-availability (99.5% availability) on checkout POST /payments',
            input_data: { slo_name: 'checkout-availability', slo_type: 'availability', target: 0.995, service: 'checkout', slo_id: paymentsSlo.id },
          }),
          // Only recorded, it created nothing and names no SLO: what it would have created is in its description
          auditRow('create-recorded', at(12, 15, 5), {
            ...recorded,
            action_type: 'create_slo',
            action_label: 'Would have created an SLO',
            description: 'Create SLO: checkout-latency (99% of requests under 800 ms) on checkout POST /payments',
            input_data: { slo_name: 'checkout-latency', slo_type: 'latency', target: 800, service: 'checkout' },
          }),
          auditRow('proposed', at(12, 15, 10), {
            action_type: 'propose_slo',
            action_label: 'Proposed an SLO',
            description: 'POST /refunds availability at 99.9%',
            input_data: { service: 'checkout', operation: 'POST /refunds' },
          }),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Proposed an SLO/)
    expect(timedRows('What the agents did')).toEqual([
      '14:40 | Error Budget agent · Would have closed a freeze request',
      '14:50 | Error Budget agent · Would have closed a request to lift a freeze',
      '15:00 | SLO agent · Created an SLO',
      '15:05 | SLO agent · Would have created an SLO: Create SLO: checkout-latency (99% of requests under 800 ms) on checkout POST /payments',
      '15:10 | SLO agent · Proposed an SLO: POST /refunds availability at 99.9%',
    ])
  })

  it('a proposal accepted reads its label alone where its row names this SLO, which it created; a proposal keeps its description', async () => {
    const from = at(12, 14, 30)
    // As POST /api/slos/proposals/{id}/accept writes it, in the transaction that saves the SLO it creates (api/slos.py)
    const accepted = (slo: Record<string, string>) => ({
      actor_kind: 'person' as const,
      actor: 'sam',
      actor_label: 'sam',
      action_type: 'accept_slo_proposal',
      action_label: 'Accepted an SLO proposal',
      description: 'Accepted the proposed availability SLO for checkout POST /payments',
      input_data: { proposal_id: 'prop-1', service: 'checkout', operation: 'POST /payments', slo_type: 'availability', target: 0.995, ...slo },
      output_data: {},
    })
    serveDrill(api, {
      [from]: {
        breakdown: breakdown(),
        activity: [
          auditRow('proposed', at(12, 14, 35), {
            action_type: 'propose_slo',
            action_label: 'Proposed an SLO',
            description: 'POST /payments availability at 99.5%',
            input_data: { service: 'checkout', operation: 'POST /payments' },
          }),
          auditRow('accepted', at(12, 14, 40), accepted({ slo_id: paymentsSlo.id })),
          // Another SLO's accept is on that SLO's panel, not this one's
          auditRow('accepted-other', at(12, 14, 45), accepted({ slo_id: 'slo-cart' })),
          // An accept from before accepts named their SLO names none: on each SLO's panel of the service, it says which
          auditRow('accepted-older', at(12, 14, 50), accepted({})),
        ],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Proposed an SLO/)
    expect(timedRows('What the agents did')).toEqual([
      '14:35 | SLO agent · Proposed an SLO: POST /payments availability at 99.5%',
      '14:40 | sam · Accepted an SLO proposal',
      '14:50 | sam · Accepted an SLO proposal: Accepted the proposed availability SLO for checkout POST /payments',
    ])
  })

  it('L: the alert raised before the bucket is this SLO’s, behind 10 newer alerts of another SLO', async () => {
    const from = at(12, 15)
    // Newer than this SLO's alert at 14:38: one naming no SLO, which isn't its alert, and 10 of another SLO's
    const cart = Array.from({ length: 10 }, (_, i) =>
      auditRow(`alert-cart-${i}`, at(12, 14, 40 + i), { input_data: { slo_id: 'slo-cart', alert_window: { long_window_hours: 6 } } }),
    )
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
        alerts: [auditRow('alert-1438', at(12, 14, 38)), auditRow('alert-none', at(12, 14, 39), { input_data: { alert_window: { long_window_hours: 1 } } }), ...cart],
      },
    })
    open({ from, to: from + Q })
    expect(await within(await findRegion('What the agents did')).findByText("Raised before this bucket. It isn't raised again within 1 h.")).toBeInTheDocument()
    expect(timedRows('What the agents did')).toEqual([
      "14:38 | SLO agent · Raised a burn-rate alert: POST /payments availability is burning at 25.1× over the last hour, with 88.4% of its budget left. Severity: page.Raised before this bucket. It isn't raised again within 1\u00a0h.",
    ])
  })

  it('L: an alert that cleared before the bucket isn’t listed above the one raised when the burn came back', async () => {
    const from = at(12, 15)
    const critical = { slo_id: paymentsSlo.id, severity: 'critical', alert_window: { long_window_hours: 1, short_window_minutes: 5 } }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
        alerts: [auditRow('alert-1438', at(12, 14, 38), { input_data: critical })],
        clears: [clearRow('clear-1450', at(12, 14, 50), ['critical'])],
        activity: [auditRow('alert-1505', at(12, 15, 5), { input_data: critical })],
      },
    })
    open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Raised a burn-rate alert/)
    expect(timedRows('What the agents did')).toEqual([
      '15:05 | SLO agent · Raised a burn-rate alert: POST /payments availability is burning at 25.1× over the last hour, with 88.4% of its budget left. Severity: page.',
    ])
    expect(screen.queryByText(/isn't raised again/)).not.toBeInTheDocument()
  })

  it('L: an alert with a 72-hour window says so in days, as a length does', async () => {
    const from = at(12, 15)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
        alerts: [auditRow('alert-slow', at(10, 16), { input_data: { slo_id: paymentsSlo.id, alert_window: { long_window_hours: 72, short_window_minutes: 360 } } })],
      },
    })
    open({ from, to: from + Q })
    expect(await within(await findRegion('What the agents did')).findByText("Raised before this bucket. It isn't raised again within 3 days.")).toBeInTheDocument()
    expect(timedRows('What the agents did')[0]).toMatch(/^10\u00a0Nov\u00a016:00 \| SLO agent/)
  })

  it('L: an alert whose window had closed before the bucket isn’t shown', async () => {
    const from = at(12, 15)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
        alerts: [auditRow('alert-1350', at(12, 13, 50))],
      },
    })
    open({ from, to: from + Q })
    expect(await screen.findByText('Nothing recorded for this SLO from 15:00 to 16:15.')).toBeInTheDocument()
  })

  // "Raised before" shows each alert of this SLO's whose window still covers the selection's start, from
  // the earlier alerts the panel reads already, newest first, at most one for each window, the newest: a newer alert
  // that has ended hides none still covering. The same words as for one
  describe('L: alerts raised before the bucket, each still covering its start', () => {
    const own = (hours: number) => ({ input_data: { slo_id: paymentsSlo.id, alert_window: { long_window_hours: hours } } })
    const alertText = 'SLO agent · Raised a burn-rate alert: POST /payments availability is burning at 25.1× over the last hour, with 88.4% of its budget left. Severity: page.'
    const raised = (within: string) => `Raised before this bucket. It isn't raised again within ${within}.`

    it('X26’s bucket, 28 Nov 19:00: Payments’ 24 h alert from 27 Nov 20:41:33 still covers it, behind its newer 6 h alert from 28 Nov 06:22 that had ended', async () => {
      const from = at(28, 19)
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({ from: iso(from), to: iso(from + HOUR), figures: { total: 7200, errors: 41, bad: 41, sli: 0.994306, burn_rate: 1.14, p99_ms: 900 } }),
          alerts: [auditRow('alert-6h', at(28, 6, 22), own(6)), auditRow('alert-24h', at(27, 20, 41, 33), own(24))],
        },
      })
      const series = chartSeries({ from: iso(at(28, 0)), step_seconds: 3600, resolution_seconds: 60, as_of: iso(at(29, 0)), buckets: [] })
      open({ series, from, to: from + HOUR })
      expect(await within(await findRegion('What the agents did')).findByText(raised('24 h'))).toBeInTheDocument()
      expect(timedRows('What the agents did')).toEqual([`27\u00a0Nov\u00a020:41 | ${alertText}${raised('24\u00a0h')}`])
      expect(screen.queryByText(/^Nothing recorded/)).not.toBeInTheDocument()
    })

    it('two covering alerts of different windows: both, newest first', async () => {
      const from = at(12, 15)
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
          // A 1 h alert from 14:38, covering 15:00 to 15:38; a 6 h one from 12:10, to 18:10
          alerts: [auditRow('alert-1h', at(12, 14, 38), own(1)), auditRow('alert-6h', at(12, 12, 10), own(6))],
        },
      })
      open({ from, to: from + Q })
      expect(await within(await findRegion('What the agents did')).findByText(raised('6 h'))).toBeInTheDocument()
      expect(timedRows('What the agents did')).toEqual([`14:38 | ${alertText}${raised('1\u00a0h')}`, `12:10 | ${alertText}${raised('6\u00a0h')}`])
    })

    it('two covering alerts of the same window: the newer alone', async () => {
      const from = at(12, 15)
      serveDrill(api, {
        [from]: {
          breakdown: breakdown({ from: iso(from), to: iso(from + Q), figures: { total: 1820, errors: 41, bad: 41, sli: 0.977473, burn_rate: 4.5, p99_ms: 900 } }),
          // Two 6 h alerts, from 14:20 and from 12:10: both cover 15:00
          alerts: [auditRow('alert-6h-new', at(12, 14, 20), own(6)), auditRow('alert-6h-old', at(12, 12, 10), own(6))],
        },
      })
      open({ from, to: from + Q })
      expect(await within(await findRegion('What the agents did')).findByText(raised('6 h'))).toBeInTheDocument()
      expect(timedRows('What the agents did')).toEqual([`14:20 | ${alertText}${raised('6\u00a0h')}`])
    })
  })

  it('L: older activity isn’t kept: the line says where it starts, or that there is none', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, { [from]: { breakdown: breakdown({ activity_from: iso(at(12, 15)) }) } })
    const { move } = open({ from, to: from + Q })
    expect(await screen.findByText("Older activity isn't kept, so this starts at 12 Nov 15:00.")).toBeInTheDocument()
    // Nothing in the part it keeps: a line says so, from where the log starts, its times as the span line's
    expect(within(region('What the agents did')).getByText('Nothing recorded for this SLO from 15:00 to 15:45.')).toBeInTheDocument()
    serveDrill(api, {
      [from - Q]: {
        breakdown: breakdown({
          from: iso(from - Q),
          figures: { total: 1790, errors: 118, bad: 118, sli: 0.934078, burn_rate: 13.18, p99_ms: 900 },
          activity_from: iso(at(12, 18)),
        }),
      },
    })
    move({ from: from - Q, to: from })
    expect(await screen.findByText("Older activity isn't kept, so there's none for this bucket.")).toBeInTheDocument()
    expect(screen.queryByText(/Nothing recorded/)).not.toBeInTheDocument()
  })

  describe('on a service-wide SLO, its operations’ burn-rate alerts', () => {
    /** checkout availability's bucket from `start`, By operation, and the chart it's on. */
    const wideFigures = { total: 11_426, errors: 455, bad: 455, sli: 0.96018, burn_rate: 7.96, p99_ms: 1300 }
    const wideBreakdown = (start: number) =>
      breakdown({
        slo_id: checkoutSlo.id,
        from: iso(start),
        to: iso(start + Q),
        figures: wideFigures,
        group_by: 'operation',
        operations: {
          rows: [
            { operation: 'POST /payments', total: 1812, bad: 402, sli: 0.778146 },
            { operation: 'GET /search', total: 9614, bad: 53, sli: 0.994487 },
          ],
          others: null,
        },
      })
    const wideSeries = (start: number) => chartSeries({ slo_id: checkoutSlo.id, buckets: [{ start: iso(start), ...wideFigures }] })
    const SEARCH_LINE = 'GET /search latency is burning at 9× over the last 6 hours, with 70.0% of its budget left. Severity: ticket.'

    it('What the agents did lists an operation’s alert among the whole service’s rows, as the API keeps them', async () => {
      const from = at(12, 14, 30)
      const search = { slo_id: searchSlo.id, alert_window: { long_window_hours: 6, short_window_minutes: 30 } }
      serveDrill(api, {
        [from]: {
          breakdown: wideBreakdown(from),
          requests: requestPage({ matched: 455, groups: null }),
          activity: [
            // POST /payments's alert, and GET /search's beside an SLO the API holds none of, come in
            auditRow('a-payments', at(12, 14, 38)),
            auditRow('a-search', at(12, 14, 41), { description: SEARCH_LINE, input_data: { ...search, slos: [search, { slo_id: 'slo-gone' }] } }),
            // An alert of an SLO it doesn't hold, a budget warning about POST /payments and a person's approval of its
            // alert stay out
            auditRow('a-other', at(12, 14, 43), { description: 'GET /cart availability is burning at 7× over the last hour.', input_data: { slo_id: 'slo-cart' } }),
            auditRow('a-warning', at(12, 14, 44), {
              agent_id: 'error-budget-agent',
              action_type: 'budget_warning',
              actor: 'error-budget-agent',
              actor_label: 'Error Budget agent',
              action_label: 'Raised a budget warning',
              description: 'checkout has 18.4% of its error budget left.',
              input_data: { service: 'checkout', slo_id: paymentsSlo.id },
            }),
            auditRow('a-approved', at(12, 14, 45), {
              status: 'approved',
              actor_kind: 'person',
              actor: 'sam',
              actor_label: 'sam',
              action_label: 'Approved a request to raise a burn-rate alert',
              output_data: { approval_id: 'ap-1' },
            }),
            auditRow('a-freeze', at(12, 14, 50), {
              agent_id: 'error-budget-agent',
              action_type: 'deployment_freeze',
              actor: 'error-budget-agent',
              actor_label: 'Error Budget agent',
              action_label: 'Recorded a freeze',
              description: 'checkout is frozen while its budget recovers',
              input_data: { service: 'checkout', slo_id: checkoutSlo.id },
            }),
          ],
        },
      })
      open({ slo: checkoutSlo, series: wideSeries(from), from, to: from + Q })
      await screen.findByText(/Recorded a freeze/)
      expect(timedRows('What the agents did')).toEqual([
        '14:38 | SLO agent · Raised a burn-rate alert: POST /payments availability is burning at 25.1× over the last hour, with 88.4% of its budget left. Severity: page.',
        `14:41 | SLO agent · Raised a burn-rate alert: ${SEARCH_LINE}`,
        '14:50 | Error Budget agent · Recorded a freeze: checkout is frozen while its budget recovers',
      ])
      // The list's read takes the operations' alerts with the whole service's rows; the earlier alert's read leaves them out
      const audit = api.callsTo('GET /api/audit')
      const list = audit.find(c => !c.query.get('action'))
      expect([list?.query.get('slo'), list?.query.has('operation_alerts'), list?.query.get('limit')]).toEqual([checkoutSlo.id, false, '101'])
      expect(audit.find(c => c.query.get('action'))?.query.get('operation_alerts')).toBe('false')
    })

    it('L: its own alert raised before the bucket shows behind 10 newer alerts of an operation’s', async () => {
      const from = at(12, 15)
      const window = { long_window_hours: 6, short_window_minutes: 30 }
      const own = auditRow('alert-own', at(12, 14, 20), {
        description: 'checkout availability is burning at 8× over the last 6 hours, with 70.0% of its budget left. Severity: ticket.',
        input_data: { slo_id: checkoutSlo.id, alert_window: window, slos: [{ slo_id: checkoutSlo.id, alert_window: window }] },
      })
      const payments = Array.from({ length: 10 }, (_, i) => auditRow(`alert-payments-${i}`, at(12, 14, 30 + i)))
      serveDrill(api, { [from]: { breakdown: wideBreakdown(from), requests: requestPage({ matched: 455, groups: null }), alerts: [own, ...payments] } })
      open({ slo: checkoutSlo, series: wideSeries(from), from, to: from + Q })
      expect(await within(await findRegion('What the agents did')).findByText("Raised before this bucket. It isn't raised again within 6 h.")).toBeInTheDocument()
      expect(timedRows('What the agents did')).toEqual([
        "14:20 | SLO agent · Raised a burn-rate alert: checkout availability is burning at 8× over the last 6 hours, with 70.0% of its budget left. Severity: ticket.Raised before this bucket. It isn't raised again within 6 h.",
      ])
    })
  })

  describe('What the agents did reads the log oldest first, 100 rows at most', () => {
    const from = at(12, 14, 30)
    // Oldest first from the bucket's start: the next bucket starts later, and shows what came after where it lists the
    // first row left out
    const STOPS = 'The list stops at 100. The next bucket shows what came after.'
    const STOPS_ALONE = 'The list stops at 100.'
    /** `n` rows from `start` on, `gap` ms apart, oldest first as order=oldest lists them. */
    const oldestRows = (n: number, { sloId = paymentsSlo.id, start = from + 5000, gap = 3000 } = {}) =>
      Array.from({ length: n }, (_, i) =>
        auditRow(`r-${i}`, start + i * gap, { action_type: 'note', action_label: 'Noted', description: `row ${i}`, input_data: { slo_id: sloId } }),
      )
    /** A row at `when` naming an SLO, as GET /api/audit lists it. */
    const note = (id: string, when: number, sloId: string) =>
      auditRow(id, when, { action_type: 'note', action_label: 'Noted', description: id, input_data: { slo_id: sloId } })
    const activityReads = () => api.callsTo('GET /api/audit').filter(c => !c.query.get('action'))

    it('fewer than 100: every row, oldest first, and no line after them', async () => {
      serveDrill(api, { [from]: { activity: OUTAGE_ACTIVITY } })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      await within(agents).findByText(/Added a correction window/)
      expect(timedRows('What the agents did').map(r => r.slice(0, 5))).toEqual(['14:38', '14:52'])
      expect(within(agents).queryByText(/The list stops at/)).not.toBeInTheDocument()
      // One read, from the bucket's start, with no cursor: this SLO's rows and those naming none, as the API keeps them
      // (another SLO's at 14:40 isn't read), and one row past the 100, the first the list would leave out
      const [read, ...others] = activityReads()
      expect(others).toEqual([])
      expect(Date.parse(read?.query.get('from') as string)).toBe(from)
      expect(read?.query.get('order')).toBe('oldest')
      expect(read?.query.get('slo')).toBe(paymentsSlo.id)
      expect(read?.query.get('limit')).toBe('101')
      expect(read?.query.get('cursor')).toBeNull()
    })

    it('exactly 100 and no more: all 100, and no line after them', async () => {
      serveDrill(api, { [from]: { activity: auditPages(oldestRows(100)) } })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      await within(agents).findByText(/row 99$/)
      expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
      expect(timedRows('What the agents did')[0]).toMatch(/^14:30 \| SLO agent · Noted: row 0$/)
      expect(within(agents).queryByText(/The list stops at/)).not.toBeInTheDocument()
      expect(activityReads()).toHaveLength(1)
    })

    it('more past the 100, the first left out in the next bucket: the 100, then the line saying where the rest shows', async () => {
      // 10 s apart from 14:30:05: the 100th at 14:46:35, the first left out at 14:46:45, after the next bucket's 14:45
      serveDrill(api, { [from]: { activity: auditPages(oldestRows(120, { gap: 10_000 })) } })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      const line = await within(agents).findByText(STOPS)
      expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
      expect(within(agents).queryByText(/row 100$/)).not.toBeInTheDocument()
      // The list's last word, after its rows
      expect(within(agents).getByRole('list').compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      // The panel reads no further page
      expect(activityReads()).toHaveLength(1)
    })

    it('more past the 100, all in one second before the next bucket: the line ends after its first sentence', async () => {
      // As catalog's 124 rows at 08:01:25, here at 14:31:25, a millisecond apart: the next bucket starts after them all
      serveDrill(api, { [from]: { activity: auditPages(oldestRows(124, { start: from + 85_700, gap: 1 })) } })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      expect(await within(agents).findByText(STOPS_ALONE)).toBeInTheDocument()
      expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
      expect(within(agents).queryByText(/what came after/)).not.toBeInTheDocument()
    })

    it('more past the 100 on the bucket filling up: no next bucket, so the line ends after its first sentence', async () => {
      // Read after the chart was, so the first row left out (16:16:45) is past the bucket's end
      const live = at(12, 16)
      serveDrill(api, { [live]: { activity: auditPages(oldestRows(120, { start: live + 5000, gap: 10_000 })) } })
      open({ from: live, to: live + Q })
      const agents = await findRegion('What the agents did')
      expect(await within(agents).findByText(STOPS_ALONE)).toBeInTheDocument()
      expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
    })

    it('another SLO’s rows aren’t read: every row this SLO’s list shows, and no line where they number under 100', async () => {
      // This SLO's row at 14:31, another SLO's 149 from 14:46, 2 s apart, and this SLO's next at 14:55: of the service's
      // 151, the read has this SLO's 2
      serveDrill(api, {
        [from]: {
          activity: [
            note('this SLO at 14:31', at(12, 14, 31), paymentsSlo.id),
            ...Array.from({ length: 149 }, (_, i) => note(`cart ${i}`, at(12, 14, 46) + i * 2000, 'slo-cart')),
            note('this SLO at 14:55', at(12, 14, 55), paymentsSlo.id),
          ],
        },
      })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      await within(agents).findByText(/this SLO at 14:55/)
      expect(timedRows('What the agents did')).toEqual(['14:31 | SLO agent · Noted: this SLO at 14:31', '14:55 | SLO agent · Noted: this SLO at 14:55'])
      expect(within(agents).queryByText(/The list stops at/)).not.toBeInTheDocument()
    })

    it('101 rows read among another SLO’s: all 100 shown, then the line that the list stops at them', async () => {
      // This SLO's every 4 s from 14:30:05, another SLO's between them: the read has this SLO's 100 and its 101st, at
      // 14:36:45, before the next bucket, so the line ends after its first sentence
      serveDrill(api, {
        [from]: {
          activity: Array.from({ length: 120 }, (_, i) => [
            note(`row ${i}`, from + 5000 + i * 4000, paymentsSlo.id),
            note(`cart ${i}`, from + 7000 + i * 4000, 'slo-cart'),
          ]).flat(),
        },
      })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      expect(await within(agents).findByText(STOPS_ALONE)).toBeInTheDocument()
      expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
      expect(timedRows('What the agents did').at(-1)).toBe('14:36 | SLO agent · Noted: row 99')
      expect(within(agents).queryByText(/cart/)).not.toBeInTheDocument()
    })

    it('the line says the next bucket shows what came after by the 101st row read, whatever another SLO has between', async () => {
      // This SLO's row at 14:31, then from 14:46 its rows every 10 s and another SLO's 5 s after each: the read has 14:31
      // and 99 from 14:46, its 101st at 15:02:30. The next bucket's read from 14:45 has it among its first 100
      serveDrill(api, {
        [from]: {
          activity: [
            note('this SLO at 14:31', at(12, 14, 31), paymentsSlo.id),
            ...Array.from({ length: 120 }, (_, i) => [
              note(`row ${i}`, at(12, 14, 46) + i * 10_000, paymentsSlo.id),
              note(`cart ${i}`, at(12, 14, 46) + 5000 + i * 10_000, 'slo-cart'),
            ]).flat(),
          ],
        },
      })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      expect(await within(agents).findByText(STOPS)).toBeInTheDocument()
      expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
      expect(within(agents).queryByText(/cart/)).not.toBeInTheDocument()
    })

    it('another SLO’s row before the next bucket isn’t read: the next bucket would list the same 100, so the line ends after its first sentence', async () => {
      // Another SLO's row at 14:31, then this SLO's from 14:46, 10 s apart: the read has this SLO's 100, all after 14:45,
      // and its 101st at 15:02:40. The next bucket's read from 14:45 has the same 100
      serveDrill(api, {
        [from]: {
          activity: [note('another SLO', at(12, 14, 31), 'slo-cart'), ...oldestRows(120, { start: at(12, 14, 46), gap: 10_000 })],
        },
      })
      open({ from, to: from + Q })
      const agents = await findRegion('What the agents did')
      expect(await within(agents).findByText(STOPS_ALONE)).toBeInTheDocument()
      expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
      expect(within(agents).queryByText(/another SLO/)).not.toBeInTheDocument()
    })
  })

  it('a panel opened again reads what happened around the bucket again; moving back to a bucket doesn’t', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, { [from]: { activity: OUTAGE_ACTIVITY }, [from - Q]: {} })
    const { move, reopen } = open({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Raised a burn-rate alert/)
    // The audit log's three reads (the list, the alerts before and the clears), the deploys and the corrections
    const around = () =>
      ['GET /api/audit', 'GET /api/deployments', 'GET /api/slos/:id/correction-windows'].map(r => api.callsTo(r).length).join(' ')
    expect(around()).toBe('3 1 1')
    move({ from: from - Q, to: from })
    await waitFor(() => expect(around()).toBe('6 2 2'))
    move({ from, to: from + Q })
    await within(await findRegion('What the agents did')).findByText(/Raised a burn-rate alert/)
    expect(around()).toBe('6 2 2')
    reopen({ from, to: from + Q })
    await waitFor(() => expect(around()).toBe('9 3 3'))
  })

  it('waits for the page’s own deploys while they load, rather than read them again', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, { [from]: {} })
    const loading: PageDeploys = { data: undefined, pending: true, from: at(11, 16), to: AS_OF, readAt: 0 }
    const { move } = open({ from, to: from + Q, pageDeploys: loading })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(sectionOf(within(panel()).getByRole('heading', { level: 3, name: 'What changed' }))).toHaveAttribute('aria-busy', 'true')
    move({ from, to: from + Q, pageDeploys: { ...loading, data: [OUTAGE_DEPLOY], pending: false, readAt: AS_OF } })
    expect(await within(region('What changed')).findByText(/Deployed v2.3.1/)).toBeInTheDocument()
    expect(api.callsTo('GET /api/deployments')).toEqual([])
  })

  it('uses the page’s own deploys when the window is inside what it read', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, { [from]: {} })
    open({
      from,
      to: from + Q,
      pageDeploys: {
        data: [OUTAGE_DEPLOY, { ...OUTAGE_DEPLOY, id: 'at-end', version: 'v2.3.2', deployed_at: iso(from + Q) }],
        pending: false,
        from: at(11, 16),
        to: AS_OF,
        readAt: AS_OF,
      },
    })
    expect(await within(await findRegion('What changed')).findByText(/Deployed v2.3.1/)).toBeInTheDocument()
    // A deploy at the selection's end is the next bucket's
    expect(screen.queryByText(/v2.3.2/)).not.toBeInTheDocument()
    expect(api.callsTo('GET /api/deployments')).toEqual([])
  })
})

/** A describe's tests with the clock in `zone`, as a reader there has it: the series' days are UTC's wherever they are. */
function inZone(zone: string) {
  const was = process.env.TZ
  beforeAll(() => {
    process.env.TZ = zone
  })
  afterAll(() => {
    if (was === undefined) delete process.env.TZ
    else process.env.TZ = was
  })
}

/** By time's busiest bar's line, the two ends under its strip, and the panel's heading. */
const busiestLine = async () => (await within(panel()).findByText(/^most (on|at) /)).textContent
const stripEnds = () => Array.from(panel().querySelector('[data-bar]')?.parentElement?.nextElementSibling?.children ?? []).map(e => e.textContent)
const panelHeading = () => within(panel()).getByRole('heading', { level: 2 }).textContent

describe('M: a long drag, in wider bars from its start', () => {
  describe('in UTC, where the series’ days are whole days', () => {
    // Built from UTC's midnights, as the series' days are: from one local midnight to another, 31 Oct to 2 Nov is
    // 49 hours where summer time ends on 1 Nov
    inZone('UTC')

    it('heads whole local days by their first and last day, as the bars name them: the range’s end isn’t one of its days', async () => {
      const daily = chartSeries({ from: iso(Date.UTC(2026, 7, 14)), step_seconds: 86_400, resolution_seconds: 3600, buckets: [] })
      const heading = () => within(panel()).getByRole('heading', { level: 2 }).textContent
      // 6 Nov 00:00 to 8 Nov 00:00 is 6 and 7 Nov, the month written once
      const { move } = open({ series: daily, from: Date.UTC(2026, 10, 6), to: Date.UTC(2026, 10, 8) })
      expect(heading()).toBe('6 – 7\u00a0Nov ·\u00a02\u00a0days')
      expect(screen.getByRole('complementary', { name: 'Errors, 6 – 7\u00a0Nov' })).toBeInTheDocument()
      // Across a month, both
      move({ series: daily, from: Date.UTC(2026, 9, 31), to: Date.UTC(2026, 10, 2) })
      expect(heading()).toBe('31\u00a0Oct – 1\u00a0Nov ·\u00a02\u00a0days')
      // The 90-day chart's whole range, ending 12 Nov 00:00: the approved design's frame M, its last day 11 Nov
      move({ series: daily, from: Date.UTC(2026, 7, 14), to: Date.UTC(2026, 10, 12) })
      expect(heading()).toBe('14\u00a0Aug – 11\u00a0Nov ·\u00a090\u00a0days')
      // The live region says the same once the panel has moved
      expect(panel().querySelector('[aria-live]')?.textContent).toMatch(/^14\u00a0Aug – 11\u00a0Nov ·\u00a090\u00a0days/)
    })

    it('names bars of days from a drag’s start off midnight by their start, and the strip’s ends by their times', async () => {
      // The 30-day chart's 6-hour buckets: a drag of more than 15 days is in days, from where it starts, here 06:00
      const from = Date.UTC(2026, 9, 20, 6)
      const to = Date.UTC(2026, 10, 9, 12)
      const figures = { total: 600_000, errors: 3000, bad: 3000, sli: 0.995, burn_rate: 1, p99_ms: 900 }
      const sixHourly = chartSeries({ from: iso(Date.UTC(2026, 9, 17)), step_seconds: 21_600, resolution_seconds: 3600, buckets: [] })
      // 20 whole days and a last bar of 6 hours; the busiest from 6 Nov 06:00
      const counts = Array<number>(21).fill(60)
      counts[17] = 2213
      const fromStart = counts.map((bad, i) => ({ ...bars(from + i * DAY, 86_400, [bad])[0]!, end: iso(Math.min(from + (i + 1) * DAY, to)) }))
      serveDrill(api, {
        [from]: { breakdown: breakdown({ from: iso(from), to: iso(to), figures, by_time: { bar_seconds: 86_400, anchored: 'from', bars: fromStart } }) },
      })
      open({ series: sixHourly, from, to })
      expect(await busiestLine()).toBe('most at 6\u00a0Nov\u00a006:00: 2,213 errors')
      expect(stripEnds()).toEqual(['20\u00a0Oct\u00a006:00', '9\u00a0Nov\u00a012:00'])
    })
  })

  it('names the bars by days and the busiest by its days; the last, shorter bar is narrower', async () => {
    // 89 daily buckets: 45 bars of 2 days from the drag's start, the last one a day, each from a local midnight
    const day = (n: number) => new Date(2026, 7, 14 + n).getTime()
    const from = day(0)
    const to = day(89)
    const daily = chartSeries({
      from: iso(from),
      step_seconds: 86_400,
      resolution_seconds: 3600,
      buckets: [{ start: iso(from), total: 2_000_000, errors: 4906, bad: 4906, sli: 0.997547, burn_rate: 0.49, p99_ms: 900 }],
    })
    const counts = Array<number>(45).fill(80)
    counts[40] = 1146
    counts[0] = 4906 - 80 * 43 - 1146
    const wide = counts.map((bad, i) => ({ ...bars(day(2 * i), 2 * 86_400, [bad])[0]!, end: iso(day(Math.min(2 * i + 2, 89))) }))
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(to),
          figures: { total: 2_000_000, errors: 4906, bad: 4906, sli: 0.997547, burn_rate: 0.49, p99_ms: 900 },
          by_time: { bar_seconds: 172_800, anchored: 'from', bars: wide },
        }),
      },
    })
    open({ series: daily, from, to })
    expect((await screen.findByText('By 2 days')).textContent).toBe('By\u00a02\u00a0days')
    // The busiest bar, 2 Nov 00:00 to 4 Nov 00:00, by its two days, not its first: what the two share written once
    expect(screen.getByText('most on 2 – 3 Nov: 1,146 errors').textContent).toBe('most on 2 – 3\u00a0Nov: 1,146 errors')
    const drawn = panel().querySelectorAll<HTMLElement>('[data-bar]')
    expect(drawn).toHaveLength(45)
    expect(drawn[0]?.style.flexGrow).toBe('1')
    expect(drawn[44]?.style.flexGrow).toBe('0.5')
    expect(screen.getByText(dayjs(from).format('D MMM'), { selector: 'p > span' })).toBeInTheDocument()
    // The right end is the last day, 10 Nov: the range ends at 11 Nov 00:00, which isn't one of its days
    expect(screen.getByText(dayjs(day(88)).format('D MMM'), { selector: 'p > span' })).toBeInTheDocument()
    expect(screen.queryByText(dayjs(to).format('D MMM'), { selector: 'p > span' })).not.toBeInTheDocument()
  })

  it('a busiest bar across a month names both months; a day’s bar, its date alone, as before', async () => {
    const day = (n: number) => new Date(2026, 9, 25 + n).getTime()
    const figures = { total: 600_000, errors: 3000, bad: 3000, sli: 0.995, burn_rate: 1, p99_ms: 900 }
    const daily = chartSeries({
      from: iso(day(0)),
      step_seconds: 86_400,
      resolution_seconds: 3600,
      buckets: [{ start: iso(day(0)), ...figures }],
    })
    // Bars of 2 days from 25 Oct: the busiest is 31 Oct and 1 Nov
    const twoDays = [400, 300, 500, 1200, 600].map((bad, i) => ({ ...bars(day(2 * i), 2 * 86_400, [bad])[0]!, end: iso(day(2 * i + 2)) }))
    serveDrill(api, {
      [day(0)]: {
        breakdown: breakdown({ from: iso(day(0)), to: iso(day(10)), figures, by_time: { bar_seconds: 172_800, anchored: 'from', bars: twoDays } }),
      },
    })
    const { move } = open({ series: daily, from: day(0), to: day(10) })
    expect((await screen.findByText('most on 31 Oct – 1 Nov: 1,200 errors')).textContent).toBe('most on 31\u00a0Oct – 1\u00a0Nov: 1,200 errors')

    // By day: the busiest day, 7 Nov, by its date
    const oneDay = [400, 300, 500, 1200, 600].map((bad, i) => ({ ...bars(day(9 + i), 86_400, [bad])[0]!, end: iso(day(10 + i)) }))
    serveDrill(api, {
      [day(9)]: {
        breakdown: breakdown({ from: iso(day(9)), to: iso(day(14)), figures, by_time: { bar_seconds: 86_400, anchored: 'epoch', bars: oneDay } }),
      },
    })
    move({ series: daily, from: day(9), to: day(14) })
    expect((await screen.findByText('most on 6 Nov: 1,200 errors')).textContent).toBe('most on 6\u00a0Nov: 1,200 errors')
  })

  it('a busiest day tied with another names none either: no "most on" line', async () => {
    const from = new Date(2026, 7, 14).getTime()
    const to = from + 6 * DAY
    const daily = chartSeries({
      from: iso(from),
      step_seconds: 86_400,
      resolution_seconds: 3600,
      buckets: [{ start: iso(from), total: 600_000, errors: 3000, bad: 3000, sli: 0.995, burn_rate: 1, p99_ms: 900 }],
    })
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(to),
          figures: { total: 600_000, errors: 3000, bad: 3000, sli: 0.995, burn_rate: 1, p99_ms: 900 },
          by_time: { bar_seconds: 86_400, anchored: 'epoch', bars: bars(from, 86_400, [400, 700, 300, 700, 500, 400]) },
        }),
      },
    })
    open({ series: daily, from, to })
    expect(await screen.findByText('By day')).toBeInTheDocument()
    expect(within(panel()).queryByText(/^most on/)).not.toBeInTheDocument()
    expect(panel().querySelectorAll('[data-bar]')).toHaveLength(6)
  })

  it('a bar width the approved words don’t name has no heading; the busiest bar is still named', async () => {
    // Half-hour bars: never one of the API's widths, so no words are made up for it
    const from = at(12, 14)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(from + 2 * HOUR),
          by_time: { bar_seconds: 1800, anchored: 'from', bars: bars(from, 1800, [120, 200, 50, 32]) },
        }),
      },
    })
    open({ from, to: from + 2 * HOUR })
    const most = await screen.findByText('most at 14:30: 200 errors')
    expect(most.previousSibling?.previousSibling?.textContent).toBe('')
    expect(within(panel()).queryByText(/^By (\d|minute|hour|day)/)).not.toBeInTheDocument()
    expect(panel().querySelectorAll('[data-bar]')).toHaveLength(4)
  })
})

/**
 * The series' days are UTC's, so a bar of a day or more is whole local days only where UTC's midnight is a local one: in
 * UTC, and in London in winter. Anywhere else, or in London's summer, it's named by its start, as a shorter bar is: the
 * busiest bar's line, the strip's ends, and the header of one day picked on the 90-day chart. Bars of 2 days and of 1,
 * the busiest 6 Nov (20 Aug for London's summer) from UTC's midnight, and 20 days to that day still filling up.
 */
describe.each([
  {
    zone: 'UTC', when: 'any day', from2: Date.UTC(2026, 10, 2), from1: Date.UTC(2026, 10, 3),
    most2: 'most on 6 – 7\u00a0Nov: 2,213 errors', ends2: ['2\u00a0Nov', '13\u00a0Nov'], head2: '2 – 13\u00a0Nov ·\u00a012\u00a0days',
    most1: 'most on 6\u00a0Nov: 1,200 errors', ends1: ['3\u00a0Nov', '9\u00a0Nov'], head1: '6\u00a0Nov ·\u00a024\u00a0h', name1: 'Errors, 6\u00a0Nov',
    mostLive: 'most on 6\u00a0Nov: 1,754 errors', endsLive: ['18\u00a0Oct', '6\u00a0Nov'],
    headLive: '18\u00a0Oct – 6\u00a0Nov ·\u00a020\u00a0days ·\u00a0in\u00a0progress',
  },
  {
    zone: 'Europe/London', when: 'in summer, before 25 Oct', from2: Date.UTC(2026, 7, 18), from1: Date.UTC(2026, 7, 17),
    most2: 'most at 20\u00a0Aug\u00a001:00: 2,213 errors', ends2: ['18\u00a0Aug\u00a001:00', '30\u00a0Aug\u00a001:00'],
    head2: '18\u00a0Aug\u00a001:00 – 30\u00a0Aug\u00a001:00 ·\u00a012\u00a0days',
    most1: 'most at 20\u00a0Aug\u00a001:00: 1,200 errors', ends1: ['17\u00a0Aug\u00a001:00', '24\u00a0Aug\u00a001:00'],
    head1: '20\u00a0Aug\u00a001:00 – 21\u00a0Aug\u00a001:00 ·\u00a024\u00a0h', name1: 'Errors, 20\u00a0Aug\u00a001:00 – 21\u00a0Aug\u00a001:00',
    mostLive: 'most at 20\u00a0Aug\u00a001:00: 1,754 errors', endsLive: ['1\u00a0Aug\u00a001:00', '20\u00a0Aug\u00a010:37'],
    headLive: '1\u00a0Aug\u00a001:00 – 21\u00a0Aug\u00a001:00 ·\u00a020\u00a0days ·\u00a0in\u00a0progress',
  },
  {
    zone: 'Europe/London', when: 'in winter', from2: Date.UTC(2026, 10, 2), from1: Date.UTC(2026, 10, 3),
    most2: 'most on 6 – 7\u00a0Nov: 2,213 errors', ends2: ['2\u00a0Nov', '13\u00a0Nov'], head2: '2 – 13\u00a0Nov ·\u00a012\u00a0days',
    most1: 'most on 6\u00a0Nov: 1,200 errors', ends1: ['3\u00a0Nov', '9\u00a0Nov'], head1: '6\u00a0Nov ·\u00a024\u00a0h', name1: 'Errors, 6\u00a0Nov',
    // From 18 Oct, still summer time: the range starts at 01:00, its last day is a whole one
    mostLive: 'most on 6\u00a0Nov: 1,754 errors', endsLive: ['18\u00a0Oct\u00a001:00', '6\u00a0Nov\u00a009:37'],
    headLive: '18\u00a0Oct\u00a001:00 – 7\u00a0Nov\u00a000:00 ·\u00a020\u00a0days ·\u00a0in\u00a0progress',
  },
  {
    zone: 'Asia/Kolkata', when: '+05:30', from2: Date.UTC(2026, 10, 2), from1: Date.UTC(2026, 10, 3),
    most2: 'most at 6\u00a0Nov\u00a005:30: 2,213 errors', ends2: ['2\u00a0Nov\u00a005:30', '14\u00a0Nov\u00a005:30'],
    head2: '2\u00a0Nov\u00a005:30 – 14\u00a0Nov\u00a005:30 ·\u00a012\u00a0days',
    most1: 'most at 6\u00a0Nov\u00a005:30: 1,200 errors', ends1: ['3\u00a0Nov\u00a005:30', '10\u00a0Nov\u00a005:30'],
    head1: '6\u00a0Nov\u00a005:30 – 7\u00a0Nov\u00a005:30 ·\u00a024\u00a0h', name1: 'Errors, 6\u00a0Nov\u00a005:30 – 7\u00a0Nov\u00a005:30',
    mostLive: 'most at 6\u00a0Nov\u00a005:30: 1,754 errors', endsLive: ['18\u00a0Oct\u00a005:30', '6\u00a0Nov\u00a015:07'],
    headLive: '18\u00a0Oct\u00a005:30 – 7\u00a0Nov\u00a005:30 ·\u00a020\u00a0days ·\u00a0in\u00a0progress',
  },
  {
    zone: 'America/St_Johns', when: '-03:30', from2: Date.UTC(2026, 10, 2), from1: Date.UTC(2026, 10, 3),
    most2: 'most at 5\u00a0Nov\u00a020:30: 2,213 errors', ends2: ['1\u00a0Nov\u00a020:30', '13\u00a0Nov\u00a020:30'],
    head2: '1\u00a0Nov\u00a020:30 – 13\u00a0Nov\u00a020:30 ·\u00a012\u00a0days',
    most1: 'most at 5\u00a0Nov\u00a020:30: 1,200 errors', ends1: ['2\u00a0Nov\u00a020:30', '9\u00a0Nov\u00a020:30'],
    head1: '5\u00a0Nov\u00a020:30 – 6\u00a0Nov\u00a020:30 ·\u00a024\u00a0h', name1: 'Errors, 5\u00a0Nov\u00a020:30 – 6\u00a0Nov\u00a020:30',
    mostLive: 'most at 5\u00a0Nov\u00a020:30: 1,754 errors', endsLive: ['17\u00a0Oct\u00a021:30', '6\u00a0Nov\u00a006:07'],
    headLive: '17\u00a0Oct\u00a021:30 – 6\u00a0Nov\u00a020:30 ·\u00a020\u00a0days ·\u00a0in\u00a0progress',
  },
])('bars of days read in $zone, $when', ({ zone, from2, from1, most2, ends2, head2, most1, ends1, head1, name1, mostLive, endsLive, headLive }) => {
  inZone(zone)
  const figures = { total: 600_000, errors: 3000, bad: 3000, sli: 0.995, burn_rate: 1, p99_ms: 900 }
  // The 90-day chart's day buckets, from UTC's midnights
  const daily = chartSeries({
    from: iso(Date.UTC(2026, 7, 14)),
    step_seconds: 86_400,
    resolution_seconds: 3600,
    as_of: iso(Date.UTC(2026, 11, 1)),
    buckets: [{ start: iso(from1), ...figures }],
  })
  it('names the busiest bar of 2 days, and the strip’s ends and the header, by the rule', async () => {
    const to = from2 + 12 * DAY
    // The bar from the busiest day, three after from1, is the busiest
    const counts = [60, 60, 60, 60, 60, 60]
    counts[(from1 + 3 * DAY - from2) / (2 * DAY)] = 2213
    serveDrill(api, {
      [from2]: { breakdown: breakdown({ from: iso(from2), to: iso(to), figures, by_time: { bar_seconds: 172_800, anchored: 'from', bars: bars(from2, 172_800, counts) } }) },
    })
    open({ series: daily, from: from2, to })
    expect(await busiestLine()).toBe(most2)
    expect(stripEnds()).toEqual(ends2)
    expect(panelHeading()).toBe(head2)
  })

  it('names the busiest bar of a day, the strip’s ends, and the header of that one day picked', async () => {
    const to = from1 + 7 * DAY
    const top = from1 + 3 * DAY
    serveDrill(api, {
      [from1]: { breakdown: breakdown({ from: iso(from1), to: iso(to), figures, by_time: { bar_seconds: 86_400, anchored: 'epoch', bars: bars(from1, 86_400, [400, 300, 500, 1200, 600, 200, 100]) } }) },
      [top]: { breakdown: breakdown({ from: iso(top), to: iso(top + DAY), figures, by_time: { bar_seconds: 3600, anchored: 'epoch', bars: bars(top, 3600, Array<number>(24).fill(125)) } }) },
    })
    const { move } = open({ series: daily, from: from1, to })
    expect(await busiestLine()).toBe(most1)
    expect(stripEnds()).toEqual(ends1)
    // That day alone, as the chart's bucket: both its ends and its length, or its date and its length
    move({ series: daily, from: top, to: top + DAY })
    expect(panelHeading()).toBe(head1)
    expect(panel().getAttribute('aria-label')).toBe(name1)
  })

  it('names the day still filling up as the day it fills, though its bar is cut at the chart’s as_of, as the header does', async () => {
    // 20 days to the busiest day, its bar still filling up at 09:37 UTC: the strip's right end
    const top = from1 + 3 * DAY
    const from = top - 19 * DAY
    const asOf = top + 9 * HOUR + 37 * MIN
    const filling = chartSeries({
      from: iso(Date.UTC(2026, 7, 14) - 60 * DAY),
      to: iso(asOf),
      as_of: iso(asOf),
      step_seconds: 86_400,
      resolution_seconds: 3600,
      buckets: [{ start: iso(from), ...figures }],
    })
    const counts = Array<number>(20).fill(60)
    counts[19] = 1754
    const days = bars(from, 86_400, counts).map((bar, i) => (i === 19 ? { ...bar, end: iso(asOf) } : bar))
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({
          from: iso(from),
          to: iso(asOf),
          as_of: iso(asOf),
          in_progress: true,
          figures,
          by_time: { bar_seconds: 86_400, anchored: 'epoch', bars: days },
        }),
      },
    })
    open({ series: filling, from, to: top + DAY })
    expect(await busiestLine()).toBe(mostLive)
    expect(stripEnds()).toEqual(endsLive)
    expect(panelHeading()).toBe(headLive)
  })
})

describe('O: status labels', () => {
  it('names gRPC codes and requests with no status code', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ figures: { ...breakdown().figures, total: 1812, errors: 100, bad: 100 } }),
        requests: requestPage({
          matched: 100,
          spans: [span(at(12, 14, 44), { scheme: 'grpc', code: 14, error: 'connection refused' })],
          groups: {
            by: 'status',
            rows: [
              { scheme: 'grpc', code: 4, spans: 15, weight: 15 },
              { scheme: null, code: null, spans: 5, weight: 5 },
              { scheme: 'grpc', code: 14, spans: 80, weight: 80 },
            ],
            unattributed: null,
          },
        }),
      },
    })
    open({ series: chartSeries({ buckets: [{ start: iso(from), total: 1812, errors: 100, bad: 100, sli: 0.9448, burn_rate: 11, p99_ms: 900 }] }), from, to: from + Q })
    await screen.findByText('All 100 errors')
    expect(breakdownRows('By status')).toEqual(['gRPC 14 Unavailable 80', 'gRPC 4 Deadline exceeded 15', 'No status code 5'])
    expect(requestLinks('The errors')[0]).toHaveTextContent('14:44:00 gRPC 14 1.2 s connection refused')
  })

  it('reads each row’s code as By status counts it, so a request By status puts under gRPC 14 is gRPC 14 in its row', async () => {
    // 13 Nov 16:00: POST /payments answered 503 to requests whose gRPC backend said 14. By status counts those under
    // gRPC 14, and the API gives each row the code it counts it under, so no row reads 503 for them
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ figures: { ...breakdown().figures, total: 1812, errors: 4, bad: 4 } }),
        requests: requestPage({
          matched: 4,
          spans: [
            span(at(12, 14, 44), { scheme: 'grpc', code: 14, error: 'quote backend unavailable' }),
            span(at(12, 14, 43), { scheme: 'grpc', code: 14, error: 'quote backend unavailable' }),
            span(at(12, 14, 42), { scheme: 'http', code: 503, error: 'Service Unavailable' }),
            span(at(12, 14, 41), { scheme: null, code: null, error: 'timed out' }),
          ],
          stored: { spans: 4, weight: 4, capped: false },
          groups: {
            by: 'status',
            rows: [
              { scheme: 'grpc', code: 14, spans: 2, weight: 2 },
              { scheme: 'http', code: 503, spans: 1, weight: 1 },
              { scheme: null, code: null, spans: 1, weight: 1 },
            ],
            unattributed: null,
          },
        }),
      },
    })
    open({ series: chartSeries({ buckets: [{ start: iso(from), total: 1812, errors: 4, bad: 4, sli: 0.9978, burn_rate: 0.4, p99_ms: 900 }] }), from, to: from + Q })
    await screen.findByText('All 4 errors')
    expect(breakdownRows('By status')).toEqual(['gRPC 14 Unavailable 2', '503 Service Unavailable 1', 'No status code 1'])
    expect(requestLinks('The errors').map(row => row.textContent)).toEqual([
      '14:44:00 gRPC 14 1.2\u00a0s quote backend unavailable',
      '14:43:00 gRPC 14 1.2\u00a0s quote backend unavailable',
      '14:42:00 503 1.2\u00a0s Service Unavailable',
      '14:41:00 1.2\u00a0s timed out',
    ])
  })

  it('colours a row’s code as By status calls it: red unless By status calls it OK, so an error whose call said gRPC 0 is grey', async () => {
    // 15 Nov 00:15: GetQuote answered gRPC 0, and the span still failed after its reply. By status reads "gRPC 0 OK",
    // so the row's code isn't red; nor is a 200 on a failed span, which By status reads "200 OK"
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ figures: { ...breakdown().figures, total: 1812, errors: 4, bad: 4 } }),
        requests: requestPage({
          matched: 4,
          spans: [
            span(at(12, 14, 44), { scheme: 'grpc', code: 0, error: 'quote-cache: write-back failed after reply' }),
            span(at(12, 14, 43), { scheme: 'grpc', code: 13, error: 'internal error' }),
            span(at(12, 14, 42), { scheme: 'http', code: 500, error: 'Internal Server Error' }),
            span(at(12, 14, 41), { scheme: 'http', code: 200, error: 'receipt-store: write failed after reply' }),
          ],
          stored: { spans: 4, weight: 4, capped: false },
          groups: {
            by: 'status',
            rows: [
              { scheme: 'grpc', code: 0, spans: 1, weight: 1 },
              { scheme: 'grpc', code: 13, spans: 1, weight: 1 },
              { scheme: 'http', code: 500, spans: 1, weight: 1 },
              { scheme: 'http', code: 200, spans: 1, weight: 1 },
            ],
            unattributed: null,
          },
        }),
      },
    })
    open({ series: chartSeries({ buckets: [{ start: iso(from), total: 1812, errors: 4, bad: 4, sli: 0.9978, burn_rate: 0.4, p99_ms: 900 }] }), from, to: from + Q })
    await screen.findByText('All 4 errors')
    expect(breakdownRows('By status')).toEqual(['gRPC 0 OK 1', 'gRPC 13 Internal 1', '200 OK 1', '500 Internal Server Error 1'])
    const [grpcOk, grpcInternal, http500, http200] = requestLinks('The errors') as HTMLElement[]
    const code = (row: HTMLElement | undefined, text: string) => within(row as HTMLElement).getByText(text)
    // Grey and medium, as a request that didn't fail
    for (const shown of [code(grpcOk, 'gRPC 0'), code(http200, '200')]) {
      expect(shown).toHaveClass('font-medium', 'text-text-2')
      expect(shown).not.toHaveClass('text-bad-text')
    }
    // Red and bold
    for (const shown of [code(grpcInternal, 'gRPC 13'), code(http500, '500')]) {
      expect(shown).toHaveClass('font-semibold', 'text-bad-text')
      expect(shown).not.toHaveClass('text-text-2')
    }
  })
})

describe('the one reading of the chart again', () => {
  const from = at(12, 14, 30)
  const to = from + Q

  it('reads the chart once when a closed bucket’s figures differ from its bar, then drills the new read', async () => {
    serveDrill(api, {
      [from]: {
        breakdown: req =>
          ok(
            breakdown({
              as_of: req.query.get('as_of') as string,
              // Late spans: two more errors than the bar the chart drew
              figures: { total: 1814, errors: 404, bad: 404, sli: 0.777288, burn_rate: 44.53, p99_ms: 3020 },
            }),
          ),
      },
    })
    const { move } = open({ from, to })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    // The page hands the panel the chart read again: a new as_of, and the bar with the late spans
    const later = chartSeries({ as_of: iso(AS_OF + 30_000), to: iso(AS_OF + 30_000) })
    const bucket = later.buckets.find(b => Date.parse(b.start) === from)
    Object.assign(bucket ?? {}, { total: 1813, bad: 403 })
    move({ series: later, from, to })
    await waitFor(() => expect(api.callsTo('GET /api/slos/:id/breakdown').map(c => c.query.get('as_of'))).toEqual([iso(AS_OF), iso(AS_OF + 30_000)]))
    await screen.findByText('Showing 20 of 404 · newest first · each opens its trace')
    // Still a span off: the panel shows its own figures, which every section adds up to, and reads no more
    expect(refetchChart).toHaveBeenCalledTimes(1)
    expect(cells()[0]).toBe('Errors · 404 · of 1,814 requests')
    // What happened around the bucket doesn't count from the chart: it isn't read again with it
    expect(api.callsTo('GET /api/audit')).toHaveLength(3)
    expect(api.callsTo('GET /api/deployments')).toHaveLength(1)
    expect(api.callsTo('GET /api/slos/:id/correction-windows')).toHaveLength(1)
  })

  it('reads the chart once when the list counts a closed bucket apart from its figures, then drills the new read', async () => {
    // A span landed between the figures' read and the list's: the list's own count, which By status adds up to, is one more
    serveDrill(api, {
      [from]: {
        breakdown: req => ok(breakdown({ as_of: req.query.get('as_of') as string })),
        requests: req =>
          ok(
            requestPage({
              as_of: req.query.get('as_of') as string,
              matched: 403,
              stored: { spans: 403, weight: 403, capped: false },
              groups: {
                by: 'status',
                rows: [
                  { scheme: 'http', code: 502, spans: 292, weight: 292 },
                  { scheme: 'http', code: 504, spans: 88, weight: 88 },
                  { scheme: 'http', code: 500, spans: 23, weight: 23 },
                ],
                unattributed: null,
              },
            }),
          ),
      },
    })
    const { move } = open({ from, to })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    // The page hands the panel the chart read again, and the panel drills it
    const later = chartSeries({ as_of: iso(AS_OF + 30_000), to: iso(AS_OF + 30_000) })
    move({ series: later, from, to })
    await waitFor(() =>
      expect(api.callsTo('GET /api/slos/:id/bad-requests').map(c => c.query.get('as_of'))).toEqual([iso(AS_OF), iso(AS_OF + 30_000)]),
    )
    expect(api.callsTo('GET /api/slos/:id/breakdown').map(c => c.query.get('as_of'))).toEqual([iso(AS_OF), iso(AS_OF + 30_000)])
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    // Still apart: once a panel. A closed bucket's rows are never scaled, so they show as the scan found them
    expect(refetchChart).toHaveBeenCalledTimes(1)
    expect(breakdownRows('By status')).toEqual(['502 Bad Gateway 292', '504 Gateway Timeout 88', '500 Internal Server Error 23'])
  })

  it('a list that counts as the figures do reads the chart no more', async () => {
    serveDrill(api, { [from]: { requests: requestPage({ matched: 402.0000001 }) } })
    open({ from, to })
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    await act(async () => {})
    expect(refetchChart).not.toHaveBeenCalled()
  })

  it('reads the chart once when the SLO was edited after the chart loaded', async () => {
    serveDrill(api, { [from]: { breakdown: breakdown({ slo_updated_at: '2026-11-12T15:30:00Z' }) } })
    open({ from, to })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    expect(SLO_UPDATED).not.toBe('2026-11-12T15:30:00Z')
  })

  it('reads the chart once when the SLO was edited after the chart loaded, on the bucket still filling up too', async () => {
    vi.useFakeTimers({ now: AS_OF + 40_000, toFake: ['Date'] })
    const live = at(12, 16)
    const later = AS_OF + 30_000
    serveDrill(api, {
      [live]: {
        // Each read counts more of the bucket than its bar, as a bucket filling up does
        breakdown: req => {
          const total = req.query.get('as_of') === iso(later) ? 845 : 830
          return ok(
            breakdown({
              from: iso(live),
              to: req.query.get('as_of') as string,
              as_of: req.query.get('as_of') as string,
              in_progress: true,
              slo_updated_at: '2026-11-12T15:30:00Z',
              figures: { total, errors: 4, bad: 4, sli: 1 - 4 / total, burn_rate: 4 / total / 0.005, p99_ms: 300 },
              by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(live, 60, [1, 2, 1]) },
            }),
          )
        },
        // The list counts as the figures do, so they aren't read again for it
        requests: requestPage({
          from: iso(live),
          to: iso(AS_OF),
          matched: 4,
          spans: newestErrors(AS_OF, 4),
          stored: { spans: 4, weight: 4, capped: false },
          groups: { by: 'status', rows: [{ scheme: 'http', code: 502, spans: 4, weight: 4 }], unattributed: null },
        }),
      },
    })
    const { move } = open({ from: live, to: live + Q })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    // The page hands the panel the chart read again. Were it still to predate the edit, and with the bucket past
    // its bar, nothing reads the chart a second time
    move({ series: chartSeries({ as_of: iso(later), to: iso(later) }), from: live, to: live + Q })
    await waitFor(() => expect(cells()[0]).toBe('Errors · 4 · of 845 requests so\u00a0far'))
    expect(api.callsTo('GET /api/slos/:id/breakdown').map(c => c.query.get('as_of'))).toEqual([iso(AS_OF), iso(later)])
    await act(async () => {})
    expect(refetchChart).toHaveBeenCalledTimes(1)
  })

  it('reads the chart once for a bucket closed so lately that late spans still land in it', async () => {
    // Closed at 16:00, two minutes before the chart was read: late spans moving its figures are what this read is for
    const closed = at(12, 15, 45)
    const bar = chartSeries().buckets.find(b => Date.parse(b.start) === closed) as SloSeries['buckets'][number]
    serveDrill(api, {
      [closed]: {
        breakdown: breakdown({
          from: iso(closed),
          to: iso(closed + Q),
          settling: true,
          figures: { total: bar.total + 2, errors: bar.bad + 2, bad: bar.bad + 2, sli: 0.998, burn_rate: 0.4, p99_ms: 250 },
          by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(closed, 60, [bar.bad + 2, ...Array(14).fill(0)]) },
        }),
      },
    })
    open({ from: closed, to: closed + Q })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
  })

  it('reads the chart again when the server says its pin is out of date', async () => {
    serveDrill(api, { [from]: { breakdown: () => refused(422, 'the chart is out of date: load it again and drill from it') } })
    open({ from, to })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
  })

  it('an out-of-date pin reads the chart again even after late spans did, once for each chart read', async () => {
    const stale = () => refused(422, 'the chart is out of date: load it again and drill from it')
    serveDrill(api, {
      // Late spans: the bar the chart drew is two errors short
      [from]: { breakdown: req => ok(breakdown({ as_of: req.query.get('as_of') as string, figures: { ...breakdown().figures, errors: 404, bad: 404 } })) },
      [from - Q]: { breakdown: stale },
    })
    const { move } = open({ from, to })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    // The page hands over the chart read again; the panel is left open past the hour and moved
    const later = chartSeries({ as_of: iso(AS_OF + 30_000), to: iso(AS_OF + 30_000) })
    move({ series: later, from, to })
    move({ series: later, from: from - Q, to: from })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(2))
    // Try again on the same pin before the chart is in doesn't ask for it twice
    const failedLines = await within(panel()).findAllByRole('button', { name: 'Try again' })
    await userEvent.setup().click(failedLines[0] as HTMLElement)
    await waitFor(() => expect(api.callsTo('GET /api/slos/:id/breakdown').filter(c => c.query.get('as_of') === later.as_of)).toHaveLength(3))
    expect(refetchChart).toHaveBeenCalledTimes(2)
    // The chart read again: a pin that's fresh, read at once
    const fresh = chartSeries({ as_of: iso(AS_OF + 60_000), to: iso(AS_OF + 60_000) })
    serveDrill(api, { [from - Q]: { breakdown: breakdown({ from: iso(from - Q), figures: { total: 1790, errors: 118, bad: 118, sli: 0.934, burn_rate: 13.2, p99_ms: 900 } }) } })
    move({ series: fresh, from: from - Q, to: from })
    expect(await screen.findByText('All 118 errors')).toBeInTheDocument()
    expect(refetchChart).toHaveBeenCalledTimes(2)
  })

  it('an out-of-date pin on the request list reads the chart again too; one too costly doesn’t', async () => {
    serveDrill(api, { [from]: { requests: () => refused(422, 'the chart is out of date: load it again and drill from it') } })
    const { move } = open({ from, to })
    await waitFor(() => expect(refetchChart).toHaveBeenCalledTimes(1))
    refetchChart.mockReset()
    serveDrill(api, {
      [from - Q]: {
        // As the bar has it, so only the list's refusal could read the chart again
        breakdown: breakdown({ from: iso(from - Q), figures: { total: 1790, errors: 118, bad: 118, sli: 0.934, burn_rate: 13.2, p99_ms: 900 } }),
        requests: () => failed(422, 'The read is too costly: narrow it'),
      },
    })
    move({ from: from - Q, to: from })
    expect(await screen.findByText('Too many errors to list for this bucket. Zoom the page to it for shorter buckets.')).toBeInTheDocument()
    expect(refetchChart).not.toHaveBeenCalled()
  })
})

describe('what shows more: a shorter range after a drag, the page zoomed to one bucket', () => {
  /** 120 audit rows from `start` on, `gap` ms apart (a few seconds), oldest first: more than the list's 100. */
  const rowsFrom = (start: number, gap = 3000) =>
    Array.from({ length: 120 }, (_, i) =>
      auditRow(`r-${i}`, start + 5000 + i * gap, { action_type: 'note', action_label: 'Noted', description: `row ${i}`, input_data: { slo_id: paymentsSlo.id } }),
    )
  /** Shows more until the list stops at 100. */
  const showAll = async (user: ReturnType<typeof userEvent.setup>) => {
    const list = await findRegion('The errors')
    for (const shown of [40, 60, 80, 100]) {
      await user.click(await within(list).findByRole('button', { name: 'Show 20 more' }))
      await within(list).findByText(new RegExp(`^Showing ${shown} of`))
    }
    return list
  }
  // A drag over 14:15 to 15:00, three buckets
  const dragFrom = at(12, 14, 15)
  const dragTo = at(12, 15)
  const dragFigures = { total: 5407, errors: 897, bad: 897, sli: 0.834104, burn_rate: 33.1792, p99_ms: 3010 }

  it('after a drag: the approved lines, and the agents’ list, oldest first, shows what came after from a later start', async () => {
    const [from, to, figures] = [dragFrom, dragTo, dragFigures]
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ from: iso(from), to: iso(to), figures }),
        requests: req =>
          ok(
            requestPage({ from: iso(from), to: iso(to), matched: 897, limited_by: ['uncounted'], stored: { spans: null, weight: null, capped: false }, groups: null, spans: newestErrors(to, Number(req.query.get('limit'))) }),
            { has_more: true },
          ),
        // 10 s apart from 14:15:05: the first left out at 14:31:45, so a range from 14:30 lists it
        activity: auditPages(rowsFrom(from, 10_000)),
      },
    })
    const user = userEvent.setup()
    open({ from, to })
    expect(await within(await findRegion('By status')).findByText('Too many errors to sort by status for this range. Pick a shorter one.')).toBeInTheDocument()
    expect(
      await within(await findRegion('What the agents did')).findByText('The list stops at 100. A range that starts later shows what came after.'),
    ).toBeInTheDocument()
    const list = await showAll(user)
    expect(within(list).getByText('The list stops at 100. A shorter range shows others.')).toBeInTheDocument()
  })

  it('after a drag, the agents’ list ends after its first sentence where no bucket of the chart starts later by the first row left out', async () => {
    // 3 s apart from 14:15:05: the first left out at 14:20:05, before the next bucket on the chart starts at 14:30
    serveDrill(api, { [dragFrom]: { breakdown: breakdown({ from: iso(dragFrom), to: iso(dragTo), figures: dragFigures }), activity: auditPages(rowsFrom(dragFrom)) } })
    open({ from: dragFrom, to: dragTo })
    const agents = await findRegion('What the agents did')
    expect(await within(agents).findByText('The list stops at 100.')).toBeInTheDocument()
    expect(within(agents).getAllByRole('listitem')).toHaveLength(100)
  })

  it('after a drag, a list too costly says so in the approved line', async () => {
    serveDrill(api, {
      [dragFrom]: { breakdown: breakdown({ from: iso(dragFrom), to: iso(dragTo), figures: dragFigures }), requests: () => failed(422, 'The read is too costly: narrow it') },
    })
    open({ from: dragFrom, to: dragTo })
    expect(await within(await findRegion('The errors')).findByText('Too many errors to list for this range. Pick a shorter one.')).toBeInTheDocument()
    expect(within(region('By status')).getByText('Too many errors to sort by status for this range. Pick a shorter one.')).toBeInTheDocument()
  })

  it('on the shortest bucket, a minute, Zoom page to this gives none shorter: each line ends after its first sentence', async () => {
    const from = at(12, 14, 30)
    const to = from + MIN
    const series = chartSeries({ step_seconds: 60 })
    const figures = { total: 1812, errors: 402, bad: 402, sli: 0.778146, burn_rate: 44.3709, p99_ms: 3020.11 }
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ to: iso(to), figures, by_time: { bar_seconds: 60, anchored: 'epoch', bars: [] } }),
        requests: req =>
          ok(
            requestPage({ to: iso(to), limited_by: ['uncounted'], stored: { spans: null, weight: null, capped: false }, groups: null, spans: newestErrors(to, Number(req.query.get('limit'))) }),
            { has_more: true },
          ),
        activity: auditPages(rowsFrom(from)),
      },
    })
    const user = userEvent.setup()
    open({ series, from, to })
    expect(await within(await findRegion('By status')).findByText('Too many errors to sort by status for this bucket.')).toBeInTheDocument()
    // Not about the bucket's length: the next bucket starts later, whatever its length (at 14:31, before the first row
    // left out at 14:35:05)
    expect(await within(await findRegion('What the agents did')).findByText('The list stops at 100. The next bucket shows what came after.')).toBeInTheDocument()
    const list = await showAll(user)
    expect(within(list).getByText('The list stops at 100.')).toBeInTheDocument()
  })

  it('an hour starting more than 7 days back reads in hours: Zoom page to this gives none shorter there either', async () => {
    // 4 Nov 10:00 on an hourly chart read at 12 Nov 16:02: the page zoomed to it reads from there in whole hours
    const from = at(4, 10)
    const to = from + HOUR
    const figures = { total: 7200, errors: 402, bad: 402, sli: 0.944167, burn_rate: 11.17, p99_ms: 900 }
    const series = chartSeries({ from: iso(at(4, 0)), step_seconds: 3600, resolution_seconds: 3600, buckets: [{ start: iso(from), ...figures }] })
    serveDrill(api, { [from]: { breakdown: breakdown({ from: iso(from), to: iso(to), figures, by_time: { bar_seconds: 900, anchored: 'epoch', bars: [] } }), requests: () => failed(422, 'The read is too costly: narrow it') } })
    open({ series, from, to })
    expect(await within(await findRegion('The errors')).findByText('Too many errors to list for this bucket.')).toBeInTheDocument()
    expect(within(region('By status')).getByText('Too many errors to sort by status for this bucket.')).toBeInTheDocument()
  })
})

describe('moving the panel', () => {
  it('reads the rollups at once, and the stored traces only once the selection holds still', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, {
      [from]: {},
      [from - Q]: { breakdown: breakdown({ from: iso(from - Q), figures: { total: 1790, errors: 118, bad: 118, sli: 0.934, burn_rate: 13.2, p99_ms: 900 } }) },
      [from - 2 * Q]: {
        breakdown: breakdown({ from: iso(from - 2 * Q), figures: { total: 1800, errors: 2, bad: 2, sli: 0.9989, burn_rate: 0.22, p99_ms: 300 } }),
        requests: requestPage({ matched: 2, spans: newestErrors(from - Q, 2) }),
      },
    })
    const { move } = open({ from, to: from + Q })
    // The first open reads everything at once
    await screen.findByText('Showing 20 of 402 · newest first · each opens its trace')
    const lists = () => api.callsTo('GET /api/slos/:id/bad-requests').map(c => Date.parse(c.query.get('from') as string))
    expect(lists()).toEqual([from])

    // Earlier, Earlier, quickly: each bucket's figures go out at once, its list only after the last move
    move({ from: from - Q, to: from })
    move({ from: from - 2 * Q, to: from - Q })
    await waitFor(() =>
      expect(api.callsTo('GET /api/slos/:id/breakdown').map(c => Date.parse(c.query.get('from') as string))).toEqual([from, from - Q, from - 2 * Q]),
    )
    expect(lists()).toEqual([from])
    // Meanwhile the list waits in its place, never showing another bucket's rows
    expect(within(region('The errors')).queryAllByRole('link')).toEqual([])
    await waitFor(() => expect(lists()).toEqual([from, from - 2 * Q]))
    await screen.findByText('Showing 2 of 2 · newest first · each opens its trace')
  })

  it('a bucket still filling up counts its figures from the stored traces too: they wait as the list does', async () => {
    const closed = at(12, 15, 45)
    const live = at(12, 16)
    serveDrill(api, {
      [closed]: { breakdown: breakdown({ from: iso(closed), to: iso(live), figures: { total: 1800, errors: 3, bad: 3, sli: 0.998333, burn_rate: 0.3333, p99_ms: 250 } }) },
      [live]: {
        breakdown: breakdown({
          from: iso(live),
          to: iso(AS_OF),
          in_progress: true,
          figures: { total: 830, errors: 4, bad: 4, sli: 0.995181, burn_rate: 0.9639, p99_ms: 300 },
          by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(live, 60, [1, 2, 1]) },
        }),
        requests: requestPage({ from: iso(live), to: iso(AS_OF), matched: 4, spans: newestErrors(AS_OF, 4) }),
      },
    })
    const { move } = open({ from: closed, to: live })
    await screen.findByText('All 3 errors')
    const figures = () => api.callsTo('GET /api/slos/:id/breakdown').map(c => Date.parse(c.query.get('from') as string))
    expect(figures()).toEqual([closed])

    // Later, then back, quickly: the bucket still filling up never reads its figures
    move({ from: live, to: live + Q })
    move({ from: closed, to: live })
    await act(() => new Promise(resolve => setTimeout(resolve, 2 * RAW_READ_WAIT_MS)))
    expect(figures()).toEqual([closed])

    // Held still on it, they go out with its list
    move({ from: live, to: live + Q })
    await waitFor(() => expect(cells()[0]).toBe('Errors · 4 · of 830 requests so\u00a0far'))
    expect(figures()).toEqual([closed, live])
  })
})

/** The design tokens' colours, light and dark, as tokens.css gives them. */
function themeTokens(selector: string): Record<string, string> {
  const start = tokensCss.indexOf(`${selector} {`)
  const body = tokensCss.slice(start, tokensCss.indexOf('\n}', start))
  return Object.fromEntries([...body.matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6});/g)].map(m => [m[1] as string, m[2] as string]))
}
const LIGHT = themeTokens(':root')
const DARK = { ...LIGHT, ...themeTokens('.dark') }
const channels = (hex: string) => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16))
const luminance = (rgb: number[]) =>
  rgb
    .map(v => v / 255)
    .map(v => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    .reduce((sum, v, i) => sum + v * ([0.2126, 0.7152, 0.0722][i] as number), 0)
const contrast = (a: number[], b: number[]) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number]
  return (hi + 0.05) / (lo + 0.05)
}
/** A class's opacity: Tailwind's step ("opacity-80") or an arbitrary one ("opacity-[.55]"); 1 without. */
function opacityOf(el: Element): number {
  const cls = Array.from(el.classList).find(c => c.startsWith('opacity-'))
  if (!cls) return 1
  const arbitrary = /^opacity-\[(.+)\]$/.exec(cls)
  return arbitrary ? Number(arbitrary[1]) : Number(cls.slice('opacity-'.length)) / 100
}
/** The token an element's background takes ("bg-surface-2" is surface-2), from itself or the nearest element that sets one. */
function backgroundOf(el: Element | null): string {
  for (let at = el; at; at = at.parentElement) {
    const cls = Array.from(at.classList).find(c => /^bg-(surface(-2)?|text-3)$/.test(c))
    if (cls) return cls.slice('bg-'.length)
  }
  throw new Error('no background')
}
/** A bar as it's drawn in a theme: its colour at its opacity over what it sits on, and its contrast against that. */
function barContrast(bar: Element, tokens: Record<string, string>): number {
  const under = channels(tokens[backgroundOf(bar.parentElement)] as string)
  const fill = channels(tokens[backgroundOf(bar)] as string)
  const a = opacityOf(bar)
  return contrast(
    fill.map((f, i) => Math.round(a * f + (1 - a) * (under[i] as number))),
    under,
  )
}

describe('the bars, against what they sit on', () => {
  const from = at(12, 14, 30)

  it.each([['light', LIGHT], ['dark', DARK]] as const)('By time’s bars and a breakdown’s found rows reach 3:1 in %s; a rest row’s stay lighter', async (_theme, tokens) => {
    serveDrill(api, {
      [from]: {
        requests: requestPage({
          limited_by: ['not_kept'],
          stored: { spans: 397, weight: 397, capped: false },
          groups: {
            by: 'status',
            rows: [
              { scheme: 'http', code: 502, spans: 290, weight: 290 },
              { scheme: 'http', code: 504, spans: 107, weight: 107 },
            ],
            unattributed: { weight: 5, reason: 'not_kept' },
          },
        }),
      },
    })
    open({ from, to: from + Q })
    await screen.findByText('No trace kept')
    // By time's bars sit on the panel itself
    const minutes = Array.from(panel().querySelectorAll('[data-bar]'))
    expect(minutes).toHaveLength(15)
    for (const bar of minutes) {
      expect(backgroundOf(bar.parentElement)).toBe('surface')
      expect(barContrast(bar, tokens)).toBeGreaterThanOrEqual(3)
    }
    // By status's bars sit on their track; the rest row's is lighter than the rows found
    const [found502, found504, rest] = within(region('By status'))
      .getAllByRole('listitem')
      .map(li => li.querySelector('i') as HTMLElement)
    for (const bar of [found502, found504]) {
      expect(backgroundOf(bar?.parentElement ?? null)).toBe('surface-2')
      expect(barContrast(bar as HTMLElement, tokens)).toBeGreaterThanOrEqual(3)
    }
    expect(barContrast(rest as HTMLElement, tokens)).toBeLessThan(barContrast(found502 as HTMLElement, tokens))
  })

  it('draws nothing for a minute with no requests, a gap in its place; one with requests and no errors keeps its zero dash', async () => {
    // 14:32 and 14:33 had no requests; 14:40 had requests and no errors
    const gaps = [2, 3]
    const counts = OUTAGE_MINUTES.map((n, i) => (gaps.includes(i) || i === 10 ? 0 : n))
    const minutes = bars(from, 60, counts).map((bar, i) => (gaps.includes(i) ? { ...bar, total: 0, sli: null, burn_rate: null, p99_ms: null } : bar))
    serveDrill(api, { [from]: { breakdown: breakdown({ by_time: { bar_seconds: 60, anchored: 'epoch', bars: minutes } }) } })
    open({ from, to: from + Q })
    await screen.findByText('most at 14:37: 30 errors')
    const drawn = Array.from(panel().querySelectorAll<HTMLElement>('[data-bar]'))
    // Every minute keeps its place; the two gaps are drawn in no colour at all
    expect(drawn).toHaveLength(15)
    expect(drawn.map(bar => bar.hasAttribute('data-gap'))).toEqual(counts.map((_, i) => gaps.includes(i)))
    for (const i of gaps) {
      expect(Array.from(drawn[i]!.classList).filter(c => c.startsWith('bg-') || c.startsWith('opacity-'))).toEqual([])
      expect(drawn[i]!.style.flexGrow).toBe('1')
    }
    // 14:40 is the zero dash, the others bars
    expect(drawn[10]).toHaveClass('bg-nodata')
    expect(drawn[0]).toHaveClass('bg-text-3')
    // The strip is for the eye: what reads out is By minute, the busiest minute and the ends, true with or without gaps
    expect(drawn[0]!.parentElement).toHaveAttribute('aria-hidden', 'true')
    expect(screen.getByText('By minute')).toBeInTheDocument()
  })

  // Forced colours draw a background in the panel's own colour, so the bars
  // would vanish. There, a bar with errors takes CanvasText and a zero dash GrayText, By status's bars CanvasText and its
  // rest GrayText at full opacity, as the zero dash; a gap stays empty. In normal colours nothing changes
  it('forced colours: By time’s bars CanvasText, its zero dashes GrayText, its gaps nothing; By status’s bars CanvasText, its rest GrayText at full opacity', async () => {
    const gaps = [2, 3]
    const counts = OUTAGE_MINUTES.map((n, i) => (gaps.includes(i) || i === 10 ? 0 : n))
    const minutes = bars(from, 60, counts).map((bar, i) => (gaps.includes(i) ? { ...bar, total: 0, sli: null, burn_rate: null, p99_ms: null } : bar))
    serveDrill(api, {
      [from]: {
        breakdown: breakdown({ by_time: { bar_seconds: 60, anchored: 'epoch', bars: minutes } }),
        requests: requestPage({
          limited_by: ['not_kept'],
          stored: { spans: 397, weight: 397, capped: false },
          groups: {
            by: 'status',
            rows: [
              { scheme: 'http', code: 502, spans: 290, weight: 290 },
              { scheme: 'http', code: 504, spans: 107, weight: 107 },
            ],
            unattributed: { weight: 5, reason: 'not_kept' },
          },
        }),
      },
    })
    open({ from, to: from + Q })
    await screen.findByText('most at 14:37: 30 errors')
    await screen.findByText('No trace kept')
    const forced = (el: Element) => Array.from(el.classList).filter(c => c.startsWith('forced-colors:'))
    const drawn = Array.from(panel().querySelectorAll<HTMLElement>('[data-bar]'))
    expect(drawn).toHaveLength(15)
    drawn.forEach((bar, i) => {
      if (gaps.includes(i)) expect(forced(bar)).toEqual([])
      else if (i === 10) {
        expect(forced(bar)).toEqual(['forced-colors:bg-[GrayText]'])
        expect(bar).toHaveClass('bg-nodata')
      } else {
        expect(forced(bar)).toEqual(['forced-colors:bg-[CanvasText]'])
        expect(bar).toHaveClass('bg-text-3', 'opacity-80')
      }
    })
    // By status: the rows found CanvasText, the rest GrayText at full opacity, each its normal colour and opacity as before
    const [found502, found504, rest] = within(region('By status'))
      .getAllByRole('listitem')
      .map(li => li.querySelector('i') as HTMLElement)
    for (const bar of [found502, found504]) {
      expect(forced(bar as HTMLElement)).toEqual(['forced-colors:bg-[CanvasText]'])
      expect(bar).toHaveClass('block', 'h-full', 'bg-text-3', 'opacity-80')
    }
    expect(forced(rest as HTMLElement)).toEqual(['forced-colors:bg-[GrayText]', 'forced-colors:opacity-100'])
    expect(rest).toHaveClass('block', 'h-full', 'bg-text-3', 'opacity-30')
    // Their tracks are as before
    expect(found502?.parentElement).toHaveClass('bg-surface-2')
    expect(forced(found502?.parentElement as HTMLElement)).toEqual([])
  })
})

describe('the phone: a sheet from the bottom', () => {
  it('holds the same sections, scrolling, with the footer below them', async () => {
    const from = at(12, 14, 30)
    serveDrill(api, { [from]: { activity: OUTAGE_ACTIVITY, deploys: [OUTAGE_DEPLOY], hasMore: true } })
    open({ from, to: from + Q, docked: false })
    const sheet = await screen.findByRole('dialog', { name: 'Errors, 12\u00a0Nov\u00a014:30 – 14:45' })
    await within(sheet).findByText('Showing 20 of 402 · newest first · each opens its trace')
    expect(within(sheet).getAllByRole('heading', { level: 3 }).map(h => h.textContent)).toEqual(['What the agents did', 'What changed', 'By status', 'The errors'])
    const traces = within(sheet).getByRole('link', { name: 'Open in Traces' })
    const zoom = within(sheet).getByRole('button', { name: 'Zoom page to this' })
    const list = region('The errors', sheet)
    // The sections scroll; the footer comes after them, outside the scrolling part
    const body = list.closest('.overflow-y-auto') as HTMLElement
    expect(body).not.toBeNull()
    expect(body.contains(traces)).toBe(false)
    expect(body.compareDocumentPosition(zoom) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })
})

// Kept beside the cases above so a change to the shapes shows here first
describe('the fixtures', () => {
  it('add up as the API promises', () => {
    expect(OUTAGE_MINUTES.reduce((a, b) => a + b, 0)).toBe(402)
    const rows = requestPage().groups?.rows ?? []
    expect(rows.reduce((a, r) => a + r.weight, 0)).toBe(402)
    expect(MIN * 15).toBe(Q)
  })
})

/**
 * One rule for every end: a date on its own names a whole day, so a range's last end is its last day; an end with a
 * time names that instant. In the panel: whole local days head it by their days whatever the chart's buckets, in its
 * heading, its name and its live region, and By time's strip under bars of days ends on its last day; ends with times
 * stay as they are. The series' steps are UTC's, read in each zone.
 */
describe('every end by one rule', () => {
  const figures = { total: 600_000, errors: 3000, bad: 3000, sli: 0.995, burn_rate: 1, p99_ms: 900 }
  /** A chart of `step` seconds from 14 Aug, read long after its last bucket, so nothing is still filling up. */
  const chartOf = (step: number) =>
    chartSeries({ from: iso(Date.UTC(2026, 7, 14)), step_seconds: step, resolution_seconds: Math.min(step, 3600), as_of: iso(Date.UTC(2026, 11, 1)), buckets: [] })
  /** Opens the panel on `start`, moves it to [from, to), and gives its heading, its name and its live region. */
  const headed = (step: number, start: [number, number], [from, to]: [number, number]) => {
    const { move } = open({ series: chartOf(step), from: start[0], to: start[1] })
    move({ series: chartOf(step), from, to })
    return [panelHeading(), panel().getAttribute('aria-label'), panel().querySelector('[aria-live]')?.textContent]
  }
  /** By time over [from, to) in bars of `width` seconds from `from`, the busiest the one `top` starts. */
  const byTime = (from: number, to: number, width: number, top: number) => {
    const counts = Array<number>(Math.ceil((to - from) / (width * 1000))).fill(60)
    counts[Math.floor((top - from) / (width * 1000))] = 1146
    const anchored: 'epoch' | 'from' = width === 172_800 ? 'from' : 'epoch'
    return { breakdown: breakdown({ from: iso(from), to: iso(to), figures, by_time: { bar_seconds: width, anchored, bars: bars(from, width, counts) } }) }
  }

  describe('in UTC', () => {
    inZone('UTC')

    it('heads 11 Nov 00:00 to 13 Nov 00:00 of the 7-day chart’s hours by its two days', () => {
      expect(headed(3600, [Date.UTC(2026, 10, 11, 6), Date.UTC(2026, 10, 13, 6)], [Date.UTC(2026, 10, 11), Date.UTC(2026, 10, 13)])).toEqual([
        '11 – 12\u00a0Nov ·\u00a02\u00a0days',
        'Errors, 11 – 12\u00a0Nov',
        expect.stringMatching(/^11 – 12\u00a0Nov ·\u00a02\u00a0days/),
      ])
    })

    it('ends By time’s strip under bars of days on its last day: the 90-day range, and 16 days of it', async () => {
      const from = Date.UTC(2026, 7, 14)
      const days16 = Date.UTC(2026, 9, 27)
      const to = Date.UTC(2026, 10, 12)
      serveDrill(api, { [from]: byTime(from, to, 172_800, Date.UTC(2026, 10, 2)), [days16]: byTime(days16, to, 86_400, Date.UTC(2026, 10, 6)) })
      const { move } = open({ series: chartOf(86_400), from, to })
      expect(await busiestLine()).toBe('most on 2 – 3\u00a0Nov: 1,146 errors')
      expect(stripEnds()).toEqual(['14\u00a0Aug', '11\u00a0Nov'])
      expect(panelHeading()).toBe('14\u00a0Aug – 11\u00a0Nov ·\u00a090\u00a0days')
      move({ series: chartOf(86_400), from: days16, to })
      expect(await within(panel()).findByText('most on 6 Nov: 1,146 errors')).toBeInTheDocument()
      expect(stripEnds()).toEqual(['27\u00a0Oct', '11\u00a0Nov'])
      expect(panelHeading()).toBe('27\u00a0Oct – 11\u00a0Nov ·\u00a016\u00a0days')
    })

    it('keeps the strip’s times under bars under a day: a day By hour, from midnight to midnight', async () => {
      const day = Date.UTC(2026, 10, 6)
      serveDrill(api, { [day]: byTime(day, day + DAY, 3600, day + 14 * HOUR) })
      open({ series: chartOf(86_400), from: day, to: day + DAY })
      expect(await busiestLine()).toBe('most at 14:00: 1,146 errors')
      expect(stripEnds()).toEqual(['00:00', '00:00'])
    })
  })

  describe('in Europe/London', () => {
    inZone('Europe/London')

    it('heads 24 Oct 00:00 to 26 Oct 00:00, across the end of summer time, by its two days and its 49 hours', () => {
      // UTC's days there first: from 01:00 in summer time to midnight in winter time, by their times
      const { move } = open({ series: chartOf(3600), from: Date.UTC(2026, 9, 24), to: Date.UTC(2026, 9, 26) })
      expect(panelHeading()).toBe('24\u00a0Oct\u00a001:00 – 26\u00a0Oct\u00a000:00 ·\u00a02\u00a0days')
      move({ series: chartOf(3600), from: Date.UTC(2026, 9, 23, 23), to: Date.UTC(2026, 9, 26) })
      expect(panelHeading()).toBe('24 – 25\u00a0Oct ·\u00a049\u00a0h')
      expect(panel().getAttribute('aria-label')).toBe('Errors, 24 – 25\u00a0Oct')
      expect(panel().querySelector('[aria-live]')?.textContent).toMatch(/^24 – 25\u00a0Oct ·\u00a049\u00a0h/)
    })

    it('in winter, ends the strip under bars of days on its last day: 27 Oct to 11 Nov', async () => {
      const from = Date.UTC(2026, 9, 27)
      const to = Date.UTC(2026, 10, 12)
      serveDrill(api, { [from]: byTime(from, to, 86_400, Date.UTC(2026, 10, 6)) })
      open({ series: chartOf(86_400), from, to })
      expect(await busiestLine()).toBe('most on 6\u00a0Nov: 1,146 errors')
      expect(stripEnds()).toEqual(['27\u00a0Oct', '11\u00a0Nov'])
      expect(panelHeading()).toBe('27\u00a0Oct – 11\u00a0Nov ·\u00a016\u00a0days')
    })
  })

  describe('in Asia/Kolkata', () => {
    inZone('Asia/Kolkata')

    it('heads a day of quarter hours from its own midnight by its date', () => {
      expect(headed(900, [Date.UTC(2026, 10, 11), Date.UTC(2026, 10, 12)], [Date.UTC(2026, 10, 10, 18, 30), Date.UTC(2026, 10, 11, 18, 30)])).toEqual([
        '11\u00a0Nov ·\u00a024\u00a0h',
        'Errors, 11\u00a0Nov',
        expect.stringMatching(/^11\u00a0Nov ·\u00a024\u00a0h/),
      ])
    })

    it('keeps the strip’s times where the bars run from 05:30: UTC’s day By hour', async () => {
      const day = Date.UTC(2026, 10, 6)
      serveDrill(api, { [day]: byTime(day, day + DAY, 3600, day + 14 * HOUR) })
      open({ series: chartOf(86_400), from: day, to: day + DAY })
      expect(await busiestLine()).toBe('most at 6\u00a0Nov\u00a019:30: 1,146 errors')
      expect(stripEnds()).toEqual(['6\u00a0Nov\u00a005:30', '7\u00a0Nov\u00a005:30'])
    })
  })

  describe('in America/St_Johns', () => {
    inZone('America/St_Johns')

    it('heads its 1 Nov of quarter hours, 25 hours as summer time ends, by its date', () => {
      expect(headed(900, [Date.UTC(2026, 10, 1), Date.UTC(2026, 10, 2)], [Date.UTC(2026, 10, 1, 2, 30), Date.UTC(2026, 10, 2, 3, 30)])).toEqual([
        '1\u00a0Nov ·\u00a025\u00a0h',
        'Errors, 1\u00a0Nov',
        expect.stringMatching(/^1\u00a0Nov ·\u00a025\u00a0h/),
      ])
    })

    it('keeps the times of 20 days of the 30-day chart’s 6 hours across the change', () => {
      open({ series: chartOf(21_600), from: Date.UTC(2026, 9, 20, 6), to: Date.UTC(2026, 10, 9, 6) })
      expect(panelHeading()).toBe('20\u00a0Oct\u00a003:30 – 9\u00a0Nov\u00a002:30 ·\u00a020\u00a0days')
    })
  })

  describe('in America/New_York', () => {
    inZone('America/New_York')

    it('heads 31 Oct 00:00 to 2 Nov 00:00 of hours, across the end of summer time, by its two days and its 49 hours', () => {
      expect(headed(3600, [Date.UTC(2026, 9, 31), Date.UTC(2026, 10, 2)], [Date.UTC(2026, 9, 31, 4), Date.UTC(2026, 10, 2, 5)])).toEqual([
        '31\u00a0Oct – 1\u00a0Nov ·\u00a049\u00a0h',
        'Errors, 31\u00a0Oct – 1\u00a0Nov',
        expect.stringMatching(/^31\u00a0Oct – 1\u00a0Nov ·\u00a049\u00a0h/),
      ])
    })
  })
})

/**
 * One helper for every span with times: an end on a later local date than its start carries its date, and an end
 * exactly at midnight keeps the short form, "18:00 – 00:00". A bucket under a day picked, in the panel's
 * heading, its name and its live region; and a correction's end in What changed.
 */
describe('a bucket past local midnight, by one helper', () => {
  /** A chart of `step` seconds read long after its last bucket, and the panel moved onto one of them. */
  const picked = (step: number, from: number) => {
    const series = chartSeries({ from: iso(Date.UTC(2026, 10, 5)), step_seconds: step, resolution_seconds: 60, as_of: iso(Date.UTC(2026, 11, 1)), buckets: [] })
    const { move } = open({ series, from: from - step * 1000, to: from })
    move({ series, from, to: from + step * 1000 })
    return [panelHeading(), panel().getAttribute('aria-label'), panel().querySelector('[aria-live]')?.textContent]
  }

  describe('in Asia/Kolkata', () => {
    inZone('Asia/Kolkata')

    it('heads the hour from 23:30 with its end’s date', () => {
      expect(picked(3600, Date.UTC(2026, 10, 12, 18))).toEqual([
        '12\u00a0Nov\u00a023:30 – 13\u00a0Nov\u00a000:30',
        'Errors, 12\u00a0Nov\u00a023:30 – 13\u00a0Nov\u00a000:30',
        expect.stringMatching(/^12\u00a0Nov\u00a023:30 – 13\u00a0Nov\u00a000:30/),
      ])
    })

    it('heads the quarter hour to midnight in the short form', () => {
      expect(picked(900, Date.UTC(2026, 10, 12, 18, 15))).toEqual([
        '12\u00a0Nov\u00a023:45 – 00:00',
        'Errors, 12\u00a0Nov\u00a023:45 – 00:00',
        expect.stringMatching(/^12\u00a0Nov\u00a023:45 – 00:00/),
      ])
    })
  })

  describe('in UTC', () => {
    inZone('UTC')

    it('keeps the short form for the 6 hours to midnight, as the header of a range to it', () => {
      expect(picked(21_600, Date.UTC(2026, 10, 12, 18))).toEqual([
        '12\u00a0Nov\u00a018:00 – 00:00',
        'Errors, 12\u00a0Nov\u00a018:00 – 00:00',
        expect.stringMatching(/^12\u00a0Nov\u00a018:00 – 00:00/),
      ])
    })
  })

  /**
   * A section's span names the date at both ends when it is 24 h or more by the clock, or covers a whole local day, never
   * "00:00 to 00:00": London's day bucket of 25
   * Oct, whose hour before starts at local midnight, 25 hours before its end at the next; and a range of hours from 01:00
   * to midnight, whose hour before makes 24 h, a whole local day, in UTC and Kolkata. The agents line was dated already. A
   * range from 02:00 keeps the short form: its span is 23 h by the clock and under a whole local day
   */
  describe('a span of 24 h or more by the clock, or covering a whole local day, in What changed', () => {
    const chart = (step: number) =>
      chartSeries({ from: iso(Date.UTC(2026, 9, 1)), step_seconds: step, resolution_seconds: Math.min(step, 3600), as_of: iso(Date.UTC(2026, 11, 1)), buckets: [] })
    /** The agents line, What changed's line and its line on deploys, over [from, to) of a chart of `step` seconds. */
    const spans = async (step: number, from: number, to: number) => {
      serveDrill(api, { [from]: { breakdown: breakdown({ from: iso(from), to: iso(to) }) } })
      open({ series: chart(step), from, to })
      const changes = await findRegion('What changed')
      const deploys = await within(changes).findByText(/^No deploys /)
      await findRegion('What the agents did')
      return [describedAs('What the agents did'), describedAs('What changed'), deploys.textContent]
    }

    describe('in Europe/London', () => {
      inZone('Europe/London')

      it('dates both ends of the day bucket of 25 Oct’s hour before and the bucket, local midnight to local midnight across the end of summer time', async () => {
        expect(await spans(86_400, Date.UTC(2026, 9, 25), Date.UTC(2026, 9, 26))).toEqual([
          '25\u00a0Oct\u00a001:00 to 26\u00a0Oct\u00a001:00 · this bucket and the hour after',
          '25\u00a0Oct\u00a000:00 to 26\u00a0Oct\u00a000:00 · the hour before and this bucket',
          'No deploys from 25\u00a0Oct\u00a000:00 to 26\u00a0Oct\u00a000:00.',
        ])
      })

      // A bucket of 24 h that ends at local midnight but isn't a whole local day
      // (25 Oct is 25 h there), is headed by both its dates, as its sections date it, never "25 Oct 01:00 \u2013 00:00"
      it('heads the day bucket of 25 Oct by both its dates and times: 24 h ending at local midnight', async () => {
        await spans(86_400, Date.UTC(2026, 9, 25), Date.UTC(2026, 9, 26))
        expect(panelHeading()).toBe('25\u00a0Oct\u00a001:00 \u2013 26\u00a0Oct\u00a000:00 \u00b7\u00a024\u00a0h')
        expect(panel().getAttribute('aria-label')).toBe('Errors, 25\u00a0Oct\u00a001:00 \u2013 26\u00a0Oct\u00a000:00')
      })
    })

    describe('in UTC', () => {
      inZone('UTC')

      it('dates both ends of a range from 01:00 to midnight with its hour before, 24 h and a whole local day; from 02:00, neither, keeps the short form', async () => {
        expect(await spans(3600, Date.UTC(2026, 10, 12, 1), Date.UTC(2026, 10, 13))).toEqual([
          '12\u00a0Nov\u00a001:00 to 13\u00a0Nov\u00a001:00 · this range and the hour after',
          '12\u00a0Nov\u00a000:00 to 13\u00a0Nov\u00a000:00 · the hour before and this range',
          'No deploys from 12\u00a0Nov\u00a000:00 to 13\u00a0Nov\u00a000:00.',
        ])
      })

      it('keeps the short form for a range from 02:00 to midnight, its hour before 23 h by the clock and under a whole local day', async () => {
        expect((await spans(3600, Date.UTC(2026, 10, 12, 2), Date.UTC(2026, 10, 13))).slice(1)).toEqual([
          '01:00 to 00:00 · the hour before and this range',
          'No deploys from 01:00 to 00:00.',
        ])
      })
    })

    describe('in Asia/Kolkata', () => {
      inZone('Asia/Kolkata')

      it('dates both ends of a range from 01:00 to midnight with its hour before', async () => {
        expect(await spans(3600, Date.UTC(2026, 10, 11, 19, 30), Date.UTC(2026, 10, 12, 18, 30))).toEqual([
          '12\u00a0Nov\u00a001:00 to 13\u00a0Nov\u00a001:00 · this range and the hour after',
          '12\u00a0Nov\u00a000:00 to 13\u00a0Nov\u00a000:00 · the hour before and this range',
          'No deploys from 12\u00a0Nov\u00a000:00 to 13\u00a0Nov\u00a000:00.',
        ])
      })
    })
  })

  /**
   * A correction in What changed is a span too: its row's time is its start, and the end after "until" is dated
   * against that start, not against the selection's day. Built from the reader's own days, in whatever zone the tests
   * run: no clocks change between 10 and 13 Nov in the zones the gates use.
   */
  describe('a correction’s end in What changed', () => {
    /** What changed over [from, to) with corrections over these spans: its line on deploys, then its rows. */
    const changedWith = async (from: number, to: number, ...spans: [number, number][]) => {
      const corrections = spans.map(([start, end], i) => ({ ...OUTAGE_CORRECTION, id: `cw-${i + 1}`, start: iso(start), end: iso(end) }))
      serveDrill(api, { [from]: { breakdown: breakdown(), corrections } })
      open({ series: chartSeries({ to: iso(at(14, 0)), as_of: iso(at(14, 0)) }), from, to })
      const changes = await findRegion('What changed')
      await within(changes).findByRole('list')
      return [within(changes).getByText(/^No deploys /).textContent, ...timedRows('What changed')]
    }
    const until = (to: string) => `Correction until ${to}: payment-gateway outage. Left out of the budget and burn\u2011rate alerts.`

    it('dates an end on a later day than its own start, and leaves one on its start’s day without', async () => {
      expect(await changedWith(at(12, 0), at(12, 0, 15), [at(11, 10), at(11, 23, 30)], [at(11, 23, 30), at(12, 0, 30)])).toEqual([
        'No deploys from 11\u00a0Nov\u00a023:00 to 12\u00a0Nov\u00a000:15.',
        `11\u00a0Nov\u00a010:00 | ${until('23:30')}`,
        `11\u00a0Nov\u00a023:30 | ${until('12\u00a0Nov\u00a000:30')}`,
      ])
    })

    it('dates an end two days after its start, on the selection’s own day', async () => {
      expect(await changedWith(at(12, 22), at(12, 22, 15), [at(10, 8), at(12, 23, 30)])).toEqual([
        'No deploys from 21:00 to 22:15.',
        `10\u00a0Nov\u00a008:00 | ${until('12\u00a0Nov\u00a023:30')}`,
      ])
    })

    it('gives an end exactly at midnight in the short form, as the section’s own line does', async () => {
      expect(await changedWith(at(12, 23), at(13, 0), [at(12, 22, 30), at(13, 0)])).toEqual([
        'No deploys from 22:00 to 00:00.',
        `22:30 | ${until('00:00')}`,
      ])
    })
  })
})

// On a bucket still filling up, the figures and the list read the same window at the
// same as_of, a moment apart, and a span stored in between made the list count more than the figures: "Showing 7 of 6".
// A list that counts more reads the figures again, once a list read, at the same pin, never the chart. Until
// they're in, the list keeps its loading state, so "Showing X of N" is never drawn with X above N, not for one commit;
// the figures change in place, with no placeholder, and focus stays where it was. If that read fails, the list's
// rows show under the panel's failed line, with Try again, and no count. A closed bucket keeps its own path (the one
// reading of the chart again, above)
describe('a bucket still filling up whose list counts more than its figures', () => {
  const live = at(12, 16)
  const figuresOf = (bad: number) =>
    breakdown({
      from: iso(live),
      to: iso(AS_OF),
      in_progress: true,
      figures: { total: 830, errors: bad, bad, sli: 1 - bad / 830, burn_rate: bad / 830 / 0.005, p99_ms: 300 },
      by_time: { bar_seconds: 60, anchored: 'epoch', bars: bars(live, 60, [bad, 0, 0]) },
    })
  const listOf = (matched: number, rows = matched, hasMore = false) =>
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
  /** The figures' reads answered in turn, the last answer again after; one can be given later. */
  const inTurn =
    (...answers: (ReturnType<typeof ok> | Promise<ReturnType<typeof ok>>)[]): StubHandler =>
    () =>
      answers[Math.min(api.callsTo('GET /api/slos/:id/breakdown').length, answers.length) - 1] as ReturnType<typeof ok>
  function later() {
    let give!: (answer: ReturnType<typeof ok>) => void
    const answer = new Promise<ReturnType<typeof ok>>(resolve => (give = resolve))
    return { answer, give: (a: ReturnType<typeof ok>) => act(async () => give(a)) }
  }
  /** The list's "Showing" line at each commit of the panel, as drawn then (null with none drawn). */
  function watchShowing() {
    const drawn: (string | null)[] = []
    const onCommit = () => {
      const heading = Array.from(document.querySelectorAll('h3')).find(h => h.textContent === 'The errors')
      drawn.push(heading?.parentElement?.querySelector('h3 + p')?.textContent ?? null)
    }
    /** Every "Showing X of N" drawn, X never above N. */
    const expectNeverAbove = () => {
      for (const line of drawn) {
        const [, x, n] = /^Showing ([\d,]+) of ([\d,]+)/.exec(line ?? '') ?? []
        if (x != null && n != null) expect(Number(x.replace(/,/g, ''))).toBeLessThanOrEqual(Number(n.replace(/,/g, '')))
      }
    }
    return { drawn, onCommit, expectNeverAbove }
  }
  const figureReads = () => api.callsTo('GET /api/slos/:id/breakdown').map(c => c.query.toString())

  it('reads the figures again once at the same pin, the list loading until they’re in: "Showing 7 of 7", never "Showing 7 of 6"', async () => {
    const again = later()
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figuresOf(6)), again.answer), requests: () => listOf(7) } })
    const showing = watchShowing()
    open({ from: live, to: live + Q }, showing.onCommit)
    await waitFor(() => expect(figureReads()).toHaveLength(2))
    expect(figureReads()[1]).toBe(figureReads()[0])
    // While it's on its way: the figures as they were, in place; the list loading, with no "Showing" line
    expect(cells()[0]).toBe('Errors · 6 · of 830 requests so far')
    const list = region('The errors')
    expect(list).toHaveAttribute('aria-busy', 'true')
    expect(list.querySelector('h3 + p')).toBeNull()
    expect(requestLinks('The errors')).toHaveLength(0)
    // Focus where the person left it: here By status's heading, in a section the figures draw again ("All 6 errors" now)
    expect(describedAs('By status')).toBe('All 6 errors')
    const heading = within(panel()).getByRole('heading', { level: 3, name: 'By status' })
    act(() => heading.focus())
    await again.give(ok(figuresOf(7)))
    expect(await screen.findByText('Showing 7 of 7 · newest first · each opens its trace')).toBeInTheDocument()
    expect(cells()[0]).toBe('Errors · 7 · of 830 requests so far')
    expect(describedAs('By status')).toBe('All 7 errors')
    expect(heading).toHaveFocus()
    expect(heading.isConnected).toBe(true)
    await act(async () => {})
    expect(figureReads()).toHaveLength(2)
    expect(refetchChart).not.toHaveBeenCalled()
    // At every commit from the panel's open: never more shown than "of N"; only the one line once the list is in
    showing.expectNeverAbove()
    expect([...new Set(showing.drawn.filter(Boolean))]).toEqual(['Showing 7 of 7 · newest first · each opens its trace'])
  })

  it('Show 20 more: a longer list counting more reads the figures once more, the shorter list loading more until they’re in, then focus on its first new row', async () => {
    const third = later()
    serveDrill(api, {
      [live]: {
        breakdown: inTurn(ok(figuresOf(20)), ok(figuresOf(21)), third.answer),
        requests: req => (req.query.get('limit') === '20' ? listOf(21, 20, true) : listOf(24)),
      },
    })
    const user = userEvent.setup()
    const showing = watchShowing()
    open({ from: live, to: live + Q }, showing.onCommit)
    const list = await findRegion('The errors')
    await within(list).findByText('Showing 20 of 21 · newest first · each opens its trace')
    expect(figureReads()).toHaveLength(2)
    const more = within(list).getByRole('button', { name: 'Show 20 more' })
    await user.click(more)
    await waitFor(() => expect(figureReads()).toHaveLength(3))
    // The longer list is in: the shorter one still shows, loading more, Show 20 more keeping focus
    expect(describedAs('The errors')).toBe('Showing 20 of 21 · newest first · each opens its trace')
    expect(list).toHaveAttribute('aria-busy', 'true')
    expect(more).toHaveAttribute('aria-disabled', 'true')
    expect(more).toHaveFocus()
    // Button's fade for a button that's off: on its face, so the ring focus draws stays whole
    expect(more.className).not.toMatch(/opacity/)
    expect(more.firstElementChild).toHaveClass(OFF_FACE)
    await third.give(ok(figuresOf(24)))
    expect(await within(list).findByText('Showing 24 of 24 · newest first · each opens its trace')).toBeInTheDocument()
    await waitFor(() => expect(requestLinks('The errors')[20]).toHaveFocus())
    await act(async () => {})
    expect(figureReads()).toHaveLength(3)
    expect(new Set(figureReads()).size).toBe(1)
    expect(refetchChart).not.toHaveBeenCalled()
    showing.expectNeverAbove()
  })

  it.each([
    ['no errors', 830],
    ['no requests at all', 0],
  ])('figures that counted %s, their read again failing: the list’s row shows under the failed line, never "No errors in this bucket."', async (_, total) => {
    const none = { ...figuresOf(0), figures: { total, errors: 0, bad: 0, sli: total ? 1 : null, burn_rate: total ? 0 : null, p99_ms: null } }
    serveDrill(api, { [live]: { breakdown: inTurn(ok(none), refused(400, 'Bad range')), requests: () => listOf(1) } })
    open({ from: live, to: live + Q })
    // With no requests counted, the section goes until the list's row shows: found again once it has
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeInTheDocument()
    const list = await findRegion('The errors')
    expect(within(list).getByRole('button', { name: 'Try again' })).toBeInTheDocument()
    expect(requestLinks('The errors')).toHaveLength(1)
    expect(within(list).queryByText(/^No errors/)).not.toBeInTheDocument()
    expect(within(list).queryByText(/^Showing/)).not.toBeInTheDocument()
    expect(within(panel()).getByRole('link', { name: 'Open in Traces' })).toBeInTheDocument()
  })

  it.each([
    ['no errors', 830],
    ['no requests at all', 0],
  ])('figures that counted %s, their read again failing and then the longer list: the failed line, with focus on the section’s heading', async (_, total) => {
    const none = { ...figuresOf(0), figures: { total, errors: 0, bad: 0, sli: total ? 1 : null, burn_rate: total ? 0 : null, p99_ms: null } }
    serveDrill(api, {
      [live]: {
        breakdown: inTurn(ok(none), refused(400, 'Bad range')),
        requests: req => (req.query.get('limit') === '20' ? listOf(21, 20, true) : refused(400, 'Bad range')),
      },
    })
    const user = userEvent.setup()
    open({ from: live, to: live + Q })
    const more = await screen.findByRole('button', { name: 'Show 20 more' })
    await user.click(more)
    await waitFor(() => expect(more).not.toBeInTheDocument())
    const list = await findRegion('The errors')
    expect(within(list).getByRole('button', { name: 'Try again' })).toBeInTheDocument()
    expect(within(list).queryByText(/^No errors/)).not.toBeInTheDocument()
    expect(within(list).getByRole('heading', { level: 3 })).toHaveFocus()
    expect(within(panel()).getByRole('link', { name: 'Open in Traces' })).toBeInTheDocument()
  })

  it.each([
    ['no errors', 830],
    ['no requests at all', 0],
  ])('figures that counted %s and a longer list that failed, back from another bucket: the list loads, never "No errors in this bucket."', async (_, total) => {
    const none = { ...figuresOf(0), figures: { total, errors: 0, bad: 0, sli: total ? 1 : null, burn_rate: total ? 0 : null, p99_ms: null } }
    const longer = later()
    const longerReads = () => api.callsTo('GET /api/slos/:id/bad-requests').filter(c => c.query.get('limit') === '40')
    serveDrill(api, {
      [live]: {
        breakdown: inTurn(ok(none), refused(400, 'Bad range')),
        requests: req => {
          if (req.query.get('limit') === '20') return listOf(21, 20, true)
          return longerReads().length < 2 ? refused(400, 'Bad range') : longer.answer
        },
      },
    })
    const user = userEvent.setup()
    const { move } = open({ from: live, to: live + Q })
    await user.click(await screen.findByRole('button', { name: 'Show 20 more' }))
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeInTheDocument()
    move({ from: at(12, 14, 30), to: at(12, 14, 45) })
    await waitFor(() => expect(requestLinks('The errors').length).toBeGreaterThan(0))
    move({ from: live, to: live + Q })
    await waitFor(() => expect(longerReads()).toHaveLength(2))
    // On its way, with no shorter list to show: the other bucket's was the last read
    await waitFor(() => expect(region('The errors')).toHaveAttribute('aria-busy', 'true'))
    expect(requestLinks('The errors')).toHaveLength(0)
    expect(within(panel()).queryByText(/^No errors/)).not.toBeInTheDocument()
    expect(within(panel()).getByRole('link', { name: 'Open in Traces' })).toBeInTheDocument()
    await longer.give(listOf(21))
    await waitFor(() => expect(requestLinks('The errors')).toHaveLength(21))
  })

  it('the failed line going as a longer list’s own figures come in, focus on its Try again: the section’s heading takes it', async () => {
    const third = later()
    serveDrill(api, {
      [live]: {
        breakdown: inTurn(ok(figuresOf(20)), refused(400, 'Bad range'), third.answer),
        requests: req => (req.query.get('limit') === '20' ? listOf(21, 20, true) : listOf(24)),
      },
    })
    const user = userEvent.setup()
    open({ from: live, to: live + Q })
    const list = await findRegion('The errors')
    const retry = await within(list).findByRole('button', { name: 'Try again' })
    await user.click(within(list).getByRole('button', { name: 'Show 20 more' }))
    await waitFor(() => expect(figureReads()).toHaveLength(3))
    act(() => retry.focus())
    await user.keyboard('{Shift}')
    expect(retry).toHaveFocus()
    await third.give(ok(figuresOf(24)))
    expect(await within(list).findByText('Showing 24 of 24 · newest first · each opens its trace')).toBeInTheDocument()
    expect(retry).not.toBeInTheDocument()
    expect(within(list).getByRole('heading', { level: 3 })).toHaveFocus()
  })

  it('the figures read again failing: the list’s rows show under "Couldn\'t load this. Try again", never "Showing 7 of 6"; Try again reads the figures', async () => {
    const third = later()
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figuresOf(6)), refused(400, 'Bad range'), third.answer), requests: () => listOf(7) } })
    const user = userEvent.setup()
    const showing = watchShowing()
    open({ from: live, to: live + Q }, showing.onCommit)
    const list = await findRegion('The errors')
    const retry = await within(list).findByRole('button', { name: 'Try again' })
    expect(retry.closest('p')).toHaveTextContent("Couldn't load this. Try again")
    expect(requestLinks('The errors')).toHaveLength(7)
    // The figures as they were, and the rest of the panel with them
    expect(cells()[0]).toBe('Errors · 6 · of 830 requests so far')
    expect(within(panel()).getAllByRole('button', { name: 'Try again' })).toHaveLength(1)
    await act(async () => {})
    expect(figureReads()).toHaveLength(2)
    // Try again: its line goes while the figures are on their way, the rows stay, focus on the section's heading
    await user.click(retry)
    expect(within(list).queryByText(/Couldn't load this/)).not.toBeInTheDocument()
    expect(list).toHaveAttribute('aria-busy', 'true')
    expect(requestLinks('The errors')).toHaveLength(7)
    expect(within(list).getByRole('heading', { level: 3 })).toHaveFocus()
    await third.give(ok(figuresOf(7)))
    expect(await within(list).findByText('Showing 7 of 7 · newest first · each opens its trace')).toBeInTheDocument()
    expect(cells()[0]).toBe('Errors · 7 · of 830 requests so far')
    expect(list).not.toHaveAttribute('aria-busy')
    expect(figureReads()).toHaveLength(3)
    expect(new Set(figureReads()).size).toBe(1)
    expect(refetchChart).not.toHaveBeenCalled()
    showing.expectNeverAbove()
  })

  it('figures counting as many as the list: nothing read again, the list drawn as soon as it’s in', async () => {
    serveDrill(api, { [live]: { breakdown: inTurn(ok(figuresOf(7))), requests: () => listOf(7) } })
    const showing = watchShowing()
    open({ from: live, to: live + Q }, showing.onCommit)
    expect(await screen.findByText('Showing 7 of 7 · newest first · each opens its trace')).toBeInTheDocument()
    await act(async () => {})
    expect(figureReads()).toHaveLength(1)
    showing.expectNeverAbove()
  })
})
