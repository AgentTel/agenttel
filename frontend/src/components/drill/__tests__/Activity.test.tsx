import { afterEach, describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import type { DrillActivity } from '@/hooks/useDrillContext'
import { HOUR, Q, at, iso } from '@/test/drillFixtures'
import { Activity } from '../sections/Activity'

// What the agents did with no rows, read as the hook gives it: on an SLO's chart the list holds the rows that name the
// SLO or none, so its empty line names the SLO; on a service's chart it holds every row of the service, and names it.

const from = at(12, 14, 30)

/** The bucket's activity read, with no rows: from its start to an hour after its end. */
function read(over: Partial<DrillActivity> = {}): DrillActivity {
  return {
    rows: [],
    more: false,
    leftOut: null,
    readTimes: [],
    earlierAlert: null,
    forSlo: true,
    pending: false,
    failed: false,
    retry: () => {},
    from,
    to: from + Q + HOUR,
    ...over,
  }
}

function show(activity: DrillActivity, keptFrom?: number) {
  render(<Activity activity={activity} unit="bucket" service="checkout" keptFrom={keptFrom == null ? null : iso(keptFrom)} later={false} />)
}

/** The section's lines under its heading and span, as they read. */
const lines = () => Array.from(document.querySelectorAll('section > p + p')).map(p => p.textContent)

afterEach(() => {
  vi.useRealTimers()
})

describe('What the agents did, with nothing in it', () => {
  it('on an SLO’s chart names the SLO, whose rows the list holds, not the service, whose other SLOs’ rows it leaves out', () => {
    show(read())
    expect(lines()).toEqual(['Nothing recorded for this SLO from 14:30 to 15:45.'])
  })

  it('on a service’s chart names the service, whose every row the list holds', () => {
    show(read({ forSlo: false }))
    expect(lines()).toEqual(['Nothing recorded for checkout from 14:30 to 15:45.'])
  })

  it('under the line saying older activity isn’t kept, says so for the part the log keeps, from where it starts', () => {
    show(read(), at(12, 15))
    expect(lines()).toEqual(["Older activity isn't kept, so this starts at 12 Nov 15:00.", 'Nothing recorded for this SLO from 15:00 to 15:45.'])
  })

  it('on a service’s chart, under that line, names the service', () => {
    show(read({ forSlo: false }), at(12, 15))
    expect(lines()).toEqual(["Older activity isn't kept, so this starts at 12 Nov 15:00.", 'Nothing recorded for checkout from 15:00 to 15:45.'])
  })

  it('where the log keeps none of the span, says that alone', () => {
    show(read(), at(12, 16))
    expect(lines()).toEqual(["Older activity isn't kept, so there's none for this bucket."])
    expect(screen.queryByText(/Nothing recorded/)).not.toBeInTheDocument()
  })

  it('its times are the span line’s: each with its date when its own ends span days', () => {
    const late = at(11, 23, 30)
    show(read({ from: late, to: late + Q + HOUR }), at(11, 23, 50))
    expect(lines()).toEqual([
      "Older activity isn't kept, so this starts at 11 Nov 23:50.",
      'Nothing recorded for this SLO from 11 Nov 23:50 to 12 Nov 00:45.',
    ])
  })

  it('before the hour after has ended, on an SLO’s chart names the SLO, ending at now', () => {
    vi.useFakeTimers({ now: at(12, 15, 5), toFake: ['Date'] })
    show(read())
    expect(lines()).toEqual(['Nothing recorded for this SLO from 14:30 to now.'])
  })

  it('before the hour after has ended, on an SLO’s chart, under the line saying older activity isn’t kept, ends at now from where the log starts', () => {
    vi.useFakeTimers({ now: at(12, 15, 5), toFake: ['Date'] })
    show(read(), at(12, 14, 50))
    expect(lines()).toEqual(["Older activity isn't kept, so this starts at 12 Nov 14:50.", 'Nothing recorded for this SLO from 14:50 to now.'])
  })

  it('before the hour after has ended, its start is the span line’s: with its date when it and now span days', () => {
    const late = at(11, 23, 30)
    vi.useFakeTimers({ now: at(12, 0, 10), toFake: ['Date'] })
    show(read({ from: late, to: late + Q + HOUR }), at(11, 23, 50))
    expect(lines()).toEqual([
      "Older activity isn't kept, so this starts at 11 Nov 23:50.",
      'Nothing recorded for this SLO from 11 Nov 23:50 to now.',
    ])
  })

  it('before the hour after has ended, on a service’s chart, under that line, ends at now from where the log starts', () => {
    vi.useFakeTimers({ now: at(12, 15, 5), toFake: ['Date'] })
    show(read({ forSlo: false }), at(12, 14, 50))
    expect(lines()).toEqual(["Older activity isn't kept, so this starts at 12 Nov 14:50.", 'Nothing recorded for checkout from 14:50 to now.'])
  })
})
