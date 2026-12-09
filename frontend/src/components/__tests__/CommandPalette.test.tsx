import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { SearchGroup, SearchMatch } from '../../extensions/types'

// A registry with one search group, as an extension declares it: the palette
// knows nothing about what the records are.
const { group } = vi.hoisted(() => ({
  group: { current: null as unknown as SearchGroup },
}))
vi.mock('@extensions', () => ({
  extensions: {
    routes: [], navItems: [], agentMeta: [], agentPages: {}, agentDetailTabs: [], homeAgentCards: {},
    settingsTabs: [], chat: {}, entityActions: {},
    get searchGroups() {
      return [group.current]
    },
  },
}))
vi.mock('../../contexts/ChatPanelContext', () => ({ useChatPanel: () => ({ open: vi.fn() }) }))

import { api } from '../../api/client'
import { CommandPaletteProvider } from '../../contexts/CommandPaletteContext'
import { CommandPalette } from '../CommandPalette'

const match = (n: number): SearchMatch => ({ id: `w${n}`, title: `Widget outage ${n}`, keywords: ['checkout'], to: `/widgets/w${n}` })

function makeGroup(result: ReturnType<SearchGroup['useMatches']>, seen: { query?: string; enabled?: boolean } = {}): SearchGroup {
  return {
    id: 'widgets', label: 'Widgets', badge: 'Widget', icon: null, showAllPath: '/widgets',
    useMatches: (query, enabled) => {
      seen.query = query
      seen.enabled = enabled
      return result
    },
  }
}

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>
}

async function search(text: string) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <CommandPaletteProvider>
          <CommandPalette />
        </CommandPaletteProvider>
        <Routes><Route path="*" element={<Where />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  fireEvent.keyDown(document, { key: 'k', metaKey: true })
  await userEvent.type(await screen.findByPlaceholderText('Search pages, agents, services and SLOs…'), text)
}

describe('CommandPalette search groups', () => {
  beforeEach(() => {
    // cmdk measures and scrolls its list; jsdom does neither
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
    Element.prototype.scrollIntoView = () => {}
    vi.spyOn(api, 'listServices').mockResolvedValue([])
    vi.spyOn(api, 'listSlos').mockResolvedValue([])
  })
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("shows an extension's matches under its heading, with its badge, and opens one", async () => {
    const seen: { query?: string; enabled?: boolean } = {}
    group.current = makeGroup({ matches: [match(1)], isLoading: false }, seen)
    await search('Check')

    expect(await screen.findByText('Widget outage 1')).toBeInTheDocument()
    expect(screen.getByText('Widgets')).toBeInTheDocument()
    expect(screen.getByText('Widget')).toBeInTheDocument()
    expect(seen).toEqual({ query: 'check', enabled: true })

    await userEvent.click(screen.getByText('Widget outage 1'))
    expect(screen.getByTestId('where')).toHaveTextContent('/widgets/w1')
  })

  it('shows the first three and "Show all" with the total', async () => {
    group.current = makeGroup({ matches: [1, 2, 3, 4].map(match), isLoading: false })
    await search('check')

    expect(await screen.findByText('Show all 4 widgets')).toBeInTheDocument()
    expect(screen.queryByText('Widget outage 4')).not.toBeInTheDocument()
    await userEvent.click(screen.getByText('Show all 4 widgets'))
    expect(screen.getByTestId('where')).toHaveTextContent('/widgets')
  })

  it("takes the group's total when it returned only the first matches", async () => {
    group.current = makeGroup({ matches: [1, 2, 3].map(match), total: 40, isLoading: false })
    await search('check')
    expect(await screen.findByText('Show all 40 widgets')).toBeInTheDocument()
  })

  it('says it is searching while only the group is loading', async () => {
    group.current = makeGroup({ matches: [], isLoading: true })
    await search('check')
    await waitFor(() => expect(api.listSlos).toHaveBeenCalled())
    await new Promise(r => setTimeout(r, 50))
    expect(screen.getByText('Searching...')).toBeInTheDocument()
  })

  it("doesn't ask the group before three characters", async () => {
    const seen: { query?: string; enabled?: boolean } = {}
    group.current = makeGroup({ matches: [match(1)], isLoading: false }, seen)
    await search('ch')
    await new Promise(r => setTimeout(r, 350))
    expect(seen.enabled).toBe(false)
    expect(screen.queryByText('Widget outage 1')).not.toBeInTheDocument()
  })
})
