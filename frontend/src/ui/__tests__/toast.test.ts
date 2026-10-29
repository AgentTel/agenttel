import { describe, it, expect, vi, beforeEach } from 'vitest'

const sonner = vi.hoisted(() => {
  const toast = Object.assign(vi.fn(), { error: vi.fn() })
  return { toast }
})
vi.mock('sonner', () => sonner)

import { toastDone, toastFailed, toastRefused } from '../toast'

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

  it('explains a refused write in plain words', () => {
    toastRefused('read_only_demo', 'This is a read-only demo')
    expect(sonner.toast.error).toHaveBeenCalledWith("That isn't available in the live demo", {
      description: 'This is a read-only demo. Run AgentTel yourself to try it.',
    })
    toastRefused('forbidden_role', 'Requires role: operator, admin')
    expect(sonner.toast.error).toHaveBeenLastCalledWith("You can't change this", { description: 'Requires role: operator, admin' })
  })
})
