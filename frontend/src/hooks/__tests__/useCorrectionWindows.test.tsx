import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { ResponseError, type CorrectionWindowInfo } from '../../api/client'

const { createCorrectionWindow, removeCorrectionWindow, toastDone, toastFailed } = vi.hoisted(() => ({
  createCorrectionWindow: vi.fn(),
  removeCorrectionWindow: vi.fn(),
  toastDone: vi.fn(),
  toastFailed: vi.fn(),
}))
vi.mock('../../api/client', async importOriginal => {
  const actual = await importOriginal<typeof import('../../api/client')>()
  return { ...actual, api: { ...actual.api, createCorrectionWindow, removeCorrectionWindow } }
})
vi.mock('@/ui/toast', () => ({ toastDone, toastFailed }))

import { useCreateCorrectionWindow, useRemoveCorrectionWindow } from '../useSloAgent'

const WINDOW: CorrectionWindowInfo = {
  id: 'w1',
  slo_id: 's1',
  start: '2026-11-03T02:00:00Z',
  end: '2026-11-03T04:00:00Z',
  reason: 'Planned database upgrade',
  created_by: 'alice',
  created_at: '2026-11-03T05:00:00Z',
}

/** What both change: the budget, its history, the corrections, and every screen with a budget on it. */
const REFRESHED = [['slo-budget', 's1'], ['slo-budget-history', 's1'], ['slo-correction-windows', 's1'], ['slos'], ['services'], ['agent-insights']]

function setup<T>(hook: () => T) {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } })
  const invalidated = vi.spyOn(client, 'invalidateQueries')
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const { result } = renderHook(hook, { wrapper })
  return { result, invalidated }
}

describe('correction windows (mock 3d)', () => {
  beforeEach(() => vi.clearAllMocks())

  it('adds one, says so, and refreshes the budget and everything that shows it', async () => {
    createCorrectionWindow.mockResolvedValue(WINDOW)
    const { result, invalidated } = setup(() => useCreateCorrectionWindow('s1'))
    result.current.mutate({ start: WINDOW.start, end: WINDOW.end, reason: WINDOW.reason })
    await waitFor(() => expect(toastDone).toHaveBeenCalledWith('Correction added. Recorded in the audit log.'))
    for (const queryKey of REFRESHED) expect(invalidated).toHaveBeenCalledWith({ queryKey })
  })

  it("leaves a refusal to the dialog: no toast, and the hook's error carries the route's words", async () => {
    createCorrectionWindow.mockRejectedValue(new ResponseError(422, 'This overlaps a correction already on this SLO.'))
    const { result } = setup(() => useCreateCorrectionWindow('s1'))
    result.current.mutate({ start: WINDOW.start, end: WINDOW.end, reason: WINDOW.reason })
    await waitFor(() => expect(result.current.error?.message).toBe('This overlaps a correction already on this SLO.'))
    expect(toastFailed).not.toHaveBeenCalled()
  })

  it('removes one, says so, and refreshes the budget and everything that shows it', async () => {
    removeCorrectionWindow.mockResolvedValue(WINDOW)
    const { result, invalidated } = setup(() => useRemoveCorrectionWindow('s1'))
    result.current.mutate('w1')
    await waitFor(() => expect(toastDone).toHaveBeenCalledWith('Correction removed. Recorded in the audit log.'))
    expect(removeCorrectionWindow).toHaveBeenCalledWith('s1', 'w1')
    for (const queryKey of REFRESHED) expect(invalidated).toHaveBeenCalledWith({ queryKey })
  })

  it('reads a 404 as already removed, by a second click or someone else, and catches the page up', async () => {
    removeCorrectionWindow.mockRejectedValue(new ResponseError(404, 'Correction window w1 not found'))
    const { result, invalidated } = setup(() => useRemoveCorrectionWindow('s1'))
    result.current.mutate('w1')
    await waitFor(() => expect(toastDone).toHaveBeenCalledWith('That correction was already removed.'))
    expect(result.current.isError).toBe(false)
    expect(toastFailed).not.toHaveBeenCalled()
    expect(invalidated).toHaveBeenCalledWith({ queryKey: ['slo-correction-windows', 's1'] })
  })

  it('says why when removing fails, and keeps it', async () => {
    removeCorrectionWindow.mockRejectedValue(new Error('The server didn’t answer in time. It may still be working on this.'))
    const { result } = setup(() => useRemoveCorrectionWindow('s1'))
    result.current.mutate('w1')
    await waitFor(() =>
      expect(toastFailed).toHaveBeenCalledWith("Couldn't remove the correction", 'The server didn’t answer in time. It may still be working on this.'),
    )
    expect(toastDone).not.toHaveBeenCalled()
  })
})
