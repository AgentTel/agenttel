import { describe, it, expect, vi, beforeEach } from 'vitest'
import { chartBuckets } from '@/ui/timeBuckets'

const { toastDone, toastFailed, copyText } = vi.hoisted(() => ({ toastDone: vi.fn(), toastFailed: vi.fn(), copyText: vi.fn() }))
vi.mock('@/ui/toast', () => ({ toastDone, toastFailed }))
vi.mock('../clipboard', () => ({ copyText }))

import { copyDrillLink, drillLink, drillTime, moveSelection, readDrill, sameCount, snapSelection, writeDrill } from '../drill'

const Q = 15 * 60_000
const T = Date.UTC(2026, 10, 12, 14, 15)
// 14:15 to 16:02:13: eight quarter hours, the last one (16:00) still filling up
const AS_OF = Date.UTC(2026, 10, 12, 16, 2, 13, 418)
const buckets = chartBuckets({ series: [], from: T, to: AS_OF, bucketMs: Q })
const at = (quarters: number) => T + quarters * Q

describe('the drill in the URL', () => {
  it('reads the chart and both ends', () => {
    const params = new URLSearchParams('from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z')
    expect(readDrill(params)).toEqual({ chart: 'errors', from: at(0), to: at(3) })
  })

  it('reads an end with an offset or milliseconds as the same instant', () => {
    const params = new URLSearchParams({ drill: 'errors', dfrom: '2026-11-12T15:15:00+01:00', dto: '2026-11-12T14:30:00.000Z' })
    expect(readDrill(params)).toEqual({ chart: 'errors', from: at(0), to: at(1) })
  })

  it('names nothing when a part is missing, unreadable, relative or backwards', () => {
    for (const search of [
      '',
      'drill=errors',
      'drill=errors&dfrom=2026-11-12T14:15:00Z',
      'drill=&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z',
      'drill=errors&dfrom=yesterday&dto=2026-11-12T15:00:00Z',
      'drill=errors&dfrom=now-1h&dto=now',
      'drill=errors&dfrom=2026-11-12T14:15:00&dto=2026-11-12T15:00:00Z',
      'drill=errors&dfrom=2026-11-12T15:00:00Z&dto=2026-11-12T14:15:00Z',
      'drill=errors&dfrom=2026-11-12T15:00:00Z&dto=2026-11-12T15:00:00Z',
    ]) {
      expect(readDrill(new URLSearchParams(search)), search).toBeNull()
    }
  })

  it('writes UTC times, to the millisecond only when there is one, beside the page params', () => {
    const params = writeDrill(new URLSearchParams('from=now-24h&to=now'), { chart: 'errors', from: at(0), to: AS_OF })
    expect(params.toString()).toBe('from=now-24h&to=now&drill=errors&dfrom=2026-11-12T14%3A15%3A00Z&dto=2026-11-12T16%3A02%3A13.418Z')
    expect(readDrill(params)).toEqual({ chart: 'errors', from: at(0), to: AS_OF })
    expect(drillTime(at(3))).toBe('2026-11-12T15:00:00Z')
  })

  it('takes the drill out and leaves the rest', () => {
    const params = writeDrill(new URLSearchParams('from=now-24h&drill=errors&dfrom=x&dto=y&tab=1'), null)
    expect(params.toString()).toBe('from=now-24h&tab=1')
  })
})

describe('picking whole buckets', () => {
  it('ends at the last bucket’s own end, even while it fills up', () => {
    expect(snapSelection(buckets, at(7), AS_OF)).toEqual({ from: at(7), to: at(8) })
    expect(snapSelection(buckets, at(1), at(4))).toEqual({ from: at(1), to: at(4) })
    expect(snapSelection(buckets, at(9), at(10))).toBeNull()
  })

  it('Earlier and Later move a bucket by one bucket', () => {
    expect(moveSelection(buckets, at(2), at(3), -1)).toEqual({ from: at(1), to: at(2) })
    expect(moveSelection(buckets, at(2), at(3), 1)).toEqual({ from: at(3), to: at(4) })
  })

  it('and a range by its own length', () => {
    expect(moveSelection(buckets, at(3), at(6), -1)).toEqual({ from: at(0), to: at(3) })
    expect(moveSelection(buckets, at(0), at(3), 1)).toEqual({ from: at(3), to: at(6) })
  })

  it('stop at the chart’s ends: no Earlier on the first bucket, no Later on the last', () => {
    expect(moveSelection(buckets, at(0), at(1), -1)).toBeNull()
    expect(moveSelection(buckets, at(7), at(8), 1)).toBeNull()
    // Short of a whole length from the end, a range goes as far as the chart does
    expect(moveSelection(buckets, at(3), at(6), 1)).toEqual({ from: at(5), to: at(8) })
    expect(moveSelection(buckets, at(9), at(10), -1)).toBeNull()
  })
})

describe('the link', () => {
  it('pins a range that ends now at the chart’s own now, and keeps the drill', () => {
    const params = writeDrill(new URLSearchParams('from=now-24h'), { chart: 'errors', from: at(0), to: at(3) })
    const link = new URL(drillLink('https://agenttel.example', '/slos/slo-1', params, { from: 'now-24h', to: 'now' }, new Date(AS_OF)))
    expect(link.origin + link.pathname).toBe('https://agenttel.example/slos/slo-1')
    expect(Date.parse(link.searchParams.get('from') as string)).toBe(Math.floor(AS_OF / 1000) * 1000 - 24 * 3_600_000)
    expect(Date.parse(link.searchParams.get('to') as string)).toBe(Math.floor(AS_OF / 1000) * 1000)
    expect(readDrill(link.searchParams)).toEqual({ chart: 'errors', from: at(0), to: at(3) })
  })

  it('leaves a fixed range as it is', () => {
    const link = new URL(
      drillLink('https://agenttel.example', '/slos/slo-1', new URLSearchParams(), { from: '2026-11-11T16:00:00Z', to: '2026-11-12T16:00:00Z' }, new Date(AS_OF)),
    )
    expect(link.searchParams.get('from')).toBe('2026-11-11T16:00:00Z')
    expect(link.searchParams.get('to')).toBe('2026-11-12T16:00:00Z')
  })

  describe('Copy link', () => {
    beforeEach(() => {
      toastDone.mockClear()
      toastFailed.mockClear()
    })

    it('says "Link copied"', async () => {
      copyText.mockResolvedValue(true)
      await expect(copyDrillLink('https://agenttel.example/slos/slo-1?drill=errors')).resolves.toBe(true)
      expect(copyText).toHaveBeenCalledWith('https://agenttel.example/slos/slo-1?drill=errors')
      expect(toastDone).toHaveBeenCalledWith('Link copied')
    })

    it('says so when it could not copy', async () => {
      copyText.mockResolvedValue(false)
      await expect(copyDrillLink('https://agenttel.example/')).resolves.toBe(false)
      expect(toastDone).not.toHaveBeenCalled()
      expect(toastFailed).toHaveBeenCalledWith("Couldn't copy the link")
    })
  })
})

describe('sameCount', () => {
  it('is less than half a request apart, or a billionth of the larger', () => {
    expect(sameCount(402, 402)).toBe(true)
    expect(sameCount(402, 402.4999)).toBe(true)
    expect(sameCount(402, 402.5)).toBe(true)
    expect(sameCount(402, 402.51)).toBe(false)
    expect(sameCount(0, 0.6)).toBe(false)
    expect(sameCount(4e12, 4e12 + 3000)).toBe(true)
    expect(sameCount(4e12, 4e12 + 5000)).toBe(false)
  })
})
