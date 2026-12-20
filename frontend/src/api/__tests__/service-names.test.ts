import { afterEach, describe, expect, it, vi } from 'vitest'
import { ok, stubApi } from '@/test/apiStub'
import { api } from '../client'

/** A service's name is one part of the path, whatever characters it has. */
describe('a request for one service', () => {
  afterEach(() => vi.unstubAllGlobals())

  it.each(['checkout', 'cart:6379', 'web [eu]', 'shop?beta', 'shop#2', '50%', 'team/checkout'])('asks for %s', async name => {
    const stub = stubApi({
      'GET /api/services/:name': () => ok({}),
      'GET /api/metrics/:name/timeseries': () => ok([]),
    })

    await api.getService(name, { from: 'now-1h', to: 'now' })
    await api.getTimeseries(name, 'GET /users/:id', 'error_rate', 'a', 'b')
    await api.getChartTimeseries(name, 'GET /users/:id', 'error_rate', 'a', 'b')

    expect(stub.unhandled).toEqual([])
    expect(stub.calls.map(c => c.params.name)).toEqual([name, name, name])
    expect(stub.calls.map(c => c.query.get('from') ?? c.query.get('operation'))).toEqual(['now-1h', 'GET /users/:id', 'GET /users/:id'])
  })
})
