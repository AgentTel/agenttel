import { afterEach, describe, it, expect, vi } from 'vitest'
import type { ReactNode } from 'react'
import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom'
import { TICK_MS, TimeRangeProvider, useTimeRange, useTimeRangeDefault } from '../TimeRangeContext'
import { HOUR, toParam } from '@/lib/time-range'

const PAST_START = new Date(2026, 9, 20, 14, 0)
const PAST_END = new Date(2026, 9, 20, 16, 30)

function Probe() {
  const r = useTimeRange()
  const nav = useNavigate()
  return (
    <div>
      <output data-testid="from">{r.from}</output>
      <output data-testid="to">{r.to}</output>
      <output data-testid="live">{String(r.live)}</output>
      <output data-testid="label">{r.label}</output>
      <output data-testid="start">{r.start.getTime()}</output>
      <output data-testid="end">{r.end.getTime()}</output>
      <output data-testid="search">{useLocation().search}</output>
      <output data-testid="hash">{useLocation().hash}</output>
      <button onClick={() => r.setRange('now-6h', 'now')}>six hours</button>
      <button onClick={() => r.zoomTo(PAST_START, PAST_END)}>zoom</button>
      <button onClick={() => r.zoomTo(new Date(Date.now() - HOUR), new Date(Date.now() + HOUR))}>zoom past now</button>
      <button onClick={() => r.setLive(false)}>pause</button>
      <button onClick={() => r.setLive(true)}>resume</button>
      <button onClick={() => nav(-1)}>back</button>
      {/* A move the router draws in a transition, then the range before it's drawn: in one click, as a key or a click
          the window takes before then would have it */}
      <button
        onClick={() => {
          nav('/services?tab=deps#top', { replace: true })
          r.setRange('now-6h', 'now')
        }}
      >
        tab, then six hours
      </button>
    </div>
  )
}

/** A page that declares its own default, and records what its first render asked for. */
const firstFrom: string[] = []
function SloPage() {
  const { from } = useTimeRangeDefault('now-30d')
  if (firstFrom.length === 0) firstFrom.push(from)
  return null
}

function renderAt(url: string, page?: ReactNode) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <TimeRangeProvider>
        <Probe />
        {page}
      </TimeRangeProvider>
    </MemoryRouter>,
  )
}

const text = (id: string) => screen.getByTestId(id).textContent

afterEach(() => {
  vi.useRealTimers()
  firstFrom.length = 0
})

