import { useState, type ReactNode } from 'react'
import {
  UNSAFE_createMemoryHistory as createMemoryHistory,
  unstable_HistoryRouter as HistoryRouter,
  type InitialEntry,
} from 'react-router-dom'

/**
 * A router whose Back and Forward land as a browser's do: `landsIn` ms after the call, with the window's popstate as
 * they land, not inside the call as MemoryRouter's do. The router then draws the page in a transition, as BrowserRouter
 * does. With no `landsIn` it is MemoryRouter.
 */
export function SlowBackRouter({
  initialEntries,
  initialIndex,
  landsIn = 0,
  children,
}: {
  /** Each a URL, or a location with its state, as the page left it: a reload of the panel's own entry. */
  initialEntries: InitialEntry[]
  initialIndex?: number
  landsIn?: number
  children: ReactNode
}) {
  const [history] = useState(() => {
    const memory = createMemoryHistory({ initialEntries, initialIndex, v5Compat: true })
    if (landsIn > 0) {
      const go = memory.go
      memory.go = delta =>
        void setTimeout(() => {
          go(delta)
          window.dispatchEvent(new PopStateEvent('popstate'))
        }, landsIn)
    }
    return memory
  })
  return <HistoryRouter history={history}>{children}</HistoryRouter>
}
