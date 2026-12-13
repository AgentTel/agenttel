import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { api, type AgentInfo, type SloProposalInfo, type SloProposalRisk } from '../../../api/client'
import { formatWhen } from '../../../lib/format'
import { StatusPill } from '@/ui/Pill'
import { WriteAccessProvider } from '@/ui/WriteAccess'
import { DecisionQueue } from '../DecisionQueue'
import { riskRule } from '../ProposalDecision'

// A proposal on under 24 h of data with more than 10% of its budget left reads Provisional, in the
// Warming up pill's tone and dot: the product's first suggestion no longer wears the red Risky chip.

function proposal(over: Partial<SloProposalInfo>): SloProposalInfo {
  const latency = over.slo_type === 'latency'
  return {
    id: 'p',
    objective: 0.999,
    threshold_ms: null,
    statement: '99.9% availability',
    statement_short: '99.9%',
    bad_noun: 'failed requests',
    ...(latency
      ? { objective: 0.99, threshold_ms: 725, statement: '99% of requests under 725 ms', statement_short: '99% under 725 ms', bad_noun: 'slow requests' }
      : {}),
    agent_id: 'slo-agent',
    service_name: 'checkout',
    operation_name: 'POST /payments',
    slo_type: 'availability',
    proposed_target: 0.999,
    reasoning: 'Measured 99.98%.',
    observed_baseline: 0.9998,
    headroom_pct: 0,
    created_at: '2026-12-04T10:20:00Z',
    status: 'pending',
    data_hours: 23,
    provisional: true,
    risk: 'provisional',
    met_pct: 100,
    rechecked_at: null,
    ...over,
  }
}

/** One operation's card: an availability proposal and a latency one, each with its own risk word. */
function card(op: string, availability: SloProposalRisk, latency?: SloProposalRisk): SloProposalInfo[] {
  return [
    proposal({ id: `${op}-a`, operation_name: op, risk: availability }),
    ...(latency ? [proposal({ id: `${op}-l`, operation_name: op, slo_type: 'latency', proposed_target: 725, observed_share: 0.999, risk: latency })] : []),
  ]
}

const AGENTS = [{ id: 'slo-agent', name: 'SLO Agent', status: 'running', last_run: new Date().toISOString() }] as unknown as AgentInfo[]