describe('useTimeRange', () => {
  it('shows the default, the last hour, on a clean URL and leaves it clean', () => {
    renderAt('/services')
    expect(text('from')).toBe('now-1h')
    expect(text('to')).toBe('now')
    expect(text('live')).toBe('true')
    expect(text('label')).toBe('Last 1 hour')
    expect(Number(text('end')) - Number(text('start'))).toBe(HOUR)
    expect(text('search')).toBe('')
  })

  it('reads the range from the URL', () => {
    renderAt('/services?from=now-6h&to=now')
    expect(text('from')).toBe('now-6h')
    expect(text('label')).toBe('Last 6 hours')
  })

  it('reads a fixed range from the URL as paused', () => {
    renderAt('/?from=2026-10-20T00:00:00Z&to=2026-10-21T00:00:00Z')
    expect(text('from')).toBe('2026-10-20T00:00:00Z')
    expect(text('to')).toBe('2026-10-21T00:00:00Z')
    expect(text('live')).toBe('false')
    expect(Number(text('start'))).toBe(Date.UTC(2026, 9, 20))
  })

  it('falls back to the default for params the API would refuse', () => {
    for (const search of ['?from=banana&to=now', '?from=now-200d&to=now', '?from=now-1h&to=2099-01-01T00:00:00Z', '?to=now']) {
      const { unmount } = renderAt(`/${search}`)
      expect(text('from'), search).toBe('now-1h')
      expect(text('to'), search).toBe('now')
      unmount()
    }
  })

  it('writes the range to the URL as a new entry, keeping the other params', async () => {
    renderAt('/services?tab=slos')
    await userEvent.click(screen.getByRole('button', { name: 'six hours' }))
    expect(text('search')).toBe('?tab=slos&from=now-6h&to=now')
    expect(text('label')).toBe('Last 6 hours')
    await userEvent.click(screen.getByRole('button', { name: 'back' }))
    expect(text('search')).toBe('?tab=slos')
    expect(text('label')).toBe('Last 1 hour')
  })

  it('writes the range on the entry the browser is on, not the one the router has drawn: a move on its way keeps its place under it', async () => {
    renderAt('/services?tab=slos')
    await userEvent.click(screen.getByRole('button', { name: 'tab, then six hours' }))
    expect(text('search')).toBe('?tab=deps&from=now-6h&to=now')
    expect(text('hash')).toBe('#top')
    expect(text('label')).toBe('Last 6 hours')
    await userEvent.click(screen.getByRole('button', { name: 'back' }))
    expect(text('search')).toBe('?tab=deps')
  })

  it('zooms to a fixed, paused range, in UTC, never past now', async () => {
    renderAt('/?tab=slos')
    await userEvent.click(screen.getByRole('button', { name: 'zoom' }))
    // The URL's form, whatever this browser's time zone: "2026-10-20T14:00:00Z" in UTC
    expect(text('from')).toBe(PAST_START.toISOString().replace('.000Z', 'Z'))
    expect(text('to')).toBe(PAST_END.toISOString().replace('.000Z', 'Z'))
    expect(text('live')).toBe('false')
    expect(text('search')).toContain('tab=slos')

    await userEvent.click(screen.getByRole('button', { name: 'zoom past now' }))
    expect(Number(text('end'))).toBeLessThanOrEqual(Date.now())
    expect(text('live')).toBe('false')
  })

  it('pauses on the range as shown, and resumes with its length ending now', async () => {
    renderAt('/')
    const start = Number(text('start'))
    await userEvent.click(screen.getByRole('button', { name: 'pause' }))
    expect(text('live')).toBe('false')
    expect(text('from')).toBe(toParam(new Date(start)))
    expect(text('search')).toContain('from=')
    expect(Number(text('end')) - Number(text('start'))).toBeGreaterThan(HOUR - 1000)

    await userEvent.click(screen.getByRole('button', { name: 'resume' }))
    expect(text('from')).toBe('now-1h')
    expect(text('to')).toBe('now')
    expect(text('live')).toBe('true')
  })

  it('moves a live range forward every 30 s, and leaves a paused one still', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date(2026, 9, 29, 14, 0))
    const { unmount } = renderAt('/')
    const start = Number(text('start'))
    act(() => {
      vi.advanceTimersByTime(TICK_MS)
    })
    expect(Number(text('start'))).toBe(start + TICK_MS)
    unmount()

    renderAt(`/?from=${encodeURIComponent(toParam(PAST_START))}&to=${encodeURIComponent(toParam(PAST_END))}`)
    act(() => {
      vi.advanceTimersByTime(TICK_MS)
    })
    expect(Number(text('start'))).toBe(PAST_START.getTime())
  })

  it('works outside the provider, with the app default', async () => {
    render(
      <MemoryRouter initialEntries={['/']}>
        <Probe />
      </MemoryRouter>,
    )
    expect(text('label')).toBe('Last 1 hour')
    await userEvent.click(screen.getByRole('button', { name: 'six hours' }))
    expect(text('label')).toBe('Last 6 hours')
  })
})

describe('useTimeRangeDefault', () => {
  it("is the range on a clean URL while the page is mounted, and the URL stays clean", () => {
    const { rerender } = renderAt('/slos/x', <SloPage />)
    expect(text('from')).toBe('now-30d')
    expect(text('label')).toBe('Last 30 days')
    expect(text('search')).toBe('')
    // The page's own first fetch already asks for its window
    expect(firstFrom).toEqual(['now-30d'])

    rerender(
      <MemoryRouter initialEntries={['/slos/x']}>
        <TimeRangeProvider>
          <Probe />
        </TimeRangeProvider>
      </MemoryRouter>,
    )
    expect(text('from')).toBe('now-1h')
  })

  it('gives way to a range the URL names', () => {
    renderAt('/slos/x?from=now-6h&to=now', <SloPage />)
    expect(text('from')).toBe('now-6h')
  })
})
