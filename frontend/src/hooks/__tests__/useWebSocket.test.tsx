import { act, renderHook } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { extensions } from '@extensions'
import { useWebSocket } from '../useWebSocket'

class FakeSocket {
  static all: FakeSocket[] = []
  onopen: (() => void) | null = null
  onmessage: ((e: { data: string }) => void) | null = null
  onclose: ((e: { code: number }) => void) | null = null
  onerror: (() => void) | null = null
  closed = false
  constructor(readonly url: string) {
    FakeSocket.all.push(this)
  }
  close() {
    this.closed = true
  }
  open() {
    act(() => this.onopen?.())
  }
  /** What the browser reports once the server has closed it. */
  serverClose(code: number) {
    act(() => this.onclose?.({ code }))
  }
}

const sockets = () => FakeSocket.all
const last = () => FakeSocket.all[FakeSocket.all.length - 1]!

/**
 * POST /api/auth/ws-ticket, answered by `answer` (200 by default): each ticket is new, and
 * `issued` records the login it was asked for with, from the request's Authorization header.
 */
const tickets = {
  issued: new Map<string, string | null>(),
  asked: 0,
  answer: 200,
}
const fetchTicket = vi.fn(async (url: string, init?: RequestInit) => {
  expect(url).toBe('/api/auth/ws-ticket')
  expect(init?.method).toBe('POST')
  tickets.asked += 1
  const auth = (init?.headers as Record<string, string> | undefined)?.Authorization ?? null
  if (tickets.answer !== 200) {
    return { ok: false, status: tickets.answer, json: async () => ({ detail: 'no' }) }
  }
  const ticket = `tk${tickets.asked}`
  tickets.issued.set(ticket, auth)
  return { ok: true, status: 200, json: async () => ({ data: { ticket, expires_in: 30 }, error: null }) }
})

/** The login the socket's ticket was issued for, from its URL. */
function loginOf(socket: FakeSocket): string | null | undefined {
  const ticket = new URL(socket.url).searchParams.get('ticket')
  return ticket === null ? undefined : tickets.issued.get(ticket)
}

/** Lets the ticket request answer and the socket it gets open, or not: every promise settles, however deep. */
const settle = () => act(async () => {
  await vi.advanceTimersByTimeAsync(0)
})

async function setup() {
  const qc = new QueryClient()
  const invalidate = vi.spyOn(qc, 'invalidateQueries')
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  const rendered = renderHook(() => useWebSocket(), { wrapper })
  await settle()
  return { qc, invalidate, ...rendered }
}

/** A reconnect's backoff passes, and the ticket request it starts answers. */
async function after(ms: number) {
  act(() => void vi.advanceTimersByTime(ms))
  await settle()
}

