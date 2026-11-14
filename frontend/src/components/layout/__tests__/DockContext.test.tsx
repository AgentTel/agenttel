import { afterEach, beforeEach, describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { DockProvider, useDock, useDockedWidth } from '../DockContext'

// A panel docks on the right from 1024 px, where the page beside it keeps 560 px; the page narrows
// by the panel's width. Narrower, the page asks for a sheet instead.

let viewport = 1440
const realMatchMedia = window.matchMedia

beforeEach(() => {
  window.matchMedia = (query: string) =>
    ({
      matches: Number(/min-width:\s*(\d+)px/.exec(query)?.[1] ?? Infinity) <= viewport,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }) as MediaQueryList
})
afterEach(() => {
  window.matchMedia = realMatchMedia
})

function Page({ open }: { open: boolean }) {
  const docked = useDock(open, 420)
  return <p>{docked ? 'docked' : 'sheet'}</p>
}

function Content({ children }: { children: React.ReactNode }) {
  return <div data-margin-right={useDockedWidth()}>{children}</div>
}

function renderAt(width: number, inset: number, open = true) {
  viewport = width
  const tree = (o: boolean) => (
    <DockProvider inset={inset}>
      <Content>
        <Page open={o} />
      </Content>
    </DockProvider>
  )
  const utils = render(tree(open))
  const margin = () => utils.container.firstElementChild?.getAttribute('data-margin-right')
  return { ...utils, margin, reopen: (o: boolean) => utils.rerender(tree(o)) }
}

describe('docking a panel beside the page', () => {
  it('docks where the page keeps 560 px beside it, and the page makes room', () => {
    const { margin } = renderAt(1440, 240)
    expect(screen.getByText('docked')).toBeInTheDocument()
    expect(margin()).toBe('420')
  })

  it('is a sheet where the page would be narrower than that beside the sidebar', () => {
    const { margin } = renderAt(1100, 240)
    expect(screen.getByText('sheet')).toBeInTheDocument()
    expect(margin()).toBe('0')
  })

  it('docks in a narrower window with the sidebar collapsed', () => {
    renderAt(1100, 56)
    expect(screen.getByText('docked')).toBeInTheDocument()
  })

  it('never docks under 1024 px', () => {
    renderAt(1023, 0)
    expect(screen.getByText('sheet')).toBeInTheDocument()
  })

  it('gives the room back when the panel closes', () => {
    const { margin, reopen } = renderAt(1440, 240)
    reopen(false)
    expect(margin()).toBe('0')
    expect(screen.getByText('sheet')).toBeInTheDocument()
  })

  it('needs no provider: a page in a test still knows how wide the window is', () => {
    viewport = 1280
    render(<Page open />)
    expect(screen.getByText('docked')).toBeInTheDocument()
  })
})
