import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { Gallery } from '../gallery/Gallery'
import { SECTIONS } from '../gallery/sections'

// jsdom has no canvas: charts render as a placeholder here and are checked in their own tests
vi.mock('echarts-for-react/lib/core', () => ({ default: () => <div data-testid="echarts" /> }))

function renderGallery(url = '/dev/ui') {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[url]}>
        <Gallery />
      </MemoryRouter>
    </ThemeProvider>,
  )
}

describe('UI gallery', () => {
  it('renders every section', () => {
    renderGallery()
    for (const s of SECTIONS) {
      expect(screen.getByRole('region', { name: s.title })).toBeInTheDocument()
    }
  })

  it('shows one section when asked, for the screenshot tests', () => {
    renderGallery(`/dev/ui?section=${SECTIONS[1]!.id}`)
    expect(screen.getAllByRole('region')).toHaveLength(1)
    expect(screen.getByRole('region', { name: SECTIONS[1]!.title })).toBeInTheDocument()
  })

  it('says in the Rules mode banner what the rules do, chat included, and what an LLM key adds', () => {
    renderGallery('/dev/ui?section=feedback')
    expect(screen.getByRole('region')).toHaveTextContent(
      'Agents propose SLOs, track budgets, warn on burn and answer set questions in chat using built-in rules. ' +
        'Add an LLM key in Settings to let them explain their reasoning and answer any question in chat.',
    )
  })

  it('switches between light and dark', async () => {
    renderGallery('/dev/ui?theme=light')
    expect(document.documentElement).not.toHaveClass('dark')
    await userEvent.click(within(screen.getByRole('group', { name: 'Theme' })).getByRole('button', { name: 'dark' }))
    expect(document.documentElement).toHaveClass('dark')
  })
})
