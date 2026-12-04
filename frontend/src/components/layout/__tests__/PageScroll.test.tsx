import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter, useNavigate, type NavigateFunction, type To } from 'react-router-dom'
import { PageScroll } from '../PageScroll'

// jsdom lays nothing out and never scrolls: the window's scroll is a number here, moved as a browser moves it,
// with a scroll event after it, and no further than the page lets it (`farthest`). Frames run when a test says

let scrolled = 0
let farthest = Infinity
let navigate: NavigateFunction
const scrollTo = vi.fn()
const scrollIntoView = vi.fn()
const frames = new Map<number, FrameRequestCallback>()
let lastFrame = 0

function userScrolls(y: number) {
  scrolled = y
  window.dispatchEvent(new Event('scroll'))
}

function nextFrame() {
  const due = [...frames.values()]
  frames.clear()
  act(() => {
    for (const callback of due) callback(performance.now())
  })
}

beforeEach(() => {
  scrolled = 0
  farthest = Infinity
  Object.defineProperty(window, 'scrollY', { configurable: true, get: () => scrolled })
  scrollTo.mockReset().mockImplementation((_x: number, y: number) => userScrolls(Math.min(y, farthest)))
  Object.defineProperty(window, 'scrollTo', { configurable: true, writable: true, value: scrollTo })
  scrollIntoView.mockReset()
  Element.prototype.scrollIntoView = scrollIntoView
  frames.clear()
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    frames.set(++lastFrame, callback)
    return lastFrame
  })
  vi.stubGlobal('cancelAnimationFrame', (id: number) => { frames.delete(id) })
})
afterEach(() => {
  scrolled = 0
  vi.useRealTimers()
  vi.unstubAllGlobals()
  document.documentElement.style.overflowAnchor = ''
})

function Navigator() {
  navigate = useNavigate()
  return null
}

function renderAt(url: string) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <PageScroll />
      <Navigator />
      <div id="budget" />
    </MemoryRouter>,
  )
}

const go = (to: To | number, options?: { replace?: boolean }) =>
  act(() => {
    if (typeof to === 'number') navigate(to)
    else navigate(to, options)
  })

