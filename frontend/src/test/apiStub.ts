import { vi } from 'vitest'

/**
 * The API, answered in the test: `fetch` is replaced by a router of handlers by method and path, as MSW
 * would answer them ("GET /api/slos/:id/breakdown"), so a screen's own client builds the
 * request and reads the envelope. Each call is recorded. A request no handler takes is a 404, and
 * `unhandled` lists it.
 */

export interface StubRequest {
  method: string
  path: string
  query: URLSearchParams
  /** The path's named parts: `:id` in the route. */
  params: Record<string, string>
}

export interface StubResponse {
  status: number
  body: unknown
  headers?: Record<string, string>
}

export type StubHandler = (req: StubRequest) => StubResponse | Promise<StubResponse>

/** A 200 in the house envelope. */
export function ok(data: unknown, meta: Record<string, unknown> = {}): StubResponse {
  return { status: 200, body: { data, error: null, meta: { timestamp: new Date().toISOString(), ...meta } } }
}

/** A route's own refusal, as FastAPI gives it: `{"detail": "…"}`. */
export function refused(status: number, detail: string): StubResponse {
  return { status, body: { detail } }
}

/** A failure in the envelope: 503 when the store can't answer, 422 when the read is too costly. */
export function failed(status: number, error: string, headers?: Record<string, string>): StubResponse {
  return { status, body: { data: null, error }, headers }
}

export interface ApiStub {
  /** Every request, in order. */
  calls: StubRequest[]
  /** Requests no handler took. */
  unhandled: StubRequest[]
  /** Adds handlers, or replaces those for the same routes. */
  use: (routes: Record<string, StubHandler>) => void
  /** The calls to one route: "GET /api/slos/:id/breakdown". */
  callsTo: (route: string) => StubRequest[]
}

function match(route: string, method: string, path: string): Record<string, string> | null {
  const [routeMethod, routePath = ''] = route.split(' ')
  if (routeMethod !== method) return null
  const want = routePath.split('/')
  const got = path.split('/')
  if (want.length !== got.length) return null
  const params: Record<string, string> = {}
  for (let i = 0; i < want.length; i++) {
    const w = want[i] as string
    const g = got[i] as string
    if (w.startsWith(':')) params[w.slice(1)] = decodeURIComponent(g)
    else if (w !== g) return null
  }
  return params
}

/** Replaces `fetch` with the routes given; `vi.unstubAllGlobals()` (or restoreAllMocks' cleanup) puts it back. */
export function stubApi(routes: Record<string, StubHandler> = {}): ApiStub {
  const table: Record<string, StubHandler> = { ...routes }
  const stub: ApiStub = {
    calls: [],
    unhandled: [],
    use: more => Object.assign(table, more),
    callsTo: route => stub.calls.filter(c => match(route, c.method, c.path) != null),
  }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input instanceof Request ? input.url : input), 'http://localhost')
      const method = (init?.method ?? 'GET').toUpperCase()
      const req: StubRequest = { method, path: url.pathname, query: url.searchParams, params: {} }
      stub.calls.push(req)
      for (const [route, handler] of Object.entries(table)) {
        const params = match(route, method, url.pathname)
        if (params) {
          req.params = params
          const res = await handler(req)
          return new Response(JSON.stringify(res.body), {
            status: res.status,
            headers: { 'Content-Type': 'application/json', ...res.headers },
          })
        }
      }
      stub.unhandled.push(req)
      return new Response(JSON.stringify({ detail: 'Not found' }), { status: 404, headers: { 'Content-Type': 'application/json' } })
    }),
  )
  return stub
}
