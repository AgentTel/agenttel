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

function setup() {
  const qc = new QueryClient()
  const invalidate = vi.spyOn(qc, 'invalidateQueries')
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  return { qc, invalidate, ...renderHook(() => useWebSocket(), { wrapper }) }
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
    localStorage.setItem('agenttel_token', 'old')
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    localStorage.clear()
  })

  describe('closed with 4001', () => {
    it('sends them to sign in when the token is the same, and stops', () => {
      const { result } = setup()
      last().open()
      expect(result.current.connected).toBe(true)

      last().serverClose(4001)

      expect(result.current.connected).toBe(false)
      expect(localStorage.getItem('agenttel_token')).toBeNull()
      expect(location.href).toBe('/login')
      act(() => void vi.advanceTimersByTime(60_000))
      expect(sockets()).toHaveLength(1)
    })

    it('sends them to sign in when the token has been cleared', () => {
      setup()
      last().open()
      localStorage.removeItem('agenttel_token')

      last().serverClose(4001)

      expect(location.href).toBe('/login')
      expect(sockets()).toHaveLength(1)
    })

    it('reconnects with the new token when they signed in again in another tab, keeping it', () => {
      setup()
      last().open()
      localStorage.setItem('agenttel_token', 'new')

      last().serverClose(4001)

      expect(sockets()).toHaveLength(2)
      expect(last().url).toContain('token=new')
      expect(localStorage.getItem('agenttel_token')).toBe('new')
      expect(location.href).toBe('http://app.test/slos')
    })

    it('leaves a visitor without a token where they are', () => {
      localStorage.removeItem('agenttel_token')
      setup()
      last().open()

      last().serverClose(4001)

      expect(location.href).toBe('http://app.test/slos')
    })
  })

  describe('a new token while the socket is up or away', () => {
    it('reconnects on the storage event, and the old socket does nothing when it closes', () => {
      setup()
      const old = last()
      old.open()
      localStorage.setItem('agenttel_token', 'new')

      act(() => void window.dispatchEvent(new Event('storage')))

      expect(old.closed).toBe(true)
      expect(sockets()).toHaveLength(2)
      expect(last().url).toContain('token=new')

      old.serverClose(4001)
      expect(sockets()).toHaveLength(2)
      expect(localStorage.getItem('agenttel_token')).toBe('new')
      expect(location.href).toBe('http://app.test/slos')
    })

    it('reconnects on focus, without waiting for the backoff or leaving a second try behind', () => {
      setup()
      last().open()
      last().serverClose(1006)
      localStorage.setItem('agenttel_token', 'new')

      act(() => void window.dispatchEvent(new Event('focus')))

      expect(sockets()).toHaveLength(2)
      expect(last().url).toContain('token=new')
      act(() => void vi.advanceTimersByTime(60_000))
      expect(sockets()).toHaveLength(2)
    })

    it('stays connected when focus finds the same token', () => {
      const { invalidate } = setup()
      last().open()

      act(() => void window.dispatchEvent(new Event('focus')))
      act(() => void window.dispatchEvent(new Event('storage')))

      expect(sockets()).toHaveLength(1)
      expect(last().closed).toBe(false)
      expect(invalidate).not.toHaveBeenCalled()
    })
  })

  describe('refetching', () => {
    const keys = (invalidate: ReturnType<typeof setup>['invalidate']) => invalidate.mock.calls.map(([f]) => f?.queryKey)

    it("doesn't refetch on the first connection", () => {
      const { invalidate } = setup()
      last().open()
      expect(invalidate).not.toHaveBeenCalled()
    })

    it('refetches the live queries once on reconnect, and tells the mode chip', () => {
      const chip = vi.fn()
      window.addEventListener('agenttel:ws', chip)
      const { invalidate } = setup()
      last().open()

      last().serverClose(1013)
      act(() => void vi.advanceTimersByTime(1000))
      expect(invalidate).not.toHaveBeenCalled()
      last().open()

      // Core's keys, then any the build's registry adds that core doesn't have (an extension's own pages)
      const core = [['agents'], ['slos'], ['proposals'], ['agent-insights'], ['services'], ['approvals'], ['audit'], ['notifications', 'inbox']]
      const added = extensions.liveQueries.map(q => q.queryKey).filter(k => !core.some(c => JSON.stringify(c) === JSON.stringify(k)))
      expect(keys(invalidate)).toEqual([...core, ...added])
      expect((chip.mock.calls[0]![0] as CustomEvent).detail).toEqual({ type: 'ws_reconnected' })
      window.removeEventListener('agenttel:ws', chip)
    })

    it('refetches when the socket comes back with a new token', () => {
      const { invalidate } = setup()
      last().open()
      localStorage.setItem('agenttel_token', 'new')
      last().serverClose(4001)

      last().open()

      expect(keys(invalidate)).toContainEqual(['slos'])
    })

    it('refetches when the first try failed: events went out before it opened', () => {
      const { invalidate } = setup()
      last().serverClose(1006)
      act(() => void vi.advanceTimersByTime(1000))

      last().open()

      expect(keys(invalidate)).toContainEqual(['slos'])
    })
  })

  describe("an agent's new row", () => {
    const send = (type: string) => act(() => last().onmessage?.({ data: JSON.stringify({ type, data: {}, timestamp: '' }) }))
    const page = { data: [], meta: { total: 12, limit: 10, offset: 0, has_more: true, next_cursor: 'c1' } }

    it('refreshes the audit queries, but not a list read past its first page or loading its next one', () => {
      const { qc } = setup()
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

  it("doesn't reconnect or sign in after the page has gone", () => {
    const { unmount } = setup()
    const socket = last()
    socket.open()

    unmount()
    socket.serverClose(4001)
    act(() => void vi.advanceTimersByTime(60_000))

    expect(socket.closed).toBe(true)
    expect(sockets()).toHaveLength(1)
    expect(location.href).toBe('http://app.test/slos')
  })
})
