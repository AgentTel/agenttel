import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { Button } from '../Button'
import { DecisionCard } from '../DecisionCard'
import { WriteAccessProvider, writeAccess, type WriteAccessInput } from '../WriteAccess'

function as(input: Partial<WriteAccessInput>, ui: ReactNode) {
  return render(
    <WriteAccessProvider readOnlyDemo={false} role="operator" {...input}>
      {ui}
    </WriteAccessProvider>,
  )
}

describe('writeAccess', () => {
  it('lets operators and admins act, and no one in the demo', () => {
    expect(writeAccess({ readOnlyDemo: false, role: 'operator' }).check()).toEqual({ allowed: true })
    expect(writeAccess({ readOnlyDemo: false, role: null }).check('admin')).toEqual({ allowed: true })
    expect(writeAccess({ readOnlyDemo: false, role: 'viewer' }).check()).toEqual({ allowed: false, reason: 'viewer' })
    expect(writeAccess({ readOnlyDemo: false, role: 'operator' }).check('admin')).toEqual({ allowed: false, reason: 'admin' })
    expect(writeAccess({ readOnlyDemo: true, role: 'admin' }).check()).toEqual({ allowed: false, reason: 'demo' })
  })

  it("uses the server's quickstart link, else the README's", () => {
    expect(writeAccess({ readOnlyDemo: true, role: null, quickstartUrl: 'https://example.test/start' }).quickstartUrl).toBe('https://example.test/start')
    expect(writeAccess({ readOnlyDemo: true, role: null }).quickstartUrl).toMatch(/#quick-start$/)
  })
})

describe('Button write', () => {
  it('acts for someone who can', async () => {
    const onClick = vi.fn()
    as({}, <Button write onClick={onClick}>Accept SLO</Button>)
    await userEvent.click(screen.getByRole('button', { name: 'Accept SLO' }))
    expect(onClick).toHaveBeenCalledOnce()
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('explains in the live demo, with the way to run it, and does nothing', async () => {
    const onClick = vi.fn()
    as({ readOnlyDemo: true }, <Button write onClick={onClick}>Accept SLO</Button>)
    const button = screen.getByRole('button', { name: 'Accept SLO' })
    expect(button).toBeEnabled()
    await userEvent.click(button)
    expect(onClick).not.toHaveBeenCalled()
    const note = screen.getByRole('status')
    expect(note).toHaveTextContent("Accept SLO isn't available. This is a read-only demo.")
    expect(screen.getByRole('link', { name: /Run it yourself in a few minutes/ })).toHaveAttribute('href', expect.stringContaining('quick-start'))
    expect(button).toHaveFocus()
  })

  it('tells a viewer to ask an admin', async () => {
    as({ role: 'viewer' }, <Button write>Change target</Button>)
    await userEvent.click(screen.getByRole('button', { name: 'Change target' }))
    expect(screen.getByRole('status')).toHaveTextContent('You have view-only access. Ask an admin to make you an operator.')
    expect(screen.queryByRole('link')).not.toBeInTheDocument()
  })

  it.each(['operator', 'viewer'])("tells a %s when only an admin can", async (role) => {
    as({ role }, <Button write="admin">Save policy</Button>)
    await userEvent.click(screen.getByRole('button', { name: 'Save policy' }))
    expect(screen.getByRole('status')).toHaveTextContent('Only an admin can change this.')
  })

  it('leaves a button that only reads alone', async () => {
    const onClick = vi.fn()
    as({ readOnlyDemo: true }, <Button onClick={onClick}>Evidence</Button>)
    await userEvent.click(screen.getByRole('button', { name: 'Evidence' }))
    expect(onClick).toHaveBeenCalledOnce()
  })
})

describe('DecisionCard in the live demo', () => {
  afterEach(() => vi.restoreAllMocks())

  it('sends no write when its actions are clicked, and keeps the evidence open', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}'))
    const write = () => void fetch('/api/approvals/1', { method: 'POST' })
    as(
      { readOnlyDemo: true },
      <DecisionCard
        agent="SLO agent"
        title="Add 2 SLOs for checkout"
        evidence={[{ term: 'Baseline', detail: '99.95%' }]}
        accept={{ label: 'Accept 2 SLOs', onClick: write }}
        secondary={{ label: 'Change target', onClick: write }}
        notNow={[{ label: 'Ask again in 7 days', onSelect: write }]}
      />,
    )
    for (const name of ['Accept 2 SLOs', 'Change target', 'Not now']) {
      await userEvent.click(screen.getByRole('button', { name }))
      expect(screen.getByRole('status')).toHaveTextContent(`${name} isn't available.`)
    }
    expect(screen.queryByRole('menuitem')).not.toBeInTheDocument()
    expect(fetchSpy).not.toHaveBeenCalled()

    await userEvent.click(screen.getByRole('button', { name: 'Evidence' }))
    expect(screen.getByText('Baseline')).toBeInTheDocument()
  })
})

describe('Button bare', () => {
  it('keeps only its own classes', () => {
    as({}, <Button bare className="mine">Go</Button>)
    expect(screen.getByRole('button', { name: 'Go' })).toHaveAttribute('class', 'mine')
  })

  it('explains without submitting its form or opening the row around it', async () => {
    const submit = vi.fn((e: React.FormEvent) => e.preventDefault())
    const row = vi.fn()
    as(
      { role: 'viewer' },
      <div onClick={row}>
        <form onSubmit={submit}>
          <Button bare write type="submit" className="mine">Save</Button>
        </form>
      </div>,
    )
    const button = screen.getByRole('button', { name: 'Save' })
    expect(button).toHaveClass('mine')
    await userEvent.click(button)
    await userEvent.click(await screen.findByText(/You have view-only access/))
    expect(submit).not.toHaveBeenCalled()
    expect(row).not.toHaveBeenCalled()
  })
})
