import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { SloStatusCode } from '@/api/client'
import { StatusBar, cellLabel, statusCells, type StatusBarSegment } from '../StatusBar'

const H = 3_600_000
// Local time, so the labels read the same in any time zone
const FROM = new Date(2026, 9, 21, 0, 0)
const at = (hours: number) => new Date(FROM.getTime() + hours * H)
const seg = (fromH: number, toH: number, status: SloStatusCode, avg_sli: number | null = null): StatusBarSegment => ({
  start: at(fromH).toISOString(),
  end: at(toH).toISOString(),
  status,
  avg_sli,
})

describe('statusCells', () => {
  it('splits the range into equal slices', () => {
    const cells = statusCells([], FROM, at(24), 4)
    expect(cells.map(c => [c.start.getTime(), c.end.getTime()])).toEqual([
      [at(0).getTime(), at(6).getTime()],
      [at(6).getTime(), at(12).getTime()],
      [at(12).getTime(), at(18).getTime()],
      [at(18).getTime(), at(24).getTime()],
    ])
  })

  it('defaults to sixty slices, and none for an empty range', () => {
    expect(statusCells([], FROM, at(24 * 90))).toHaveLength(60)
    expect(statusCells([], FROM, FROM)).toEqual([])
    expect(statusCells([], at(5), FROM)).toEqual([])
  })

  it('gives each slice the worst status that overlaps it', () => {
    const cells = statusCells(
      [seg(0, 5, 'healthy'), seg(5, 7, 'breached'), seg(7, 12, 'warming_up'), seg(11, 13, 'at_risk'), seg(13, 24, 'healthy')],
      FROM,
      at(24),
      4,
    )
    // A one-hour breach colours its whole slice: it is never averaged away
    expect(cells.map(c => c.status)).toEqual(['breached', 'breached', 'at_risk', 'healthy'])
  })

  it('draws a slice no segment touches as no data, never green', () => {
    const cells = statusCells([seg(12, 24, 'healthy', 0.999)], FROM, at(24), 4)
    expect(cells.map(c => c.status)).toEqual(['no_data', 'no_data', 'healthy', 'healthy'])
    expect(cells[0]?.sli).toBeNull()
  })

  it('gives a partly covered slice the worst of what is there', () => {
    const cells = statusCells([seg(3, 6, 'healthy', 0.99), seg(6, 8, 'no_data')], FROM, at(24), 4)
    expect(cells[0]?.status).toBe('healthy')
    expect(cells[1]?.status).toBe('no_data')
  })

  it('ignores a segment that only touches the slice edge', () => {
    const cells = statusCells([seg(0, 6, 'breached')], FROM, at(24), 4)
    expect(cells[1]?.status).toBe('no_data')
  })

  it('averages the SLI by how long each segment overlaps the slice', () => {
    const cells = statusCells([seg(0, 4, 'healthy', 0.99), seg(4, 8, 'at_risk', 0.96), seg(8, 12, 'no_data')], FROM, at(24), 4)
    // 4 h at 0.99 and 2 h at 0.96 in the first slice; 2 h at 0.96 in the second, the no-data hours don't count
    expect(cells[0]?.sli).toBeCloseTo(0.98, 10)
    expect(cells[1]?.sli).toBeCloseTo(0.96, 10)
    expect(cells[2]?.sli).toBeNull()
  })

  it('takes segments in any order', () => {
    const cells = statusCells([seg(12, 24, 'at_risk'), seg(0, 12, 'healthy')], FROM, at(24), 2)
    expect(cells.map(c => c.status)).toEqual(['healthy', 'at_risk'])
  })
})

describe('cellLabel', () => {
  it('names the slice, its status and its SLI', () => {
    const [cell] = statusCells([seg(0, 4, 'at_risk', 0.9941)], FROM, at(4), 1)
    expect(cellLabel(cell!)).toBe('21 Oct 00:00 – 21 Oct 04:00: At risk, SLI 99.41%')
    expect(cellLabel(cell!, v => `${v * 1000} ms`)).toBe('21 Oct 00:00 – 21 Oct 04:00: At risk, SLI 994.1 ms')
  })

  it('says No data without a number', () => {
    const [cell] = statusCells([], FROM, at(4), 1)
    expect(cellLabel(cell!)).toBe('21 Oct 00:00 – 21 Oct 04:00: No data')
  })
})