describe('PageScroll', () => {
  it('opens another page at its top', () => {
    renderAt('/slos/s-1')
    userScrolls(1240)

    go('/traces?service=checkout&operation=POST%20%2Fpayments')

    expect(scrollTo).toHaveBeenCalledWith(0, 0)
    expect(window.scrollY).toBe(0)
  })

  it('opens another page at its top when the link replaces the entry too', () => {
    renderAt('/metrics')
    userScrolls(500)

    go('/services', { replace: true })

    expect(window.scrollY).toBe(0)
  })

  it('leaves the scroll where it is when only the query or the hash changes', () => {
    renderAt('/slos/s-1')
    userScrolls(1240)

    // A drill-down opened, moved along, and a tab and a range in the query
    go('/slos/s-1?drill=errors&dfrom=2026-11-13T20:00:00Z&dto=2026-11-13T21:00:00Z')
    go('/slos/s-1?drill=errors&dfrom=2026-11-13T21:00:00Z&dto=2026-11-13T22:00:00Z', { replace: true })
    go('/slos/s-1?from=now-24h&to=now')
    go('/slos/s-1?from=now-24h&to=now#nothing-by-this-name')

    expect(scrollTo).not.toHaveBeenCalled()
    expect(window.scrollY).toBe(1240)
  })

  it('puts a page back where it was on Back and Forward', () => {
    renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces')
    userScrolls(300)

    go(-1)
    expect(window.scrollY).toBe(1240)

    go(1)
    expect(window.scrollY).toBe(300)
    // Each page was there at once, as when its data is still in the query cache
    expect(frames.size).toBe(0)
    expect(document.documentElement.style.overflowAnchor).toBe('')
  })

  it('puts back the scroll of the entry Back returns to, a drill-down open on it', () => {
    renderAt('/slos/s-1')
    userScrolls(800)
    // The panel opens where the page is, then Open in Traces
    go('/slos/s-1?drill=errors')
    go('/traces?service=checkout')
    expect(window.scrollY).toBe(0)
    userScrolls(200)

    go(-1)
    expect(window.scrollY).toBe(800)

    // Read further down with the panel open, then Open in Traces again
    userScrolls(1240)
    go('/traces?service=checkout')
    expect(window.scrollY).toBe(0)

    go(-1)
    expect(window.scrollY).toBe(1240)
  })

  it('keeps the page where it is on Back to an entry of its own, as when a drill-down closes', () => {
    renderAt('/slos/s-1')
    userScrolls(800)
    go('/slos/s-1?drill=errors')
    userScrolls(1240)

    go(-1)

    expect(scrollTo).not.toHaveBeenCalled()
    expect(window.scrollY).toBe(1240)
  })

  it('puts a page back where it was on Back once the page is tall enough for it again', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces')

    // The page comes back before its data is in (the query cache dropped it): too short for its scroll, for now
    farthest = 40
    go(-1)
    expect(window.scrollY).toBe(40)
    // What's above the scroll grows in without anchoring moving the page on
    expect(document.documentElement.style.overflowAnchor).toBe('none')
    nextFrame()
    expect(window.scrollY).toBe(40)

    // Its data in
    farthest = Infinity
    nextFrame()
    expect(window.scrollY).toBe(1240)
    expect(frames.size).toBe(0)
    // Anchoring stays off while the rest may still come in
    expect(document.documentElement.style.overflowAnchor).toBe('none')
    act(() => { vi.advanceTimersByTime(5_000) })
    expect(document.documentElement.style.overflowAnchor).toBe('')
  })

  it.each([
    ['a wheel', () => new WheelEvent('wheel', { deltaY: -30 })],
    ['a touch', () => new Event('touchstart')],
    ['a key', () => new KeyboardEvent('keydown', { key: 'ArrowUp' })],
    ['a click', () => new Event('pointerdown')],
  ])(
    'leaves a page that is still too short where the person takes it (%s)',
    (_name, event) => {
      renderAt('/slos/s-1')
      userScrolls(1240)
      go('/traces')
      farthest = 40
      go(-1)

      window.dispatchEvent(event())
      farthest = Infinity
      nextFrame()

      expect(window.scrollY).toBe(40)
      expect(frames.size).toBe(0)
      expect(document.documentElement.style.overflowAnchor).toBe('')
    },
  )

  it('keeps putting a page back through a sideways wheel, as the end of a trackpad swipe back', () => {
    renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces')
    farthest = 40
    go(-1)

    window.dispatchEvent(new WheelEvent('wheel', { deltaX: -40 }))
    farthest = Infinity
    nextFrame()

    expect(window.scrollY).toBe(1240)
  })

  it('keeps putting a page back through a change to its query, as Traces writes its view into the URL', () => {
    renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces?service=checkout')
    farthest = 40
    go(-1)

    go('/slos/s-1?from=now-24h&to=now', { replace: true })
    farthest = Infinity
    nextFrame()

    expect(window.scrollY).toBe(1240)
  })

  it('stops putting a page back at the next page change', () => {
    renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces')
    farthest = 40
    go(-1)

    go('/services')
    farthest = Infinity
    nextFrame()

    expect(window.scrollY).toBe(0)
    expect(document.documentElement.style.overflowAnchor).toBe('')
  })

  it('stops putting a page back when the app goes', () => {
    const { unmount } = renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces')
    farthest = 40
    go(-1)

    unmount()

    expect(frames.size).toBe(0)
    expect(document.documentElement.style.overflowAnchor).toBe('')
  })

  it('stops putting a page back when it is still too short after 5 seconds', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces')
    farthest = 40
    go(-1)

    act(() => { vi.advanceTimersByTime(4_999) })
    nextFrame()
    expect(frames.size).toBe(1)
    act(() => { vi.advanceTimersByTime(1) })
    expect(frames.size).toBe(0)
    expect(document.documentElement.style.overflowAnchor).toBe('')
    farthest = Infinity
    nextFrame()

    expect(window.scrollY).toBe(40)
  })

  it('puts a page back where it was on Back after a reload', () => {
    // Keys as BrowserRouter keeps them in each entry's state, so a reload reads the same ones
    const entries = [{ pathname: '/slos/s-1', key: 'slo' }, { pathname: '/traces', key: 'traces' }]
    const before = render(
      <MemoryRouter initialEntries={entries} initialIndex={0}>
        <PageScroll />
        <Navigator />
      </MemoryRouter>,
    )
    userScrolls(1240)
    go(1)
    userScrolls(300)

    // The reload: the document goes, and the app starts again on the entry it was on, without the data it had
    window.dispatchEvent(new Event('pagehide'))
    before.unmount()
    render(
      <MemoryRouter initialEntries={entries} initialIndex={1}>
        <PageScroll />
        <Navigator />
      </MemoryRouter>,
    )
    farthest = 40
    go(-1)
    farthest = Infinity
    nextFrame()

    expect(window.scrollY).toBe(1240)
  })

  it('still puts a page back on Back when the tab’s storage can’t be read or written', () => {
    const setItem = vi.fn(() => {
      throw new Error('QuotaExceededError')
    })
    vi.stubGlobal('sessionStorage', { getItem: () => '{not json', setItem })
    renderAt('/slos/s-1')
    userScrolls(1240)
    go('/traces')

    window.dispatchEvent(new Event('pagehide'))
    window.dispatchEvent(new Event('pageshow'))
    go(-1)

    expect(setItem).toHaveBeenCalled()
    expect(window.scrollY).toBe(1240)
  })

  it('opens a page without a scroll of its own at its top on Back', () => {
    render(
      <MemoryRouter initialEntries={['/services', '/slos/s-1']} initialIndex={1}>
        <PageScroll />
        <Navigator />
      </MemoryRouter>,
    )
    userScrolls(640)

    go(-1)

    expect(window.scrollY).toBe(0)
  })

  it('opens a link to a part of a page at that part', () => {
    renderAt('/slos/s-1')
    userScrolls(1240)

    go('/slos/s-2#budget')

    expect(scrollIntoView).toHaveBeenCalledTimes(1)
    expect(scrollIntoView.mock.contexts[0]).toBe(document.getElementById('budget'))
    expect(scrollTo).not.toHaveBeenCalled()
  })

  it('does nothing on the first page, which the browser opens', () => {
    userScrolls(640)
    renderAt('/slos/s-1')

    expect(scrollTo).not.toHaveBeenCalled()
    expect(window.scrollY).toBe(640)
  })

  it('turns the browser’s own restoring off while it runs, and back on to leave the document', () => {
    const { unmount } = renderAt('/slos/s-1')
    expect(window.history.scrollRestoration).toBe('manual')

    window.dispatchEvent(new Event('pagehide'))
    expect(window.history.scrollRestoration).toBe('auto')
    // Back from the cache, as it was left
    window.dispatchEvent(new Event('pageshow'))
    expect(window.history.scrollRestoration).toBe('manual')

    unmount()
    expect(window.history.scrollRestoration).toBe('auto')
  })
})
