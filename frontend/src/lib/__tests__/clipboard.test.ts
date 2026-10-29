import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

const toasts = vi.hoisted(() => ({ toastDone: vi.fn(), toastFailed: vi.fn() }))
vi.mock('@/ui/toast', () => toasts)

import { copyText, copyWithToast } from '../clipboard'

/** The page as a browser would give it: secure or not, with or without the Clipboard API. */
function page({ secure, clipboard }: { secure: boolean; clipboard?: { writeText: (text: string) => Promise<void> } }) {
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: secure })
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: clipboard })
}

/** jsdom has no execCommand; this one records what was selected when it ran. */
function execCommand(result: boolean | 'throws') {
  const seen: { text?: string } = {}
  const fn = vi.fn((command: string) => {
    const area = document.activeElement as HTMLTextAreaElement
    seen.text = area.value.slice(area.selectionStart, area.selectionEnd)
    if (command !== 'copy') return false
    if (result === 'throws') throw new Error('not allowed')
    return result
  })
  Object.defineProperty(document, 'execCommand', { configurable: true, writable: true, value: fn })
  return { fn, seen }
}

describe('copyText', () => {
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => {
    delete (window as { isSecureContext?: boolean }).isSecureContext
    delete (navigator as { clipboard?: unknown }).clipboard
    delete (document as { execCommand?: unknown }).execCommand
    document.body.innerHTML = ''
  })

  it('uses the Clipboard API in a secure context', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    page({ secure: true, clipboard: { writeText } })
    const { fn } = execCommand(true)
    await expect(copyText('ak_live_123')).resolves.toBe(true)
    expect(writeText).toHaveBeenCalledWith('ak_live_123')
    expect(fn).not.toHaveBeenCalled()
  })

  it('falls back to a selected textarea on plain http, where the API is missing', async () => {
    page({ secure: false })
    const { fn, seen } = execCommand(true)
    await expect(copyText('ak_live_123')).resolves.toBe(true)
    expect(fn).toHaveBeenCalledWith('copy')
    expect(seen.text).toBe('ak_live_123')
    // Leaves nothing behind
    expect(document.querySelector('textarea')).toBeNull()
  })

  it('falls back when the context is not secure, even if the API object exists', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    page({ secure: false, clipboard: { writeText } })
    const { fn } = execCommand(true)
    await expect(copyText('x')).resolves.toBe(true)
    expect(writeText).not.toHaveBeenCalled()
    expect(fn).toHaveBeenCalledWith('copy')
  })

  it('falls back when the Clipboard API refuses', async () => {
    page({ secure: true, clipboard: { writeText: vi.fn().mockRejectedValue(new Error('NotAllowedError')) } })
    const { fn } = execCommand(true)
    await expect(copyText('x')).resolves.toBe(true)
    expect(fn).toHaveBeenCalledWith('copy')
  })

  it('gives focus and the selection back afterwards', async () => {
    page({ secure: false })
    execCommand(true)
    document.body.innerHTML = '<p id="para">Some text</p><button id="copy">Copy</button>'
    const button = document.getElementById('copy') as HTMLButtonElement
    button.focus()
    const range = document.createRange()
    range.selectNodeContents(document.getElementById('para')!)
    document.getSelection()!.removeAllRanges()
    document.getSelection()!.addRange(range)

    await copyText('x')
    expect(document.activeElement).toBe(button)
    const selection = document.getSelection()!
    expect(selection.rangeCount).toBe(1)
    expect(selection.getRangeAt(0).toString()).toBe('Some text')
  })

  it.each(['dialog', 'menu'])('copies inside an open %s, so its focus trap keeps the textarea', async role => {
    page({ secure: false })
    const { fn } = execCommand(true)
    document.body.innerHTML = `<div role="${role}"><button id="copy">Copy</button></div>`
    const trap = document.querySelector(`[role="${role}"]`)!
    const button = document.getElementById('copy') as HTMLButtonElement
    button.focus()
    let inside = false
    fn.mockImplementation(() => {
      inside = trap.contains(document.activeElement)
      return true
    })
    await expect(copyText('x')).resolves.toBe(true)
    expect(inside).toBe(true)
  })

  it('resolves false, never throws, when nothing works', async () => {
    page({ secure: false })
    execCommand(false)
    await expect(copyText('x')).resolves.toBe(false)

    execCommand('throws')
    await expect(copyText('x')).resolves.toBe(false)
    expect(document.querySelector('textarea')).toBeNull()

    delete (document as { execCommand?: unknown }).execCommand
    await expect(copyText('x')).resolves.toBe(false)

    page({ secure: true, clipboard: { writeText: vi.fn().mockRejectedValue(new Error('denied')) } })
    await expect(copyText('x')).resolves.toBe(false)
  })
})

describe('copyWithToast', () => {
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => {
    delete (window as { isSecureContext?: boolean }).isSecureContext
    delete (navigator as { clipboard?: unknown }).clipboard
    delete (document as { execCommand?: unknown }).execCommand
  })

  it('confirms what was copied only once it was', async () => {
    page({ secure: true, clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } })
    await expect(copyWithToast('ak_live_123', 'API key')).resolves.toBe(true)
    expect(toasts.toastDone).toHaveBeenCalledWith('Copied the API key')
    expect(toasts.toastFailed).not.toHaveBeenCalled()

    await copyWithToast('x')
    expect(toasts.toastDone).toHaveBeenLastCalledWith('Copied')
  })

  it('says it could not copy, and how to copy by hand', async () => {
    page({ secure: false })
    execCommand(false)
    await expect(copyWithToast('ak_live_123', 'API key')).resolves.toBe(false)
    expect(toasts.toastDone).not.toHaveBeenCalled()
    expect(toasts.toastFailed).toHaveBeenCalledWith("Couldn't copy the API key", 'Select it and press ⌘C or Ctrl+C.')
  })

  it('takes a hint that fits, or none when the text is not on screen', async () => {
    page({ secure: false })
    execCommand(false)
    await copyWithToast('https://agenttel.local/report', 'link', { hint: 'Copy it from the address bar.' })
    expect(toasts.toastFailed).toHaveBeenLastCalledWith("Couldn't copy the link", 'Copy it from the address bar.')
    await copyWithToast('inc_01', 'incident ID', { hint: null })
    expect(toasts.toastFailed).toHaveBeenLastCalledWith("Couldn't copy the incident ID", undefined)
    await copyWithToast('x')
    expect(toasts.toastFailed).toHaveBeenLastCalledWith("Couldn't copy", 'Select it and press ⌘C or Ctrl+C.')
  })

  it('stays quiet on success for a control that shows its own Copied state', async () => {
    page({ secure: false })
    execCommand(true)
    await expect(copyWithToast('npm i', 'snippet', { quiet: true })).resolves.toBe(true)
    expect(toasts.toastDone).not.toHaveBeenCalled()

    execCommand(false)
    await copyWithToast('npm i', 'snippet', { quiet: true })
    expect(toasts.toastFailed).toHaveBeenCalledWith("Couldn't copy the snippet", 'Select it and press ⌘C or Ctrl+C.')
  })
})
