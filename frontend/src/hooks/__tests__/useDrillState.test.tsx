import { describe, it, expect, afterEach, vi } from 'vitest'
import { act, render } from '@testing-library/react'
import { BrowserRouter, Route, Routes, useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { useTimeRange } from '@/contexts/TimeRangeContext'
import { SlowBackRouter } from '@/test/slowBackRouter'
import { useDrillState, type DrillState } from '../useDrillState'

// The panel lives in the URL: opening adds a history entry, so Back closes it, and a link opens it

const Q = 15 * 60_000
const T = Date.UTC(2026, 10, 12, 14, 15)
const at = (quarters: number) => T + quarters * Q

interface Seen {
  state: DrillState
  setRange: (from: string, to: string) => void
  back: () => void
  forward: () => void
  /** A link followed in the app. */
  go: (to: string) => void
  search: string
  pathname: string
  action: string
}

/** The SLO list and an SLO's page, each with the panel's state, as `router` holds them. */
function pages(seen: Seen) {
  function Page() {
    seen.state = useDrillState(['errors'])
    seen.setRange = useTimeRange().setRange
    const navigate = useNavigate()
    const location = useLocation()
    seen.back = () => navigate(-1)
    seen.forward = () => navigate(1)
    seen.go = to => navigate(to)
    seen.search = location.search
    seen.pathname = location.pathname
    seen.action = useNavigationType()
    return null
  }
  return (
    <Routes>
      <Route path="/slos" element={<Page />} />
      <Route path="/slos/:sloId" element={<Page />} />
    </Routes>
  )
}

/**
 * The page at `url`; `before` is the entry before it, and `landsIn` how long Back and Forward take to land, as in a
 * browser. `setRange` is the top bar's time control, as it writes a range.
 */
function setup(url = '/slos/slo-1?from=now-24h', { before, landsIn }: { before?: string; landsIn?: number } = {}) {
  const seen = {} as Seen
  render(
    <SlowBackRouter initialEntries={before ? [before, url] : [url]} initialIndex={before ? 1 : 0} landsIn={landsIn}>
      {pages(seen)}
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

  it('the top bar’s range on its way as the panel closes: shut on it, taken out of it in place, no entry gone back; Back goes to the panel on the range before', async () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => seen.state.show('errors', at(1), at(2)))
    // A new entry, drill= kept, then Esc (or the chat) before the router has drawn it
    act(() => {
      seen.setRange('now-6h', 'now')
      seen.state.close()
    })
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.action).toBe('REPLACE')
    act(() => seen.state.close())
    await landed()
    expect(seen.pathname).toBe('/slos/slo-1')
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.state.drill).toBeNull()
    // The entry before the range's: the panel's own, on the range before
    act(() => seen.back())
    await landed()
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(1), to: at(2) })
    expect(search().get('from')).toBe('now-24h')
    act(() => seen.back())
    await landed()
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-24h')
    act(() => seen.back())
    await landed()
    expect(seen.pathname).toBe('/slos')
  })

  it('a panel a link opened, the top bar’s range on its way as it closes: the range kept without the panel, and Back goes to the link', async () => {
    const link = '/slos/slo-1?from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z'
    const { seen, search } = setup(link, { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => {
      seen.setRange('now-6h', 'now')
      seen.state.close()
    })
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-6h&to=now')
    await landed()
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.state.drill).toBeNull()
    act(() => seen.back())
    await landed()
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(0), to: at(3) })
    expect(search().get('from')).toBe('now-24h')
    act(() => seen.back())
    await landed()
    expect(seen.pathname).toBe('/slos')
  })

  it('the top bar’s range as the panel’s close is on its way, Back not landed: the range waits for it and goes on the entry it lands on, so the panel never comes back; Back then goes to the page on the range before', async () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => seen.state.show('errors', at(1), at(2)))
    // Esc (or the chat), then a range before Back lands
    act(() => {
      seen.state.close()
      seen.setRange('now-6h', 'now')
    })
    expect(seen.state.drill).toBeNull()
    // Nothing written over the panel's entry as Back leaves it
    expect(search().get('from')).toBe('now-24h')
    await landed()
    expect(seen.pathname).toBe('/slos/slo-1')
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.state.drill).toBeNull()
    expect(seen.action).toBe('PUSH')
    act(() => seen.back())
    await landed()
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.state.drill).toBeNull()
    act(() => seen.back())
    await landed()
    expect(seen.pathname).toBe('/slos')
  })

  it('a panel a link opened, the top bar’s range as its close is still to be drawn: the range goes on the entry without the panel, which never comes back; Back goes to the link without it', async () => {
    const link = '/slos/slo-1?from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z'
    const { seen, search } = setup(link, { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => {
      seen.state.close()
      seen.setRange('now-6h', 'now')
    })
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.action).toBe('PUSH')
    await landed()
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.state.drill).toBeNull()
    act(() => seen.back())
    await landed()
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.state.drill).toBeNull()
    act(() => seen.back())
    await landed()
    expect(seen.pathname).toBe('/slos')
  })

  it('the top bar’s range on its way as the panel moves (Later): the move lands on the range’s entry, the range kept; closing then takes the panel out of it in place, and Back goes to the panel where it opened', async () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos', landsIn: 100 })
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    act(() => seen.state.show('errors', at(1), at(2)))
    act(() => {
      seen.setRange('now-6h', 'now')
      seen.state.show('errors', at(2), at(3))
    })
    expect(search().get('from')).toBe('now-6h')
    expect(search().get('to')).toBe('now')
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(2), to: at(3) })
    expect(seen.action).toBe('REPLACE')
    act(() => seen.state.close())
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.action).toBe('REPLACE')
    await landed()
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.state.drill).toBeNull()
    act(() => seen.back())
    await landed()
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(1), to: at(2) })
    expect(search().get('from')).toBe('now-24h')
    act(() => seen.back())
    await landed()
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.state.drill).toBeNull()
  })

  it('the top bar’s range on its way as a drill the page can’t show is dropped: it leaves the range’s entry in place, the range kept', () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z')
    act(() => {
      seen.setRange('now-6h', 'now')
      seen.state.drop()
    })
    expect(seen.state.drill).toBeNull()
    expect(search().toString()).toBe('from=now-6h&to=now')
    expect(seen.action).toBe('REPLACE')
  })

  it.each([
    ['Later', (state: DrillState) => state.show('errors', at(2), at(3))],
    ['a drill it can’t show dropped', (state: DrillState) => state.drop()],
    ['Zoom page to this', (state: DrillState) => expect(state.zoom(at(1), at(2))).toBe(false)],
  ])('a link to another page on its way as the panel has %s: the page goes there with nothing written over it, and Back opens the panel', async (_, move) => {
    vi.useFakeTimers({ now: at(20), toFake: ['Date'] })
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos' })
    act(() => seen.state.show('errors', at(1), at(2)))
    act(() => {
      seen.go('/slos')
      move(seen.state)
    })
    expect(seen.pathname).toBe('/slos')
    expect(search().toString()).toBe('')
    expect(seen.action).toBe('PUSH')
    await act(async () => seen.back())
    expect(seen.pathname).toBe('/slos/slo-1')
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(1), to: at(2) })
    expect(search().get('from')).toBe('now-24h')
  })

  it('a link to another SLO’s panel on its way as the panel closes: the close says so and writes nothing over it, and that panel opens once the page is drawn there', () => {
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos' })
    act(() => seen.state.show('errors', at(1), at(2)))
    const there = `/slos/slo-2?drill=errors&dfrom=${new Date(at(3)).toISOString()}&dto=${new Date(at(4)).toISOString()}`
    act(() => {
      seen.go(there)
      // Esc, or the chat opening: this panel goes with its page, and the drill that entry names is the link's
      expect(seen.state.close()).toBe(false)
    })
    expect(seen.pathname).toBe('/slos/slo-2')
    expect(search().get('drill')).toBe('errors')
    expect(seen.action).toBe('PUSH')
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(3), to: at(4) })
  })

  it('with the app’s own BrowserRouter, the history it moves with has the entry the browser is on: the top bar’s range on its way as the panel closes is kept, the panel taken out of it in place', async () => {
    window.history.replaceState(null, '', '/slos/slo-1?from=now-24h')
    try {
      const seen = {} as Seen
      render(<BrowserRouter>{pages(seen)}</BrowserRouter>)
      act(() => seen.state.show('errors', at(1), at(2)))
      act(() => {
        seen.setRange('now-6h', 'now')
        seen.state.close()
      })
      expect(seen.state.drill).toBeNull()
      expect(seen.search).toBe('?from=now-6h&to=now')
      expect(window.location.search).toBe('?from=now-6h&to=now')
      expect(seen.action).toBe('REPLACE')
    } finally {
      window.history.replaceState(null, '', '/')
    }
  })

  it('Back landed as the panel closes, not drawn yet: no second entry is gone back, and Forward opens it again', async () => {
    // Back lands inside the call here, and the router draws it after the close, in the same render
    const { seen, search } = setup('/slos/slo-1?from=now-24h', { before: '/slos' })
    act(() => seen.state.show('errors', at(1), at(2)))
    await act(async () => {
      seen.back()
      seen.state.close()
    })
    expect(seen.pathname).toBe('/slos/slo-1')
    expect(search().toString()).toBe('from=now-24h')
    expect(seen.state.drill).toBeNull()
    await act(async () => seen.forward())
    expect(seen.state.drill).toEqual({ chart: 'errors', from: at(1), to: at(2) })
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
