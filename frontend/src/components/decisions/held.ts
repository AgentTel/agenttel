import { toast } from 'sonner'
import { AccessError } from '../../api/client'
import { toastDone, toastFailed, toastRefused } from '@/ui/toast'

/**
 * A decision leaves the queue at once and is sent when its toast goes: Undo is
 * there for as long as the toast is (8 s, paused while it's hovered). Accepting a
 * proposal creates SLOs and approving a request runs the agent's action, and
 * neither has a way back on the server, so Undo works by not having sent it yet.
 * Hiding or leaving the page, or signing out, sends what's held at once.
 */
export const UNDO_MS = 8000

/** A second decision this soon after one is a double click or a held key landing on the next card. */
export const REPEAT_MS = 400

/** A failure that names itself, such as "Approved, but the agent couldn't do it". */
export class DecisionFailed extends Error {
  constructor(
    readonly headline: string,
    detail?: string,
  ) {
    super(detail)
    this.name = 'DecisionFailed'
  }
}

interface Held {
  ids: string[]
  run: () => Promise<void>
  failed: string
  onUndo?: () => void
  toastId?: string | number
  sending: boolean
}

const held = new Map<number, Held>()
let nextKey = 0
let lastDecision = -Infinity
let heldIds: ReadonlySet<string> = new Set()
const listeners = new Set<() => void>()

function publish() {
  heldIds = new Set([...held.values()].flatMap(h => h.ids))
  listeners.forEach(listener => listener())
}

/** For useSyncExternalStore: the ids of queue items decided but not sent yet. */
export function subscribeHeld(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function getHeldIds(): ReadonlySet<string> {
  return heldIds
}

export interface DecideOptions {
  /** The queue items this takes out of the queue: proposal or approval ids. */
  ids: string[]
  /**
   * Sends the decision, then refreshes what it changed. Every request it can make
   * at once goes out in the first tick: a page that's closing sends nothing later.
   */
  run: () => Promise<void>
  /** The toast, as done: "Created 2 SLOs for checkout · POST /payments." */
  done: string
  detail?: string
  /** If sending fails: "Couldn't create the SLOs for checkout · POST /payments". */
  failed: string
  /** After Undo, once the item is back in the queue: put focus on it. */
  onUndo?: () => void
}

/** Holds a decision for Undo. False when it was ignored: a repeat, or an item already decided. */
export function decide({ ids, run, done, detail, failed, onUndo }: DecideOptions): boolean {
  const now = Date.now()
  // A clock that moved back (sleep, a time change) doesn't count as a repeat
  if ((now >= lastDecision && now - lastDecision < REPEAT_MS) || ids.some(id => heldIds.has(id))) return false
  lastDecision = now
  const key = nextKey++
  const entry: Held = { ids, run, failed, onUndo, sending: false }
  held.set(key, entry)
  publish()
  entry.toastId = toastDone(done, { detail, undo: () => undo(key), onClose: () => void send(key) })
  return true
}

function undo(key: number) {
  const entry = held.get(key)
  if (!entry || entry.sending) {
    // Too late: it went when the page was hidden, or as the toast closed
    toastDone('Already sent', { detail: "It went before Undo, so it can't be taken back here." })
    return
  }
  held.delete(key)
  publish()
  if (entry.onUndo) requestAnimationFrame(entry.onUndo)
}

async function send(key: number) {
  const entry = held.get(key)
  if (!entry || entry.sending) return
  entry.sending = true
  const sending = entry.run()
  // Once it's on its way there's nothing to undo. Dismissing calls onClose, which finds it sending.
  if (entry.toastId != null) toast.dismiss(entry.toastId)
  try {
    await sending
  } catch (err) {
    if (err instanceof AccessError) toastRefused(err.code, err.message)
    else if (err instanceof DecisionFailed) toastFailed(err.headline, err.message || undefined)
    else toastFailed(entry.failed, err instanceof Error ? err.message : undefined)
  } finally {
    // The queue has refetched by now, so a sent item doesn't flash back in
    held.delete(key)
    publish()
  }
}

/** Sends every held decision now, without waiting for Undo: the page is going, or the person is signing out. */
export function sendHeld() {
  return Promise.all([...held.keys()].map(send))
}

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', () => void sendHeld())
  // The earlier, more reliable signal on a phone: the page may never get a pagehide
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') void sendHeld()
  })
}
