import { act, renderHook } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// A registry whose screens read a query that its own live events change
vi.mock('@extensions', () => ({
  extensions: {
    liveQueries: [
      { queryKey: ['runbooks'], refreshOn: (t: string) => t.startsWith('runbook') },
      { queryKey: ['notifications', 'inbox'], refreshOn: (t: string) => t === 'runbook_failed' },
    ],
  },
}))

import { useWebSocket } from '../useWebSocket'

class FakeSocket {
  static last: FakeSocket
  onopen: (() => void) | null = null
  onmessage: ((e: { data: string }) => void) | null = null
  onclose: ((e: { code: number }) => void) | null = null
  onerror: (() => void) | null = null
  constructor(readonly url: string) {
    FakeSocket.last = this
  }
  close() {}
}

describe("useWebSocket and the registry's live queries", () => {
  beforeEach(() => {
    vi.stubGlobal('WebSocket', FakeSocket)
    vi.spyOn(console, 'log').mockImplementation(() => {})
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  function setup() {
    const qc = new QueryClient()
    const invalidate = vi.spyOn(qc, 'invalidateQueries')
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    renderHook(() => useWebSocket(), { wrapper })
    act(() => FakeSocket.last.onopen?.())
    return { keys: () => invalidate.mock.calls.map(([f]) => f?.queryKey) }
  }

  const send = (type: string) => act(() => FakeSocket.last.onmessage?.({ data: JSON.stringify({ type, data: {}, timestamp: '' }) }))

  it('refreshes what an event changes, and nothing for an event it ignores', () => {
    const { keys } = setup()
    send('runbook_failed')
    expect(keys()).toEqual([['runbooks'], ['notifications', 'inbox']])
    send('something_else')
    expect(keys()).toHaveLength(2)
  })

  it("refreshes the registry's queries after a reconnect too, each key once", () => {
    const { keys } = setup()
    act(() => FakeSocket.last.onclose?.({ code: 1013 }))
    act(() => void vi.advanceTimersByTime(1000))
    act(() => FakeSocket.last.onopen?.())
    expect(keys()).toContainEqual(['runbooks'])
    expect(keys().filter(k => JSON.stringify(k) === '["notifications","inbox"]')).toHaveLength(1)
  })
})
