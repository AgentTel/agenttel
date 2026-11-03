import { describe, it, expect } from 'vitest'
import { Activity, Target } from 'lucide-react'
import { mergeExtensions } from '../merge'
import type { AgentMeta } from '../types'

function meta(id: string, order: number): AgentMeta {
  return { id, type: id, label: id, abbr: id, color: '#000000', badgeClass: '', icon: Target, order }
}

const Page = () => null

describe('mergeExtensions', () => {
  it('returns every slot empty when given nothing', () => {
    const ext = mergeExtensions()
    expect(ext.routes).toEqual([])
    expect(ext.agentMeta).toEqual([])
    expect(ext.agentPages).toEqual({})
    expect(ext.searchGroups).toEqual([])
    expect(ext.liveQueries).toEqual([])
    expect(ext.chatSuggestions).toEqual([])
    expect(ext.chat).toEqual({})
  })

  it('concatenates lists and sorts agents by order', () => {
    const ext = mergeExtensions(
      { agentMeta: [meta('b', 40)], routes: [{ path: '/b', element: null }] },
      { agentMeta: [meta('a', 10)], routes: [{ path: '/a', element: null }] },
    )
    expect(ext.agentMeta.map(m => m.id)).toEqual(['a', 'b'])
    expect(ext.routes.map(r => r.path)).toEqual(['/b', '/a'])
  })

  it('merges records from different parts', () => {
    const ext = mergeExtensions({ agentPages: { a: Page } }, { agentPages: { b: Page } })
    expect(Object.keys(ext.agentPages)).toEqual(['a', 'b'])
  })

  it.each([
    ['agentPages', { agentPages: { a: Page } }],
    ['agentMeta', { agentMeta: [meta('a', 10)] }],
    ['agentDetailTabs', { agentDetailTabs: [{ id: 't', label: 'T', icon: Activity, Component: Page }] }],
    ['routes', { routes: [{ path: '/a', element: null }] }],
    ['searchGroups', { searchGroups: [{ id: 'g', label: 'G', badge: 'G', icon: null, useMatches: () => ({ matches: [], isLoading: false }), showAllPath: '/g' }] }],
  ])('refuses a %s key defined twice', (slot, part) => {
    expect(() => mergeExtensions(part, part)).toThrow(`"${slot}"`)
  })
})
