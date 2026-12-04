import { describe, it, expect, vi } from 'vitest'
import { useState } from 'react'
import { act, fireEvent, render } from '@testing-library/react'
import {
  BrowserRouter,
  Router,
  UNSAFE_createMemoryHistory as createMemoryHistory,
  useLocation,
  useNavigate,
  useNavigationType,
  type InitialEntry,
  type Location,
} from 'react-router-dom'
import { ChatPanelProvider, useChatPanel, type ChatPanelContextValue } from '@/contexts/ChatPanelContext'
import { SlowBackRouter } from '@/test/slowBackRouter'
import { OPENED, useDrillLink, useDrillShut, useHeldDrillEscape, useLinkedDrillClose } from '../useDrillLink'

// A drill-down the URL names holds the window's right edge before its page has the panel (the page's code or its SLO
// still on their way): the app holds it from the URL, and the chat opening then closes it as the panel's Close would

const DRILL = 'drill=errors&dfrom=2026-11-12T14%3A15%3A00Z&dto=2026-11-12T15%3A00%3A00Z'
/** The pages that keep a drill-down, as the route table says: an SLO's. */
const PAGES = ['/slos/:sloId']

interface Seen {
  chat: ChatPanelContextValue
  navigate: ReturnType<typeof useNavigate>
  location: Location
  action: string
  /** Whether a close has shut the drill on the location drawn, as the page reads it. */
  shut: boolean
  /** Each render's URL and whether the drill was shut on it, from the first. */
  renders: { url: string; shut: boolean }[]
  /** The URL's hold's close, as a page whose own close leaves the drill to it calls it. */
  closeLinked: () => boolean
}

/** The app above its pages: the drill the URL names held, and the chat, with no page that has the panel. */
function App({ seen }: { seen: Seen }) {
  useDrillLink(PAGES)
  return <Page seen={seen} />
}
function Page({ seen }: { seen: Seen }) {
  seen.chat = useChatPanel()
  seen.navigate = useNavigate()
  seen.location = useLocation()
  seen.action = useNavigationType()
  seen.shut = useDrillShut().shut
  seen.closeLinked = useLinkedDrillClose()
  seen.renders.push({ url: seen.location.pathname + seen.location.search, shut: seen.shut })
  return null
}

function setup(entries: InitialEntry[], { landsIn, index = entries.length - 1 }: { landsIn?: number; index?: number } = {}) {
  const seen = { renders: [] as Seen['renders'] } as Seen
  render(
    <SlowBackRouter initialEntries={entries} initialIndex={index} landsIn={landsIn}>
      <ChatPanelProvider>
        <App seen={seen} />
      </ChatPanelProvider>
    </SlowBackRouter>,
  )
  const url = () => seen.location.pathname + seen.location.search + seen.location.hash
  return { seen, url }
}