function setup(proposals: SloProposalInfo[]) {
  vi.spyOn(api, 'listProposalsByStatus').mockResolvedValue(proposals)
  vi.spyOn(api, 'listApprovals').mockResolvedValue([])
  vi.spyOn(api, 'listAgents').mockResolvedValue(AGENTS)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <WriteAccessProvider readOnlyDemo={false} role="operator">
          <DecisionQueue tools />
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const op = (name: string) => `checkout · ${name}`
const riskChips = () => within(screen.getByRole('group', { name: 'Risk' }))

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('Provisional: under 24 h of data, with more than 10% of the budget left', () => {
  it('reads Provisional in the Warming up pill’s tone and dot', async () => {
    setup(card('GET /a', 'provisional'))
    const article = await screen.findByRole('article', { name: op('GET /a') })
    const pill = within(article).getByText('Provisional')
    expect(within(article).queryByText('Risky')).not.toBeInTheDocument()

    render(<StatusPill status="warming_up" />)
    const warmingUp = screen.getByText('Warming up')
    expect(pill.className).toBe(warmingUp.className)
    const dot = pill.querySelector('[aria-hidden="true"]')
    expect(dot).not.toBeNull()
    expect(dot!.className).toBe(warmingUp.querySelector('[aria-hidden="true"]')!.className)
    expect(dot!.className).toContain('border-current')
    expect(dot!.className).not.toContain('bg-current')
  })

  it('keeps each other word in its own tone, with a solid dot', async () => {
    setup([...card('GET /a', 'roomy', 'tight'), ...card('GET /b', 'risky')])
    const a = await screen.findByRole('article', { name: op('GET /a') })
    const b = screen.getByRole('article', { name: op('GET /b') })
    for (const [article, word, tone] of [[a, 'Roomy', 'bg-ok-soft'], [a, 'Tight', 'bg-warn-soft'], [b, 'Risky', 'bg-bad-soft']] as const) {
      const pill = within(article).getByText(word)
      expect(pill.className).toContain(tone)
      expect(pill.querySelector('[aria-hidden="true"]')!.className).toContain('bg-current')
    }
  })

  // A card anchored on a baseline isn't provisional (the flag), though its chip can read Provisional (the risk)
  it('gives the re-check note to a provisional card, and none to a card on a baseline', async () => {
    setup([
      proposal({ id: 'a', operation_name: 'GET /a', provisional: true }),
      proposal({ id: 'b', operation_name: 'GET /b', provisional: false }),
    ])
    const u = userEvent.setup()
    const young = await screen.findByRole('article', { name: op('GET /a') })
    const anchored = screen.getByRole('article', { name: op('GET /b') })
    for (const article of [young, anchored]) {
      expect(within(article).getByText('Provisional')).toBeInTheDocument()
      await u.click(within(article).getByRole('button', { name: 'Evidence' }))
    }
    expect(young).toHaveTextContent(/Data\s*23 h of traffic · provisional: under 24 h, so the agent re-checks it daily/)
    expect(anchored).toHaveTextContent(/Data\s*23 h of traffic/)
    expect(anchored).not.toHaveTextContent('provisional: under 24 h')
    expect(anchored).not.toHaveTextContent('re-checks it daily')
  })

  // The Re-checked row shows on every waiting card, made on a baseline or provisional: it says when the
  // card was last re-checked, or that it hasn't been yet
  it('shows the Re-checked row on every waiting card: when it was last re-checked, or that it hasn’t been yet', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-04T15:00:00Z'))
    const at = '2026-12-04T12:30:00Z'
    setup([
      proposal({ id: 'a', operation_name: 'GET /a', provisional: true }),
      proposal({ id: 'b', operation_name: 'GET /b', provisional: false }),
      proposal({ id: 'c', operation_name: 'GET /c', provisional: true, rechecked_at: at }),
      proposal({ id: 'd', operation_name: 'GET /d', provisional: false, rechecked_at: at }),
    ])
    const u = userEvent.setup()
    const [a, b, c, d] = await Promise.all(['GET /a', 'GET /b', 'GET /c', 'GET /d'].map(name => screen.findByRole('article', { name: op(name) })))
    for (const article of [a!, b!, c!, d!]) await u.click(within(article).getByRole('button', { name: 'Evidence' }))

    const row = (detail: string) => new RegExp(`Re-checked\\s*${detail.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`)
    for (const article of [a!, b!]) expect(article).toHaveTextContent(row('Not yet. The agent re-checks waiting proposals daily.'))
    for (const article of [c!, d!]) {
      expect(article).toHaveTextContent(row(formatWhen(at)))
      expect(article).not.toHaveTextContent('Not yet.')
    }
    // A card made on a baseline, re-checked: no re-check note, and its chip as its risk says
    expect(d).not.toHaveTextContent('provisional: under 24 h')
    expect(within(d!).getByText('Provisional')).toBeInTheDocument()
    expect(c).toHaveTextContent('provisional: under 24 h, so the agent re-checks it daily')
  })

  // On a card with two proposals, when the card was last re-checked is the later of their re-checks
  it('says when a card with two proposals was last re-checked: the later of their re-checks', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-04T15:00:00Z'))
    const earlier = '2026-12-02T09:00:00Z'
    const later = '2026-12-04T12:30:00Z'
    const pair = (name: string, availability: string | null, latency: string | null) => [
      proposal({ id: `${name}-a`, operation_name: name, rechecked_at: availability }),
      proposal({ id: `${name}-l`, operation_name: name, slo_type: 'latency', proposed_target: 725, observed_share: 0.999, rechecked_at: latency }),
    ]
    setup([...pair('GET /a', earlier, later), ...pair('GET /b', later, earlier), ...pair('GET /c', null, later)])
    const u = userEvent.setup()
    const cards = await Promise.all(['GET /a', 'GET /b', 'GET /c'].map(name => screen.findByRole('article', { name: op(name) })))
    expect(formatWhen(earlier)).not.toBe(formatWhen(later))
    for (const article of cards) {
      await u.click(within(article).getByRole('button', { name: 'Evidence' }))
      expect(article).toHaveTextContent(new RegExp(`Re-checked\\s*${formatWhen(later)}`))
      expect(article).not.toHaveTextContent(formatWhen(earlier))
      expect(article).not.toHaveTextContent('Not yet.')
    }
  })

  // The backtest path also covers a card with no budget to read; a share always has one
  it('states the rule on both paths: with a share, and on the hourly backtest', async () => {
    expect(riskRule({ observed_share: 0.999 })).toBe(
      'Roomy: at least half the error budget left on recent traffic, with enough requests to judge. Tight: less than that. Risky: 10% or less. Provisional: under 24 h of data, with more than 10% of the budget left.',
    )
    expect(riskRule({ observed_share: null })).toBe(
      'Roomy: within target in 99% of past hours or more, with at least half the error budget left. Tight: within target in 95% of past hours or more. Risky: less, or 10% of the budget or less. Provisional: under 24 h of data, with more than 10% of the budget left or none to read.',
    )
    expect(riskRule({})).toBe(riskRule({ observed_share: null }))

    setup(card('GET /a', 'provisional', 'provisional'))
    const article = await screen.findByRole('article', { name: op('GET /a') })
    const [availability, latency] = within(article).getAllByText('Provisional')
    expect(availability!.closest('[title]')).toHaveAttribute('title', riskRule({ observed_share: null }))
    expect(latency!.closest('[title]')).toHaveAttribute('title', riskRule({ observed_share: 0.999 }))
    await userEvent.setup().click(within(article).getByRole('button', { name: 'Evidence' }))
    expect(article).toHaveTextContent(/Availability risk words\s*Roomy: within target in 99% of past hours or more/)
    expect(article).toHaveTextContent(/Latency risk words\s*Roomy: at least half the error budget left on recent traffic/)
    expect(article).not.toHaveTextContent('or under 24 h of data')
  })

  it('lists the risk filter in the order a card’s word ranks, Provisional between Tight and Roomy, and filters by it', async () => {
    setup([...card('GET /a', 'provisional'), ...card('GET /b', 'roomy'), ...card('GET /c', 'risky'), ...card('GET /d', 'provisional', 'provisional')])
    await screen.findByRole('article', { name: op('GET /a') })
    expect(riskChips().getAllByRole('button').map(b => b.textContent)).toEqual(['Any risk', 'Risky', 'Tight', 'Provisional', 'Roomy'])

    await userEvent.setup().click(riskChips().getByRole('button', { name: 'Provisional' }))

    expect(riskChips().getByRole('button', { name: 'Provisional' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getAllByRole('article')).toEqual([screen.getByRole('article', { name: op('GET /a') }), screen.getByRole('article', { name: op('GET /d') })])
    expect(screen.getByRole('button', { name: 'Accept 3…' })).toBeInTheDocument()
  })

  // Availability is always first on a card: each pair is tried both ways round
  it.each<[SloProposalRisk, SloProposalRisk, string]>([
    ['risky', 'tight', 'Risky'],
    ['tight', 'risky', 'Risky'],
    ['risky', 'provisional', 'Risky'],
    ['provisional', 'risky', 'Risky'],
    ['tight', 'provisional', 'Tight'],
    ['provisional', 'tight', 'Tight'],
    ['provisional', 'roomy', 'Provisional'],
    ['roomy', 'provisional', 'Provisional'],
    ['roomy', 'roomy', 'Roomy'],
  ])('ranks a card with %s and %s as %s', async (availability, latency, word) => {
    setup(card('GET /a', availability, latency))
    await screen.findByRole('article', { name: op('GET /a') })
    const u = userEvent.setup()

    await u.click(riskChips().getByRole('button', { name: word }))
    expect(screen.getByRole('article', { name: op('GET /a') })).toBeInTheDocument()
    for (const other of ['Risky', 'Tight', 'Roomy', 'Provisional'].filter(w => w !== word)) {
      await u.click(riskChips().getByRole('button', { name: other }))
      expect(screen.queryByRole('article')).not.toBeInTheDocument()
    }
  })

  it('leaves Provisional operations unticked in Accept N…, with the Risky ones', async () => {
    setup([...card('GET /a', 'provisional', 'provisional'), ...card('GET /b', 'roomy', 'tight'), ...card('GET /c', 'risky'), ...card('GET /d', 'tight', 'provisional')])
    await screen.findByRole('article', { name: op('GET /a') })
    const u = userEvent.setup()
    await u.click(screen.getByRole('button', { name: 'Accept 7…' }))
    const dialog = await screen.findByRole('dialog', { name: 'Accept 7 proposals?' })

    const first = within(within(dialog).getByRole('region', { name: /Check these first/ }))
    expect(first.getAllByRole('checkbox').map(c => c.getAttribute('id'))).toEqual([
      'accept-slo-agent|checkout|GET /a',
      'accept-slo-agent|checkout|GET /c',
      'accept-slo-agent|checkout|GET /d',
    ])
    for (const name of ['GET /a', 'GET /c', 'GET /d']) expect(first.getByRole('checkbox', { name: op(name) })).not.toBeChecked()
    expect(first.getByText('Provisional')).toBeInTheDocument()
    const ready = within(within(dialog).getByRole('region', { name: 'Ready to create' }))
    expect(ready.getAllByRole('checkbox').map(c => c.getAttribute('id'))).toEqual(['accept-slo-agent|checkout|GET /b'])
    expect(ready.getByRole('checkbox', { name: op('GET /b') })).toBeChecked()
    expect(within(dialog).getByRole('button', { name: 'Create 2 SLOs' })).toBeInTheDocument()
  })

  // A Risky proposal always holds its card back, as Risky outranks every word: a Provisional one does too,
  // though Tight outranks it and the card reads Tight
  it.each<[SloProposalRisk, SloProposalRisk]>([
    ['tight', 'provisional'],
    ['provisional', 'tight'],
  ])('holds back a card with %s and %s in Accept N…, though it reads Tight', async (availability, latency) => {
    setup([...card('GET /a', availability, latency), ...card('GET /b', 'tight')])
    const article = await screen.findByRole('article', { name: op('GET /a') })
    expect(within(article).getAllByText(/^(Tight|Provisional)$/).map(e => e.textContent)).toEqual(
      [availability, latency].map(w => (w === 'tight' ? 'Tight' : 'Provisional')),
    )
    await userEvent.setup().click(screen.getByRole('button', { name: 'Accept 3…' }))
    const dialog = await screen.findByRole('dialog', { name: 'Accept 3 proposals?' })

    const first = within(within(dialog).getByRole('region', { name: /Check these first/ }))
    expect(first.getByRole('checkbox', { name: op('GET /a') })).not.toBeChecked()
    expect(first.getByText('Tight')).toBeInTheDocument()
    const ready = within(within(dialog).getByRole('region', { name: 'Ready to create' }))
    expect(ready.getByRole('checkbox', { name: op('GET /b') })).toBeChecked()
    expect(within(dialog).getByRole('button', { name: 'Create 1 SLO' })).toBeInTheDocument()
  })

  it('says a Provisional filter left proposals out of Accept N…', async () => {
    setup([...card('GET /a', 'provisional'), ...card('GET /b', 'roomy')])
    await screen.findByRole('article', { name: op('GET /a') })
    const u = userEvent.setup()
    await u.click(riskChips().getByRole('button', { name: 'Provisional' }))
    await u.click(screen.getByRole('button', { name: 'Accept 1…' }))
    const dialog = await screen.findByRole('dialog', { name: 'Accept 1 proposal?' })
    expect(dialog).toHaveTextContent('Filtered: provisional only. 1 other proposal is not included.')
    expect(within(dialog).getByRole('checkbox', { name: op('GET /a') })).not.toBeChecked()
  })
})
