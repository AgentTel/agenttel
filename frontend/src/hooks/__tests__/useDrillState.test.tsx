import { describe, it, expect, afterEach, vi } from 'vitest'
import { act, render } from '@testing-library/react'
import { Route, Routes, useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { SlowBackRouter } from '@/test/slowBackRouter'
import { useDrillState, type DrillState } from '../useDrillState'

// The panel lives in the URL: opening adds a history entry, so Back closes it, and a link opens it

const Q = 15 * 60_000
const T = Date.UTC(2026, 10, 12, 14, 15)
const at = (quarters: number) => T + quarters * Q

/** The page at `url`; `before` is the entry before it, and `landsIn` how long Back and Forward take to land, as in a browser. */
function setup(url = '/slos/slo-1?from=now-24h', { before, landsIn }: { before?: string; landsIn?: number } = {}) {
  const seen = {} as { state: DrillState; back: () => void; forward: () => void; search: string; pathname: string; action: string }
  function Page() {
    seen.state = useDrillState(['errors'])
    const navigate = useNavigate()
    const location = useLocation()
    seen.back = () => navigate(-1)
    seen.forward = () => navigate(1)
    seen.search = location.search
    seen.pathname = location.pathname
    seen.action = useNavigationType()
    return null
  }
  render(
    <SlowBackRouter initialEntries={before ? [before, url] : [url]} initialIndex={before ? 1 : 0} landsIn={landsIn}>
      <Routes>
        <Route path="/slos" element={<Page />} />
        <Route path="/slos/:sloId" element={<Page />} />
      </Routes>
    </SlowBackRouter>,
  )
  const search = () => new URLSearchParams(seen.search)
  return { seen, search }
}

afterEach(() => {
  vi.useRealTimers()
})

describe('useDrillState', () => {
  it('opens a panel next to the page’s range, and Back closes it', async () => {
    const { seen, search } = setup()
    expect(seen.state.drill).toBeNull()

    act(() => seen.state.show('errors', at(1), at(2)))
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(1), to: at(2) })
    expect(search().get('from')).toBe('now-24h')
    expect(search().get('drill')).toBe('errors')
    expect(search().get('dfrom')).toBe('2026-11-12T14:30:00Z')
    expect(search().get('dto')).toBe('2026-11-12T14:45:00Z')

    await act(async () => seen.back())
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-24h')
  })

  it('moves an open panel in place: Back still closes it in one step', async () => {
    const { seen, search } = setup()
    act(() => seen.state.show('errors', at(1), at(2)))
    act(() => seen.state.show('errors', at(2), at(3)))
    act(() => seen.state.show('errors', at(3), at(6)))
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(3), to: at(6) })

    await act(async () => seen.back())
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-24h')
  })

  it('closing a panel it opened goes back to the page as it was before', async () => {
    const { seen, search } = setup()
    act(() => seen.state.show('errors', at(1), at(2)))
    act(() => seen.state.show('errors', at(2), at(3)))
    await act(async () => seen.state.close())
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.action).toBe('POP')
  })

  it('a link opens the panel, and closing it stays on the page', async () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z')
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(0), to: at(3) })
    await act(async () => seen.state.close())
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.action).toBe('REPLACE')
    expect(seen.pathname).toBe('/slos/slo-1')
  })

  it('closing shuts the panel at once, though Back lands a moment later; closing again goes back no second entry', async () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => seen.state.show('errors', at(1), at(2)))
    act(() => seen.state.close())
    expect(seen.state.drill).toBeNull()
    // The URL still has it: Back is on its way
    expect(search().get('drill')).toBe('errors')
    // Esc, or the chat opening, before then
    act(() => seen.state.close())
    await landed()
    expect(seen.pathname).toBe('/slos/slo-1')
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.state.drill).toBeNull()
    // Forward to the panel's entry opens it again: it was shut until the location moved, not on that entry
    act(() => seen.forward())
    await landed()
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(1), to: at(2) })
  })

  it('a move on its way as the panel closes goes with it: shut on the move too, Back lands one entry back, and Forward opens it there', async () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => seen.state.show('errors', at(1), at(2)))
    // Later, then the chat (or Esc) before the router has drawn the move, which it does before Back lands
    act(() => {
      seen.state.show('errors', at(2), at(3))
      seen.state.close()
    })
    expect(Date.parse(search().get('dfrom') as string)).toBe(at(2))
    expect(seen.state.drill).toBeNull()
    act(() => seen.state.close())
    await landed()
    expect(seen.pathname).toBe('/slos/slo-1')
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.state.drill).toBeNull()
    act(() => seen.forward())
    await landed()
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(2), to: at(3) })
  })

  it('a move on its way as the panel closes, drawn with Back as it lands: Forward opens it there', async () => {
    // Back lands inside the call here, so the router draws the move and Back together, the page as it was before
    const { seen, search } = setup()
    act(() => seen.state.show('errors', at(1), at(2)))
    await act(async () => {
      seen.state.show('errors', at(2), at(3))
      seen.state.close()
    })
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.state.drill).toBeNull()
    await act(async () => seen.forward())
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(2), to: at(3) })
  })

  it('Zoom page to this on its way as the panel closes: the page zooms, no entry is gone back, and Back opens the panel again', async () => {
    vi.useFakeTimers({ now: at(20), toFake: ['Date'] })
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => seen.state.show('errors', at(0), at(3)))
    act(() => {
      seen.state.zoom(at(0), at(3))
      seen.state.close()
    })
    expect(seen.state.drill).toBeNull()
    await landed()
    expect(seen.state.drill).toBeNull()
    expect(search().get('from')).toBe('2026-11-12T14:15:00Z')
    expect(search().get('drill')).toBeNull()
    expect(seen.action).toBe('PUSH')
    act(() => seen.back())
    await landed()
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(0), to: at(3) })
    expect(search().get('from')).toBe('now-24h')
  })

  it('drops a drill the page can’t show from the URL in place, keeping the rest', () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z')
    act(() => seen.state.drop())
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.action).toBe('REPLACE')
  })

  it('opens nothing for a chart the page has no panel for', () => {
    const { seen } = setup('/slos/slo-1?drill=sli&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z')
    expect(seen.state.drill).toBeNull()
  })

  it('Zoom page to this sets the range to the selection and closes the panel; Back opens it again', async () => {
    vi.useFakeTimers({ now: at(20), toFake: ['Date'] })
    const { seen, search } = setup()
    act(() => seen.state.show('errors', at(0), at(3)))
    let zoomed: boolean | undefined
    act(() => {
      zoomed = seen.state.zoom(at(0), at(3))
    })
    expect(zoomed).toBe(true)
    expect(seen.state.drill).toBeNull()
    // In UTC, as the drill's own times are, never this browser's offset ("+00:00", "+01:00")
    expect(search().get('from')).toBe('2026-11-12T14:15:00Z')
    expect(search().get('to')).toBe('2026-11-12T15:00:00Z')
    expect(search().get('drill')).toBeNull()

    await act(async () => seen.back())
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(0), to: at(3) })
    expect(search().get('from')).toBe('now-24h')
  })

  it('zooming to a bucket still filling up ends the range now, to the second', () => {
    vi.useFakeTimers({ now: at(6) + 5 * 60_000 + 678, toFake: ['Date'] })
    const { seen, search } = setup()
    act(() => seen.state.zoom(at(6), at(7)))
    expect(search().get('from')).toBe('2026-11-12T15:45:00Z')
    expect(search().get('to')).toBe('2026-11-12T15:50:00Z')
  })

  it('zooming to a selection that starts at now, to the second, changes nothing and says so', () => {
    vi.useFakeTimers({ now: at(6) + 678, toFake: ['Date'] })
    const { seen, search } = setup()
    act(() => seen.state.show('errors', at(6), at(7)))
    let zoomed: boolean | undefined
    act(() => {
      zoomed = seen.state.zoom(at(6), at(7))
    })
    expect(zoomed).toBe(false)
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(6), to: at(7) })
    expect(search().get('from')).toBe('now-24h')
    expect(search().get('to')).toBeNull()
  })

  it('links to the page as it is, its range pinned as the chart read it', () => {
    const { seen } = setup('/slos/slo-1?from=now-1h&tab=x')
    act(() => seen.state.show('errors', at(1), at(2)))
    const link = new URL(seen.state.link({ from: 'now-1h', to: 'now' }, new Date(at(4))))
    expect(link.pathname).toBe('/slos/slo-1')
    expect(Date.parse(link.searchParams.get('from') as string)).toBe(at(0))
    expect(Date.parse(link.searchParams.get('to') as string)).toBe(at(4))
    expect(link.searchParams.get('tab')).toBe('x')
    expect(link.searchParams.get('drill')).toBe('errors')
    expect(link.searchParams.get('dfrom')).toBe('2026-11-12T14:30:00Z')
  })
})
