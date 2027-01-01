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

  describe('agent-page sections', () => {
    const section = (agentId: string, id: string) => ({ agentId, id, label: id, Component: Page })

    it('starts with none', () => {
      expect(mergeExtensions().agentSections).toEqual([])
    })

    it("keeps the parts' order, and each part's own order", () => {
      const ext = mergeExtensions(
        { agentMeta: [meta('b', 10)], agentSections: [section('b', 'two'), section('b', 'one')] },
        { agentMeta: [meta('a', 20)], agentSections: [section('a', 'three'), section('b', 'four')] },
      )
      expect(ext.agentSections).toMatchObject([
        { agentId: 'b', id: 'two' },
        { agentId: 'b', id: 'one' },
        { agentId: 'a', id: 'three' },
        { agentId: 'b', id: 'four' },
      ])
    })

    it('lets two agents use the same id', () => {
      const ext = mergeExtensions({ agentMeta: [meta('a', 10), meta('b', 20)], agentSections: [section('a', 'alerts'), section('b', 'alerts')] })
      expect(ext.agentSections).toMatchObject([
        { agentId: 'a', id: 'alerts' },
        { agentId: 'b', id: 'alerts' },
      ])
    })

    it('refuses the same agent and id twice', () => {
      const part = { agentMeta: [meta('a', 10)], agentSections: [section('a', 'alerts')] }
      expect(() => mergeExtensions(part, { agentSections: [section('a', 'alerts')] })).toThrow(
        'Extension slot "agentSections" defines "a/alerts" twice',
      )
    })

    it.each(['overview', 'decisions', 'activity', 'settings'])("refuses a section with the page's own id %s", id => {
      expect(() => mergeExtensions({ agentMeta: [meta('a', 10)], agentSections: [section('a', id)] })).toThrow(
        `Extension slot "agentSections" uses the page's own tab "${id}"`,
      )
    })

    it('refuses an id a tab on every agent page uses, since both are kept in ?tab=', () => {
      const part = {
        agentMeta: [meta('a', 10)],
        agentDetailTabs: [{ id: 'extra', label: 'Extra', icon: Activity, Component: Page }],
        agentSections: [section('a', 'extra')],
      }
      expect(() => mergeExtensions(part)).toThrow('Extension slot "agentSections" uses "extra", a tab every agent page has')
    })

    it('refuses a section for an agent no part declares', () => {
      expect(() => mergeExtensions({ agentMeta: [meta('a', 10)], agentSections: [section('b', 'alerts')] })).toThrow(
        'Extension slot "agentSections" names "b", an agent no part declares',
      )
    })
  })
})
