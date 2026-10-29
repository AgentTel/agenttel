import { describe, it, expect, vi, beforeEach } from 'vitest'

const sonner = vi.hoisted(() => {
  const toast = Object.assign(vi.fn(), { error: vi.fn() })
  return { toast }
})
vi.mock('sonner', () => sonner)

import { toastDone, toastFailed } from '../toast'

describe('toasts', () => {
  beforeEach(() => vi.clearAllMocks())

  it('offers Undo, with time to reach it', () => {
    const undo = vi.fn()
    toastDone('Accepted 2 SLOs', { undo })
    const [message, options] = sonner.toast.mock.calls[0]!
    expect(message).toBe('Accepted 2 SLOs')
    expect(options.action.label).toBe('Undo')
    options.action.onClick()
    expect(undo).toHaveBeenCalledOnce()
    expect(options.duration).toBeGreaterThan(4000)
  })

  it('has no Undo when nothing can be undone', () => {
    toastDone('Copied')
    expect(sonner.toast.mock.calls[0]![1].action).toBeUndefined()
  })

  it('reports a failure with what to try', () => {
    toastFailed("Couldn't accept the SLOs", 'Try again.')
    expect(sonner.toast.error).toHaveBeenCalledWith("Couldn't accept the SLOs", { description: 'Try again.' })
  })
})
