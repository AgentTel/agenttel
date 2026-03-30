import { describe, it, expect } from 'vitest'
import { cn } from '../utils'

describe('cn', () => {
  it('merges class strings', () => {
    expect(cn('foo', 'bar')).toBe('foo bar')
  })

  it('filters false values', () => {
    expect(cn('foo', false, 'bar')).toBe('foo bar')
  })

  it('filters null values', () => {
    expect(cn('foo', null, 'bar')).toBe('foo bar')
  })

  it('filters undefined values', () => {
    expect(cn('foo', undefined, 'bar')).toBe('foo bar')
  })

  it('returns empty string for no args', () => {
    expect(cn()).toBe('')
  })

  it('handles single class', () => {
    expect(cn('foo')).toBe('foo')
  })

  it('filters all falsy together', () => {
    expect(cn(false, null, undefined)).toBe('')
  })
})
