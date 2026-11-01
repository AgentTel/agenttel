import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { useChat } from '../useChat'

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
}

afterEach(() => vi.unstubAllGlobals())

describe('useChat', () => {
  it('sends only the latest messages, so a long conversation stays within the API limit', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ data: { reply: 'ok', sources: [] } })))
    vi.stubGlobal('fetch', fetchMock)
    const { result } = renderHook(() => useChat(), { wrapper })

    act(() => {
      for (let i = 0; i < 70; i++) {
        result.current.addMessage({ role: 'user', content: `message ${i}`, timestamp: new Date().toISOString() })
      }
    })
    await waitFor(() => expect(result.current.messages).toHaveLength(70))
    act(() => result.current.sendMessage('one more'))

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce())
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    const { history } = JSON.parse(init.body as string)
    expect(history).toHaveLength(50)
    expect(history[49].content).toBe('message 69')
  })
})