describe('StatusBar', () => {
  const SEGMENTS = [seg(6, 12, 'at_risk', 0.9941), seg(12, 24, 'healthy', 0.9995)]

  it('draws sixty cells in a named group', () => {
    render(<StatusBar label="Checkout availability" segments={SEGMENTS} from={FROM} to={at(24)} onZoom={() => {}} />)
    const group = screen.getByRole('group', { name: 'Checkout availability' })
    expect(within(group).getAllByRole('button')).toHaveLength(60)
  })

  it('labels each cell, with the same words on hover', () => {
    render(<StatusBar label="Checkout" segments={SEGMENTS} from={FROM} to={at(24)} cells={4} onZoom={() => {}} />)
    const atRisk = screen.getByRole('button', { name: '21 Oct 06:00 – 21 Oct 12:00: At risk, SLI 99.41%' })
    expect(atRisk).toHaveAttribute('title', '21 Oct 06:00 – 21 Oct 12:00: At risk, SLI 99.41%')
    expect(screen.getByRole('button', { name: '21 Oct 00:00 – 21 Oct 06:00: No data' })).toBeInTheDocument()
  })

  it('is one tab stop, and the arrows, Home and End move between cells', async () => {
    const user = userEvent.setup()
    render(<StatusBar label="Checkout" segments={SEGMENTS} from={FROM} to={at(24)} cells={4} onZoom={() => {}} />)
    const cells = screen.getAllByRole('button')
    expect(cells.filter(c => c.tabIndex === 0)).toHaveLength(1)

    await user.tab()
    // The newest slice first
    expect(cells[3]).toHaveFocus()
    await user.keyboard('{ArrowLeft}')
    expect(cells[2]).toHaveFocus()
    expect(cells[2]).toHaveAttribute('tabindex', '0')
    expect(cells[3]).toHaveAttribute('tabindex', '-1')
    await user.keyboard('{Home}')
    expect(cells[0]).toHaveFocus()
    await user.keyboard('{ArrowLeft}')
    expect(cells[0]).toHaveFocus()
    await user.keyboard('{ArrowRight}')
    expect(cells[1]).toHaveFocus()
    await user.keyboard('{End}')
    expect(cells[3]).toHaveFocus()

    // Leaving and coming back lands on the cell last used
    await user.keyboard('{Home}')
    await user.tab({ shift: true })
    await user.tab()
    expect(cells[0]).toHaveFocus()
  })

  it('zooms to a slice on Enter and on click', async () => {
    const user = userEvent.setup()
    const onZoom = vi.fn()
    render(<StatusBar label="Checkout" segments={SEGMENTS} from={FROM} to={at(24)} cells={4} onZoom={onZoom} />)

    await user.tab()
    await user.keyboard('{ArrowLeft}{Enter}')
    expect(onZoom).toHaveBeenLastCalledWith(at(12), at(18))

    await user.click(screen.getAllByRole('button')[1]!)
    expect(onZoom).toHaveBeenLastCalledWith(at(6), at(12))
    expect(onZoom).toHaveBeenCalledTimes(2)
  })

  it('without onZoom, cells explain but are not buttons', async () => {
    const user = userEvent.setup()
    render(<StatusBar label="Checkout" segments={SEGMENTS} from={FROM} to={at(24)} cells={4} />)
    expect(screen.queryAllByRole('button')).toHaveLength(0)
    const cells = within(screen.getByRole('group', { name: 'Checkout' })).getAllByRole('img')
    expect(cells).toHaveLength(4)
    await user.tab()
    expect(cells[3]).toHaveFocus()
    await user.keyboard('{ArrowLeft}')
    expect(cells[2]).toHaveFocus()
  })

  it('ends the axis at "now" when the range does', () => {
    const to = new Date(2026, 9, 29, 12, 0)
    const { rerender } = render(
      <StatusBar label="Checkout" segments={[]} from={new Date(2026, 8, 29, 12, 0)} to={to} now={to.getTime() + 30_000} />,
    )
    expect(screen.getByText('29 Sep')).toBeInTheDocument()
    expect(screen.getByText('now')).toBeInTheDocument()

    rerender(<StatusBar label="Checkout" segments={[]} from={new Date(2026, 8, 29, 12, 0)} to={to} now={to.getTime() + 5 * 60_000} />)
    expect(screen.queryByText('now')).not.toBeInTheDocument()
    expect(screen.getByText('29 Oct')).toBeInTheDocument()
  })

  it('shows times on the axis for a short range', () => {
    render(<StatusBar label="Checkout" segments={[]} from={FROM} to={at(6)} now={0} />)
    expect(screen.getByText('21 Oct 00:00')).toBeInTheDocument()
    expect(screen.getByText('21 Oct 06:00')).toBeInTheDocument()
  })

  it('has a legend of the four states, adding Warming up only when a cell is', () => {
    const { rerender } = render(<StatusBar label="Checkout" segments={SEGMENTS} from={FROM} to={at(24)} />)
    const legend = screen.getByRole('list')
    expect(within(legend).getAllByRole('listitem').map(li => li.textContent)).toEqual([
      'Healthy',
      'At risk',
      'Breached',
      'No data',
    ])

    rerender(<StatusBar label="Checkout" segments={[...SEGMENTS, seg(0, 6, 'warming_up')]} from={FROM} to={at(24)} />)
    expect(within(screen.getByRole('list')).getByText('Warming up')).toBeInTheDocument()

    rerender(<StatusBar label="Checkout" segments={SEGMENTS} from={FROM} to={at(24)} legend={false} />)
    expect(screen.queryByRole('list')).not.toBeInTheDocument()
  })
})
