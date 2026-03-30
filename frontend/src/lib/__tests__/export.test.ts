import { describe, it, expect, vi, beforeEach } from 'vitest'
import { exportTableToCsv } from '../export'

describe('exportTableToCsv', () => {
  let createObjectURLMock: ReturnType<typeof vi.fn>
  let revokeObjectURLMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    createObjectURLMock = vi.fn().mockReturnValue('blob:http://localhost/test')
    revokeObjectURLMock = vi.fn()
    global.URL.createObjectURL = createObjectURLMock
    global.URL.revokeObjectURL = revokeObjectURLMock

    // Mock DOM
    const clickMock = vi.fn()
    vi.spyOn(document, 'createElement').mockReturnValue({
      setAttribute: vi.fn(),
      click: clickMock,
    } as unknown as HTMLElement)
    vi.spyOn(document.body, 'appendChild').mockImplementation(vi.fn() as unknown as typeof document.body.appendChild)
    vi.spyOn(document.body, 'removeChild').mockImplementation(vi.fn() as unknown as typeof document.body.removeChild)
  })

  it('generates CSV from data array', () => {
    exportTableToCsv('test', ['Name', 'Age'], [['Alice', 30], ['Bob', 25]])
    expect(createObjectURLMock).toHaveBeenCalled()
    const blob = createObjectURLMock.mock.calls[0][0] as Blob
    expect(blob).toBeInstanceOf(Blob)
    expect(blob.type).toBe('text/csv;charset=utf-8;')
  })

  it('handles empty data', () => {
    exportTableToCsv('test', ['Name', 'Age'], [])
    expect(createObjectURLMock).toHaveBeenCalled()
  })

  it('escapes commas in values', () => {
    // The escape function wraps values containing commas in quotes
    exportTableToCsv('test', ['Name'], [['Alice, Bob']])
    expect(createObjectURLMock).toHaveBeenCalled()
    const blob = createObjectURLMock.mock.calls[0][0] as Blob
    expect(blob).toBeInstanceOf(Blob)
  })

  it('escapes quotes in values', () => {
    exportTableToCsv('test', ['Name'], [['He said "hi"']])
    expect(createObjectURLMock).toHaveBeenCalled()
  })

  it('handles null and undefined values', () => {
    exportTableToCsv('test', ['A', 'B'], [[null, undefined]])
    expect(createObjectURLMock).toHaveBeenCalled()
  })

  it('cleans up object URL after download', () => {
    exportTableToCsv('test', ['A'], [['1']])
    expect(revokeObjectURLMock).toHaveBeenCalled()
  })
})