describe('useDrillLink', () => {
  it('a link to a drill on a page that keeps one: the chat opening takes the drill out of its entry in place, the rest kept, and opens in its place', async () => {
    const { seen, url } = setup(['/slos', { pathname: '/slos/slo-1', search: `?from=now-24h&${DRILL}`, hash: '#burn', state: { kept: 1 } }])
    act(() => seen.chat.open())
    expect(url()).toBe('/slos/slo-1?from=now-24h#burn')
    expect(seen.location.state).toEqual({ kept: 1 })
    expect(seen.action).toBe('REPLACE')
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.handoff).toBe(true)
    // No entry pushed, none gone back
    await act(async () => seen.navigate(-1))
    expect(url()).toBe('/slos')
  })

  it('a drill the page can’t read is taken out all the same', () => {
    const { seen, url } = setup(['/slos/slo-1?from=now-24h&drill=errors'])
    act(() => seen.chat.open())
    expect(url()).toBe('/slos/slo-1?from=now-24h')
  })

  it('the panel’s own entry, as a reload of it has it: back to the entry before, as its Close goes; the chat opened again before Back lands goes back no second entry', async () => {
    const { seen, url } = setup(
      ['/slos', '/slos/slo-1?from=now-24h', { pathname: '/slos/slo-1', search: `?from=now-24h&${DRILL}`, state: { [OPENED]: true } }],
      { landsIn: 100 },
    )
    act(() => seen.chat.open())
    expect(seen.chat.handoff).toBe(true)
    act(() => seen.chat.close())
    act(() => seen.chat.open())
    await act(() => new Promise(resolve => setTimeout(resolve, 150)))
    expect(url()).toBe('/slos/slo-1?from=now-24h')
    expect(seen.action).toBe('POP')
    expect(seen.chat.isOpen).toBe(true)
    await act(async () => seen.navigate(-1))
    await act(() => new Promise(resolve => setTimeout(resolve, 150)))
    expect(url()).toBe('/slos')
  })

  it('on the entry the browser is on, which the router hasn’t drawn yet: a link followed to a drill, then the chat, in one go', async () => {
    const { seen, url } = setup(['/slos'])
    act(() => {
      seen.navigate(`/slos/slo-1?${DRILL}`)
      seen.chat.open()
    })
    expect(url()).toBe('/slos/slo-1')
    expect(seen.chat.handoff).toBe(true)
    await act(async () => seen.navigate(-1))
    expect(url()).toBe('/slos')
  })

  describe('the drill it closes is shut, for a page coming in before the router has drawn that close', () => {
    const landed = () => act(() => new Promise(resolve => setTimeout(resolve, 150)))
    const own = { pathname: '/slos/slo-1', search: `?from=now-24h&${DRILL}`, state: { [OPENED]: true } }

    it('a link’s: on its location until the router draws drill= taken out', () => {
      const link = `/slos/slo-1?from=now-24h&${DRILL}`
      const { seen, url } = setup(['/slos', link])
      expect(seen.shut).toBe(false)
      seen.renders.length = 0
      act(() => seen.chat.open())
      const onLink = seen.renders.filter(drawn => drawn.url === link)
      expect(onLink.length).toBeGreaterThan(0)
      expect(onLink.every(drawn => drawn.shut)).toBe(true)
      expect(url()).toBe('/slos/slo-1?from=now-24h')
      expect(seen.shut).toBe(false)
    })

    it('the panel’s own entry: shut until Back lands, and Forward to it later opens it', async () => {
      const { seen, url } = setup(['/slos', '/slos/slo-1?from=now-24h', own], { landsIn: 100 })
      act(() => seen.chat.open())
      expect(url()).toBe(own.pathname + own.search)
      expect(seen.shut).toBe(true)
      await landed()
      expect(url()).toBe('/slos/slo-1?from=now-24h')
      expect(seen.shut).toBe(false)
      act(() => seen.navigate(1))
      await landed()
      expect(url()).toBe(own.pathname + own.search)
      expect(seen.shut).toBe(false)
    })

    it('an entry Forward has landed on, and Back landing before the router has drawn it: the router hands back the location it had drawn, and Forward to that entry later opens it', async () => {
      const { seen, url } = setup(['/slos/slo-1?from=now-24h', own], { landsIn: 100, index: 0 })
      const before = seen.location
      // In one act, the router draws neither Forward nor Back
      await act(async () => {
        seen.navigate(1)
        await new Promise(resolve => setTimeout(resolve, 120))
        seen.chat.open()
        await new Promise(resolve => setTimeout(resolve, 120))
      })
      expect(seen.location).toBe(before)
      expect(url()).toBe('/slos/slo-1?from=now-24h')
      act(() => seen.navigate(1))
      await landed()
      expect(url()).toBe(own.pathname + own.search)
      expect(seen.shut).toBe(false)
    })

    it('the same, then the chat opened again on that entry: its drill closed at once, back one entry as its Close goes, with no Back of the first close’s still waited for', async () => {
      const { seen, url } = setup(['/slos/slo-1?from=now-24h', own], { landsIn: 100, index: 0 })
      await act(async () => {
        seen.navigate(1)
        await new Promise(resolve => setTimeout(resolve, 120))
        seen.chat.open()
        await new Promise(resolve => setTimeout(resolve, 120))
      })
      act(() => seen.navigate(1))
      await landed()
      act(() => seen.chat.close())
      act(() => seen.chat.open())
      expect(seen.shut).toBe(true)
      await landed()
      expect(url()).toBe('/slos/slo-1?from=now-24h')
      expect(seen.action).toBe('POP')
      expect(seen.shut).toBe(false)
    })

    it('an entry Forward has landed on, drawn by the router only once the close’s Back has landed: still shut, until the history lands again', async () => {
      // The router as BrowserRouter is, but drawn when the test says: the history lands, and the router draws late
      const history = createMemoryHistory({ initialEntries: ['/slos/slo-1?from=now-24h', own], initialIndex: 0, v5Compat: true })
      const go = history.go
      history.go = delta => void setTimeout(() => {
        go(delta)
        window.dispatchEvent(new PopStateEvent('popstate'))
      }, 100)
      const seen = { renders: [] as Seen['renders'] } as Seen
      let draw = (_: Location) => {}
      function Drawn() {
        const [location, setLocation] = useState<Location>(history.location)
        draw = setLocation
        return (
          <Router location={location} navigator={history}>
            <ChatPanelProvider>
              <App seen={seen} />
            </ChatPanelProvider>
          </Router>
        )
      }
      render(<Drawn />)
      act(() => seen.navigate(1))
      await landed()
      // On the panel's own entry, the router still drawing the one before: the chat closes the drill there, back one
      const opened = history.location
      act(() => seen.chat.open())
      await landed()
      expect(history.location.pathname + history.location.search).toBe('/slos/slo-1?from=now-24h')
      act(() => draw(opened))
      expect(seen.location.key).toBe(opened.key)
      expect(seen.shut).toBe(true)
      act(() => draw(history.location))
      expect(seen.shut).toBe(false)
      // Forward to it later opens it
      act(() => seen.navigate(1))
      await landed()
      act(() => draw(history.location))
      expect(seen.location.key).toBe(opened.key)
      expect(seen.shut).toBe(false)
    })

    it('an entry Forward has landed on, not drawn yet: shut there once the router draws it, until Back lands; Forward to it later opens it', async () => {
      const { seen, url } = setup(['/slos/slo-1?from=now-24h', own], { landsIn: 100, index: 0 })
      await act(async () => {
        seen.navigate(1)
        await new Promise(resolve => setTimeout(resolve, 120))
        seen.chat.open()
      })
      expect(url()).toBe(own.pathname + own.search)
      expect(seen.shut).toBe(true)
      await landed()
      expect(url()).toBe('/slos/slo-1?from=now-24h')
      expect(seen.shut).toBe(false)
      act(() => seen.navigate(1))
      await landed()
      expect(url()).toBe(own.pathname + own.search)
      expect(seen.shut).toBe(false)
    })
  })

  it.each([
    ['a page that keeps no drill-down', `/slos?${DRILL}`],
    ['a URL that names none', '/slos/slo-1?from=now-24h'],
  ])('%s: the URL stays as it is, and the chat opens as it always has', (_, at) => {
    const { seen, url } = setup([at])
    act(() => seen.chat.open())
    expect(url()).toBe(at)
    expect(seen.action).toBe('POP')
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.handoff).toBe(false)
  })

  describe('the hold’s close, for a page whose own close leaves the drill to the URL (another page’s entry, still to be drawn)', () => {
    it('a link’s drill out of its entry in place, the rest kept, and shut there', () => {
      const link = `/slos/slo-2?from=now-24h&${DRILL}`
      const { seen, url } = setup(['/slos', link])
      seen.renders.length = 0
      let closed = false
      act(() => {
        closed = seen.closeLinked()
      })
      expect(closed).toBe(true)
      expect(url()).toBe('/slos/slo-2?from=now-24h')
      expect(seen.action).toBe('REPLACE')
      expect(seen.renders.filter(drawn => drawn.url === link).every(drawn => drawn.shut)).toBe(true)
      expect(seen.chat.isOpen).toBe(false)
    })

    it('the panel’s own entry: back to the entry before, as its Close goes', async () => {
      const own = { pathname: '/slos/slo-2', search: `?from=now-24h&${DRILL}`, state: { [OPENED]: true } }
      const { seen, url } = setup(['/slos', '/slos/slo-2?from=now-24h', own], { landsIn: 100 })
      act(() => void seen.closeLinked())
      expect(seen.shut).toBe(true)
      await act(() => new Promise(resolve => setTimeout(resolve, 150)))
      expect(url()).toBe('/slos/slo-2?from=now-24h')
      expect(seen.action).toBe('POP')
    })

    it.each([
      ['a page that keeps no drill-down', `/slos?${DRILL}`],
      ['a URL that names none', '/slos/slo-2?from=now-24h'],
    ])('%s: nothing to close, and the URL stays as it is', (_, at) => {
      const { seen, url } = setup([at])
      let closed = true
      act(() => {
        closed = seen.closeLinked()
      })
      expect(closed).toBe(false)
      expect(url()).toBe(at)
    })

    it('with no hold above the pages: nothing to close', () => {
      const at = `/slos/slo-2?from=now-24h&${DRILL}`
      const seen = { renders: [] as Seen['renders'] } as Seen
      render(
        <SlowBackRouter initialEntries={[at]}>
          <ChatPanelProvider>
            <Page seen={seen} />
          </ChatPanelProvider>
        </SlowBackRouter>,
      )
      let closed = true
      act(() => {
        closed = seen.closeLinked()
      })
      expect(closed).toBe(false)
      expect(seen.location.pathname + seen.location.search).toBe(at)
    })
  })

  describe('Escape, with no panel drawn to take it', () => {
    /** Escape as it reaches the page; whether something marked it taken. */
    const escape = (init: KeyboardEventInit = {}) => !fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape', ...init })

    it('a link’s drill out of its entry in place, the rest kept, and the key taken', () => {
      const { seen, url } = setup(['/slos', { pathname: '/slos/slo-1', search: `?from=now-24h&${DRILL}`, hash: '#burn', state: { kept: 1 } }])
      let taken = false
      act(() => {
        taken = escape()
      })
      expect(taken).toBe(true)
      expect(url()).toBe('/slos/slo-1?from=now-24h#burn')
      expect(seen.location.state).toEqual({ kept: 1 })
      expect(seen.action).toBe('REPLACE')
      expect(seen.chat.isOpen).toBe(false)
    })

    it('the panel’s own entry: back to the entry before, as its Close goes; a second Escape before Back lands goes back no second entry', async () => {
      const { seen, url } = setup(
        ['/slos', '/slos/slo-1?from=now-24h', { pathname: '/slos/slo-1', search: `?from=now-24h&${DRILL}`, state: { [OPENED]: true } }],
        { landsIn: 100 },
      )
      act(() => void escape())
      act(() => void escape())
      await act(() => new Promise(resolve => setTimeout(resolve, 150)))
      expect(url()).toBe('/slos/slo-1?from=now-24h')
      expect(seen.action).toBe('POP')
      await act(async () => seen.navigate(-1))
      await act(() => new Promise(resolve => setTimeout(resolve, 150)))
      expect(url()).toBe('/slos')
    })

    it('a key something nearer took (a menu, the palette, the panel drawn), or one an IME is composing with: left as it is', () => {
      const at = `/slos/slo-1?from=now-24h&${DRILL}`
      const { url } = setup(['/slos', at])
      const nearer = (e: KeyboardEvent) => e.preventDefault()
      document.addEventListener('keydown', nearer)
      try {
        act(() => void escape())
      } finally {
        document.removeEventListener('keydown', nearer)
      }
      expect(url()).toBe(at)
      // On the window too, added after the hold's own: it comes last all the same
      window.addEventListener('keydown', nearer)
      try {
        act(() => void escape())
      } finally {
        window.removeEventListener('keydown', nearer)
      }
      expect(url()).toBe(at)
      let taken = true
      act(() => {
        taken = escape({ isComposing: true })
      })
      expect(taken).toBe(false)
      expect(url()).toBe(at)
      // WebKit's: the composition already ended as the key comes, only its keyCode says it was the IME's
      act(() => {
        taken = escape({ keyCode: 229 })
      })
      expect(taken).toBe(false)
      expect(url()).toBe(at)
    })

    it('a key stopped on its way: left as it is, and the next key that isn’t Escape closes nothing; the next Escape does', () => {
      const at = `/slos/slo-1?from=now-24h&${DRILL}`
      const { url } = setup(['/slos', at])
      const stop = (e: KeyboardEvent) => e.stopPropagation()
      document.addEventListener('keydown', stop)
      try {
        act(() => void escape())
      } finally {
        document.removeEventListener('keydown', stop)
      }
      expect(url()).toBe(at)
      act(() => void fireEvent.keyDown(document.body, { key: 'a', code: 'KeyA' }))
      expect(url()).toBe(at)
      act(() => void escape())
      expect(url()).toBe('/slos/slo-1?from=now-24h')
    })

    describe('with a page holding its panel back, which gives Escape its own close', () => {
      const at = `/slos/slo-1?from=now-24h&${DRILL}`
      /** The page, as it holds its panel back or not: `close` while it does. */
      function Holding({ close }: { close: (() => boolean) | null }) {
        useHeldDrillEscape(close)
        return null
      }
      function setupHolding(close: (() => boolean) | null) {
        const seen = { renders: [] as Seen['renders'] } as Seen
        const utils = render(
          <SlowBackRouter initialEntries={['/slos', at]}>
            <ChatPanelProvider>
              <App seen={seen} />
              <Holding close={close} />
            </ChatPanelProvider>
          </SlowBackRouter>,
        )
        const url = () => seen.location.pathname + seen.location.search
        const holding = (next: (() => boolean) | null) =>
          utils.rerender(
            <SlowBackRouter initialEntries={['/slos', at]}>
              <ChatPanelProvider>
                <App seen={seen} />
                <Holding close={next} />
              </ChatPanelProvider>
            </SlowBackRouter>,
          )
        return { seen, url, holding }
      }

      it.each([
        ['closes one', true],
        ['closes none', false],
      ])('the hold calls it in place of its own, once, and takes the key as it says: here it %s', (_, says) => {
        const close = vi.fn(() => says)
        const { url } = setupHolding(close)
        let taken = !says
        act(() => {
          taken = escape()
        })
        expect(close).toHaveBeenCalledTimes(1)
        expect(taken).toBe(says)
        // The URL is the page's close's to change, not the hold's
        expect(url()).toBe(at)
      })

      it('none given, or no longer: the hold’s own close', () => {
        const close = vi.fn(() => true)
        const { url, holding } = setupHolding(close)
        holding(null)
        act(() => void escape())
        expect(close).not.toHaveBeenCalled()
        expect(url()).toBe('/slos/slo-1?from=now-24h')
      })

      it('a key something nearer took: left as it is, the page’s close not called', () => {
        const close = vi.fn(() => true)
        setupHolding(close)
        const nearer = (e: KeyboardEvent) => e.preventDefault()
        document.addEventListener('keydown', nearer)
        try {
          act(() => void escape())
        } finally {
          document.removeEventListener('keydown', nearer)
        }
        expect(close).not.toHaveBeenCalled()
      })
    })

    it.each([
      ['a page that keeps no drill-down', `/slos?${DRILL}`],
      ['a URL that names none', '/slos/slo-1?from=now-24h'],
    ])('%s: the URL stays as it is, and the key isn’t taken', (_, at) => {
      const { url } = setup([at])
      let taken = true
      act(() => {
        taken = escape()
      })
      expect(taken).toBe(false)
      expect(url()).toBe(at)
    })
  })

  it('with the app’s own BrowserRouter, as a link loads', () => {
    window.history.replaceState(null, '', `/slos/slo-1?from=now-24h&${DRILL}`)
    try {
      const seen = { renders: [] as Seen['renders'] } as Seen
      render(
        <BrowserRouter>
          <ChatPanelProvider>
            <App seen={seen} />
          </ChatPanelProvider>
        </BrowserRouter>,
      )
      act(() => seen.chat.open())
      expect(window.location.search).toBe('?from=now-24h')
      expect(seen.location.search).toBe('?from=now-24h')
      expect(seen.chat.isOpen).toBe(true)
    } finally {
      window.history.replaceState(null, '', '/')
    }
  })
})