describe('useWebSocket', () => {
  const location = { protocol: 'http:', host: 'app.test', pathname: '/slos', href: 'http://app.test/slos' }

  beforeEach(() => {
    FakeSocket.all = []
    location.pathname = '/slos'
    location.href = 'http://app.test/slos'
    vi.stubGlobal('WebSocket', FakeSocket)
    vi.stubGlobal('location', location)
    vi.spyOn(console, 'log').mockImplementation(() => {})
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.useFakeTimers()
    tickets.issued.clear()
    tickets.asked = 0
    tickets.answer = 200
    fetchTicket.mockClear()
    vi.stubGlobal('fetch', fetchTicket)
    localStorage.setItem('agenttel_token', 'jwt-old')
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    localStorage.clear()
  })

  describe('signing the socket in', () => {
    it('asks for a ticket with the login before it connects, and the URL carries the ticket, never the login', async () => {
      await setup()

      expect(fetchTicket).toHaveBeenCalledTimes(1)
      expect(sockets()).toHaveLength(1)
      expect(last().url).toBe('ws://app.test/ws/events?ticket=tk1')
      expect(loginOf(last())).toBe('Bearer jwt-old')
      expect(last().url).not.toContain('jwt-')
      expect(last().url).not.toContain('token=')
    })

    it('asks for a new ticket for each reconnect', async () => {
      await setup()
      last().open()

      last().serverClose(1006)
      expect(sockets()).toHaveLength(1)
      await after(1000)

      expect(fetchTicket).toHaveBeenCalledTimes(2)
      expect(sockets()).toHaveLength(2)
      expect(new URL(last().url).searchParams.get('ticket')).toBe('tk2')
      expect(loginOf(last())).toBe('Bearer jwt-old')
    })

    it('connects at once with no ticket, and asks for none, when nobody is signed in', async () => {
      localStorage.removeItem('agenttel_token')
      const rendered = renderHook(() => useWebSocket(), {
        wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>,
      })

      expect(sockets()).toHaveLength(1)
      expect(last().url).toBe('ws://app.test/ws/events')
      last().serverClose(1006)
      await after(1000)
      expect(sockets()).toHaveLength(2)
      expect(last().url).toBe('ws://app.test/ws/events')
      expect(fetchTicket).not.toHaveBeenCalled()
      rendered.unmount()
    })

    it('sends them to sign in when the ticket request answers 401, and stops', async () => {
      tickets.answer = 401
      await setup()

      expect(sockets()).toHaveLength(0)
      expect(localStorage.getItem('agenttel_token')).toBeNull()
      expect(location.href).toBe('/login')
      await after(60_000)
      expect(sockets()).toHaveLength(0)
      expect(fetchTicket).toHaveBeenCalledTimes(1)
    })

    it('reconnects with the new login when a 401 comes after they signed in again in another tab, keeping it', async () => {
      tickets.answer = 401
      const pending = setup()
      localStorage.setItem('agenttel_token', 'jwt-new')  // while the first ticket request is out
      tickets.answer = 200
      await pending
      await settle()

      expect(sockets()).toHaveLength(1)
      expect(loginOf(last())).toBe('Bearer jwt-new')
      expect(localStorage.getItem('agenttel_token')).toBe('jwt-new')
      expect(location.href).toBe('http://app.test/slos')
    })

    it('tries again with backoff when the ticket request fails any other way', async () => {
      tickets.answer = 503
      await setup()
      expect(sockets()).toHaveLength(0)
      expect(localStorage.getItem('agenttel_token')).toBe('jwt-old')

      tickets.answer = 200
      await after(999)
      expect(sockets()).toHaveLength(0)
      await after(1)

      expect(sockets()).toHaveLength(1)
      expect(loginOf(last())).toBe('Bearer jwt-old')
      expect(location.href).toBe('http://app.test/slos')
    })

    it('tries again when the ticket request gets no answer at all', async () => {
      fetchTicket.mockRejectedValueOnce(new TypeError('Failed to fetch'))
      await setup()
      expect(sockets()).toHaveLength(0)

      await after(1000)

      expect(sockets()).toHaveLength(1)
    })

    it('opens nothing with a ticket that comes back after the page has gone', async () => {
      const qc = new QueryClient()
      const { unmount } = renderHook(() => useWebSocket(), {
        wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>,
      })
      unmount()
      await settle()

      expect(fetchTicket).toHaveBeenCalledTimes(1)
      expect(sockets()).toHaveLength(0)
    })

    it.each([503, 401])('starts nothing when the ticket request fails with %i after the page has gone', async (answer) => {
      tickets.answer = answer
      const { unmount } = renderHook(() => useWebSocket(), {
        wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>,
      })
      unmount()
      await settle()
      tickets.answer = 200
      await after(60_000)

      // No retry timer, no socket, and no sign-out from a page that's gone
      expect(fetchTicket).toHaveBeenCalledTimes(1)
      expect(sockets()).toHaveLength(0)
      expect(localStorage.getItem('agenttel_token')).toBe('jwt-old')
      expect(location.href).toBe('http://app.test/slos')
    })
  })

  describe('closed with 4001', () => {
    it('sends them to sign in when the token is the same, and stops', async () => {
      const { result } = await setup()
      last().open()
      expect(result.current.connected).toBe(true)

      last().serverClose(4001)
      await settle()

      expect(result.current.connected).toBe(false)
      expect(localStorage.getItem('agenttel_token')).toBeNull()
      expect(location.href).toBe('/login')
      await after(60_000)
      expect(sockets()).toHaveLength(1)
      expect(fetchTicket).toHaveBeenCalledTimes(1)
    })

    it('sends them to sign in when the token has been cleared', async () => {
      await setup()
      last().open()
      localStorage.removeItem('agenttel_token')

      last().serverClose(4001)
      await settle()

      expect(location.href).toBe('/login')
      expect(sockets()).toHaveLength(1)
    })

    it('reconnects with the new token when they signed in again in another tab, keeping it', async () => {
      await setup()
      last().open()
      localStorage.setItem('agenttel_token', 'jwt-new')

      last().serverClose(4001)
      await settle()

      expect(sockets()).toHaveLength(2)
      expect(loginOf(last())).toBe('Bearer jwt-new')
      expect(last().url).not.toContain('jwt-')
      expect(localStorage.getItem('agenttel_token')).toBe('jwt-new')
      expect(location.href).toBe('http://app.test/slos')
    })

    it('leaves a visitor without a token where they are', async () => {
      localStorage.removeItem('agenttel_token')
      await setup()
      last().open()

      last().serverClose(4001)
      await settle()

      expect(location.href).toBe('http://app.test/slos')
    })
  })

  describe('a new token while the socket is up or away', () => {
    it('reconnects on the storage event, and the old socket does nothing when it closes', async () => {
      await setup()
      const old = last()
      old.open()
      localStorage.setItem('agenttel_token', 'jwt-new')

      act(() => void window.dispatchEvent(new Event('storage')))
      await settle()

      expect(old.closed).toBe(true)
      expect(sockets()).toHaveLength(2)
      expect(loginOf(last())).toBe('Bearer jwt-new')

      old.serverClose(4001)
      await settle()
      expect(sockets()).toHaveLength(2)
      expect(localStorage.getItem('agenttel_token')).toBe('jwt-new')
      expect(location.href).toBe('http://app.test/slos')
    })

    it('reconnects on focus, without waiting for the backoff or leaving a second try behind', async () => {
      await setup()
      last().open()
      last().serverClose(1006)
      localStorage.setItem('agenttel_token', 'jwt-new')

      act(() => void window.dispatchEvent(new Event('focus')))
      await settle()

      expect(sockets()).toHaveLength(2)
      expect(loginOf(last())).toBe('Bearer jwt-new')
      await after(60_000)
      expect(sockets()).toHaveLength(2)
    })

    it('opens one socket, with the new login, when the token changes while a ticket is on its way', async () => {
      await setup()
      last().open()
      last().serverClose(1006)
      act(() => void vi.advanceTimersByTime(1000))  // the reconnect asks for a ticket with the old login
      localStorage.setItem('agenttel_token', 'jwt-new')

      act(() => void window.dispatchEvent(new Event('storage')))
      await settle()

      expect(sockets()).toHaveLength(2)
      expect(loginOf(last())).toBe('Bearer jwt-new')
      expect(fetchTicket).toHaveBeenCalledTimes(3)
    })

    it('stays connected when focus finds the same token', async () => {
      const { invalidate } = await setup()
      last().open()

      act(() => void window.dispatchEvent(new Event('focus')))
      act(() => void window.dispatchEvent(new Event('storage')))
      await settle()

      expect(sockets()).toHaveLength(1)
      expect(last().closed).toBe(false)
      expect(invalidate).not.toHaveBeenCalled()
      expect(fetchTicket).toHaveBeenCalledTimes(1)
    })
  })

  describe('refetching', () => {
    const keys = (invalidate: Awaited<ReturnType<typeof setup>>['invalidate']) => invalidate.mock.calls.map(([f]) => f?.queryKey)

    it("doesn't refetch on the first connection", async () => {
      const { invalidate } = await setup()
      last().open()
      expect(invalidate).not.toHaveBeenCalled()
    })

    it('refetches the live queries once on reconnect, and tells the mode chip', async () => {
      const chip = vi.fn()
      window.addEventListener('agenttel:ws', chip)
      const { invalidate } = await setup()
      last().open()

      last().serverClose(1013)
      await after(1000)
      expect(invalidate).not.toHaveBeenCalled()
      last().open()

      // Core's keys, then any the build's registry adds that core doesn't have (an extension's own pages)
      const core = [['agents'], ['slos'], ['proposals'], ['agent-insights'], ['services'], ['approvals'], ['audit'], ['notifications', 'inbox']]
      const added = extensions.liveQueries.map(q => q.queryKey).filter(k => !core.some(c => JSON.stringify(c) === JSON.stringify(k)))
      expect(keys(invalidate)).toEqual([...core, ...added])
      expect((chip.mock.calls[0]![0] as CustomEvent).detail).toEqual({ type: 'ws_reconnected' })
      window.removeEventListener('agenttel:ws', chip)
    })

    it('refetches when the socket comes back with a new token', async () => {
      const { invalidate } = await setup()
      last().open()
      localStorage.setItem('agenttel_token', 'jwt-new')
      last().serverClose(4001)
      await settle()

      last().open()

      expect(keys(invalidate)).toContainEqual(['slos'])
    })

    it('refetches when the first try failed: events went out before it opened', async () => {
      const { invalidate } = await setup()
      last().serverClose(1006)
      await after(1000)

      last().open()

      expect(keys(invalidate)).toContainEqual(['slos'])
    })

    it('refetches when the first ticket request failed', async () => {
      tickets.answer = 503
      const { invalidate } = await setup()
      tickets.answer = 200
      await after(1000)

      last().open()

      expect(keys(invalidate)).toContainEqual(['slos'])
    })
  })

  describe("an agent's new row", () => {
    const send = (type: string) => act(() => last().onmessage?.({ data: JSON.stringify({ type, data: {}, timestamp: '' }) }))
    const page = { data: [], meta: { total: 12, limit: 10, offset: 0, has_more: true, next_cursor: 'c1' } }

    it('refreshes the audit queries, but not a list read past its first page or loading its next one', async () => {
      const { qc } = await setup()
      const recent = ['audit', 'recent', 20]
      const firstPage = ['audit', 'log', { limit: 50 }]
      const pagedOn = ['audit', 'log', { service: 'checkout', limit: 10 }]
      const loadingNext = ['audit', 'activity', 'slo-agent', '7d']
      qc.setQueryData(recent, page)
      qc.setQueryData(firstPage, { pages: [page], pageParams: [null] })
      qc.setQueryData(pagedOn, { pages: [page, page], pageParams: [null, 'c1'] })
      qc.setQueryData(loadingNext, { pages: [page], pageParams: [null] })
      // What fetchNextPage leaves on the query while the page loads
      qc.getQueryCache().find({ queryKey: loadingNext })!.setState({ fetchStatus: 'fetching', fetchMeta: { fetchMore: { direction: 'forward' } } })
      last().open()

      send('action_executed')

      const invalidated = (queryKey: unknown[]) => qc.getQueryState(queryKey)?.isInvalidated
      expect(invalidated(recent)).toBe(true)
      expect(invalidated(firstPage)).toBe(true)
      // A refresh would move the top under someone reading further back, or cancel the page they asked for
      expect(invalidated(pagedOn)).toBe(false)
      expect(invalidated(loadingNext)).toBe(false)
    })
  })

  it("doesn't reconnect or sign in after the page has gone", async () => {
    const { unmount } = await setup()
    const socket = last()
    socket.open()

    unmount()
    socket.serverClose(4001)
    await after(60_000)

    expect(socket.closed).toBe(true)
    expect(sockets()).toHaveLength(1)
    expect(location.href).toBe('http://app.test/slos')
  })
})
