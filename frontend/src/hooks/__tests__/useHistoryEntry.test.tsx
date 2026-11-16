import { describe, it, expect } from 'vitest'
import { act, render } from '@testing-library/react'
import { BrowserRouter, useLocation, useNavigate } from 'react-router-dom'
import { SlowBackRouter } from '@/test/slowBackRouter'
import { useHistoryEntry, withParams, type HistoryEntry } from '../useHistoryEntry'

interface Seen {
  history: HistoryEntry
  navigate: ReturnType<typeof useNavigate>
  search: string
}

function Page({ seen }: { seen: Seen }) {
  seen.history = useHistoryEntry()
  seen.navigate = useNavigate()
  seen.search = useLocation().search
  return null
}

/** A move as the app's builders make one: a parameter set on the entry it's given, as a new entry. */
const setOn = (seen: Seen, name: string, value: string) =>
  seen.history.move(entry => {
    const params = new URLSearchParams(entry.search)
    params.set(name, value)
    seen.navigate(withParams(entry, params))
  })

describe('useHistoryEntry', () => {
  it('builds a move on the entry the browser is on, which the router hasn’t drawn yet', () => {
    const seen = {} as Seen
    render(
      <SlowBackRouter initialEntries={['/slos/slo-1?a=1']}>
        <Page seen={seen} />
      </SlowBackRouter>,
    )
    // In one act, the router draws neither move until both are made
    act(() => {
      seen.navigate('/slos/slo-1?a=2', { replace: true })
      setOn(seen, 'b', '1')
    })
    expect(seen.search).toBe('?a=2&b=1')
  })

  it('with the app’s own BrowserRouter too, whose history has the entry', () => {
    window.history.replaceState(null, '', '/slos/slo-1?a=1')
    try {
      const seen = {} as Seen
      render(
        <BrowserRouter>
          <Page seen={seen} />
        </BrowserRouter>,
      )
      act(() => {
        seen.navigate('/slos/slo-1?a=2', { replace: true })
        setOn(seen, 'b', '1')
      })
      expect(window.location.search).toBe('?a=2&b=1')
      expect(seen.search).toBe('?a=2&b=1')
    } finally {
      window.history.replaceState(null, '', '/')
    }
  })

  it('a move made while a Back it asked for is on its way waits for it, and is made on the entry it lands on', async () => {
    const seen = {} as Seen
    render(
      <SlowBackRouter initialEntries={['/slos?a=1', '/slos?a=1&p=1']} initialIndex={1} landsIn={100}>
        <Page seen={seen} />
      </SlowBackRouter>,
    )
    act(() => {
      seen.history.back()
      setOn(seen, 'b', '1')
    })
    // Not made on the entry Back leaves, where Back would take it off again as it landed
    expect(seen.search).toBe('?a=1&p=1')
    await act(() => new Promise(resolve => setTimeout(resolve, 150)))
    expect(seen.search).toBe('?a=1&b=1')
    // Made, and once only: Back goes to the entry it landed on
    act(() => seen.navigate(-1))
    await act(() => new Promise(resolve => setTimeout(resolve, 150)))
    expect(seen.search).toBe('?a=1')
  })
})
