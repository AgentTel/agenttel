import { describe, it, expect } from 'vitest'
import { toast } from '../Toast'

describe('Toast', () => {
  it('exports toast from sonner', () => {
    expect(toast).toBeDefined()
    expect(typeof toast.success).toBe('function')
    expect(typeof toast.error).toBe('function')
    expect(typeof toast.info).toBe('function')
  })
})
