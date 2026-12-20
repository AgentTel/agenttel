import { act } from '@testing-library/react'
import { useState, type ReactNode } from 'react'
import {
  UNSAFE_createMemoryHistory as createMemoryHistory,
  unstable_HistoryRouter as HistoryRouter,
  type InitialEntry,
} from 'react-router-dom'
import { beforeEach, onTestFinished } from 'vitest'

/** The moves asked for with Back or Forward that haven't landed yet, in order. */
const waiting: (() => void)[] = []

/** Has Back and Forward in `history` land after the call, when the test lands them, with the window's popstate. */
export function landsWhenTold(history: ReturnType<typeof createMemoryHistory>) {
  const go = history.go
  history.go = delta =>
    void waiting.push(() => {
      go(delta)
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
}

const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))

/**
 * Lands the moves that are waiting, in order, each in its own task, and fails if none is. One asked for as they land
 * waits for the next call. For use inside an `act` that does more before the router draws; `landed` otherwise.
 */
export async function land() {
  if (waiting.length === 0) throw new Error('No Back or Forward is waiting to land')
  for (const move of waiting.splice(0)) {
    await pause(0)
    move()
  }
}

/** Back or Forward lands, then 50 ms go by. It fails if none was asked for. */
export const landed = () =>
  act(async () => {
    await land()
    await pause(50)
  })

/** 50 ms go by with no Back or Forward to land. It fails if one was asked for before them or in them. */
export const nothingToLand = () =>
  act(async () => {
    const none = () => {
      if (waiting.length > 0) throw new Error('A Back or Forward is waiting to land')
    }
    none()
    await pause(50)
    none()
  })

// A test fails if it ends with a move waiting. onTestFinished runs after every afterEach, so Testing Library has
// cleaned the page up by then, and the next test starts on its own
beforeEach(() => {
  onTestFinished(() => {
    if (waiting.splice(0).length > 0) throw new Error('The test ended with a Back or Forward waiting to land')
  })
})

/**
 * A router whose Back and Forward, with `slow`, land as a browser's do: after the call, when the test says so
 * (`landed`), with the window's popstate as they land, not inside the call as MemoryRouter's do. The router then draws
 * the page in a transition, as BrowserRouter does. Without `slow` it is MemoryRouter.
 */
export function SlowBackRouter({
  initialEntries,
  initialIndex,
  slow = false,
  children,
}: {
  /** Each a URL, or a location with its state, as the page left it: a reload of the panel's own entry. */
  initialEntries: InitialEntry[]
  initialIndex?: number
  slow?: boolean
  children: ReactNode
}) {
  const [history] = useState(() => {
    const memory = createMemoryHistory({ initialEntries, initialIndex, v5Compat: true })
    if (slow) landsWhenTold(memory)
    return memory
  })
  return <HistoryRouter history={history}>{children}</HistoryRouter>
}
