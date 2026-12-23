import { describe, expect, it } from 'vitest'
import {
  CONTAINER_ENDPOINT,
  INGEST_KEY_HEADER,
  KEY_PLACEHOLDER,
  SERVICE_PLACEHOLDER,
  SNIPPET_LANGS,
  composeParts,
  snippetParts,
  snippetText,
  type SnippetValues,
} from '../otlp-snippets'

const VALUES: SnippetValues = { endpoint: 'http://agenttel.internal:4318', key: 'at_fake5a90d24f', service: 'checkout' }
const text = (lang: (typeof SNIPPET_LANGS)[number], values: SnippetValues = VALUES) => snippetText(snippetParts(lang, values))

// The Quick Start once showed port 4320 and AgentTelSDK builder calls that don't exist.
// This server's address, the key and the service name are filled in.
describe('Connect your app snippets', () => {
  it("fill in this server's address, the key and the service name", () => {
    for (const lang of SNIPPET_LANGS) {
      const snippet = text(lang)
      expect(snippet, lang).toContain('http://agenttel.internal:4318')
      expect(snippet, lang).toContain('at_fake5a90d24f')
      expect(snippet, lang).not.toContain('4320')
      expect(snippet, lang).not.toContain(':8000')
    }
    for (const lang of ['env', 'python', 'node', 'java', 'go', 'curl'] as const) {
      expect(text(lang), lang).toContain('checkout')
    }
  })

  it('highlight exactly the values filled in', () => {
    const fills = snippetParts('env', VALUES).flatMap(p => (typeof p === 'string' || p.kind !== 'fill' ? [] : [p.text]))
    expect(fills).toEqual(['http://agenttel.internal:4318', 'at_fake5a90d24f', 'checkout'])
  })

  it('send the key in the header ingest reads, and leave it out when auth is off', () => {
    expect(INGEST_KEY_HEADER).toBe('X-AgentTel-API-Key')
    for (const lang of SNIPPET_LANGS) {
      expect(text(lang), lang).toContain(INGEST_KEY_HEADER)
      expect(text(lang, { ...VALUES, key: null }), lang).not.toContain(INGEST_KEY_HEADER)
    }
  })

  it('use the placeholders when there is no key to show or no service name yet', () => {
    const snippet = text('env', { ...VALUES, key: KEY_PLACEHOLDER, service: '  ' })
    expect(snippet).toContain(`${INGEST_KEY_HEADER}=${KEY_PLACEHOLDER}`)
    expect(snippet).toContain(`OTEL_SERVICE_NAME=${SERVICE_PLACEHOLDER}`)
  })

  it('quote a service name the shell would split', () => {
    expect(text('env', { ...VALUES, service: "Bob's shop" })).toContain(`OTEL_SERVICE_NAME='Bob'\\''s shop'`)
    expect(text('curl', { ...VALUES, service: "Bob's shop" })).toContain(`"stringValue":"Bob'\\''s shop"`)
  })

  it('send one real span from cURL, to the traces path, without a trailing slash doubling up', () => {
    const snippet = text('curl', { ...VALUES, endpoint: 'https://agenttel.example.com/' })
    expect(snippet).toContain('https://agenttel.example.com/v1/traces')
    expect(snippet).toContain('"resourceSpans":[{')
    expect(snippet).toContain('"service.name"')
  })

  it('use plain OpenTelemetry, not an AgentTel SDK API that does not exist', () => {
    for (const lang of SNIPPET_LANGS) {
      expect(text(lang)).not.toMatch(/AgentTelSDK|sdk\.start\(\)|agenttel\.NewSDK/)
    }
  })

  it('give a Collector a config it can start with, batching included', () => {
    const snippet = text('collector')
    expect(snippet).toContain('processors:\n  batch: {}\nexporters:')
    expect(snippet).toMatch(/receivers: \[otlp\]\n {6}processors: \[batch\]\n {6}exporters: \[otlphttp\/agenttel\]$/)
  })

  // Apps that send OTLP/HTTP reach a Collector only through an http receiver
  it('give a Collector in a container an http receiver on 4318', () => {
    const snippet = text('collector', { ...VALUES, endpoint: CONTAINER_ENDPOINT })
    expect(snippet).toContain('grpc:\n        endpoint: 0.0.0.0:4317\n')
    expect(snippet).toContain('http:\n        endpoint: 0.0.0.0:4318\n')
  })

  it("give a Collector on AgentTel's machine an http receiver on 4319, since AgentTel holds 4318 there", () => {
    const snippet = text('collector')
    expect(snippet).toContain("http:\n        endpoint: 0.0.0.0:4319  # 4318 is AgentTel's on this machine: point your apps here\n")
    expect(snippet).not.toContain('0.0.0.0:4318')
  })

  it("put a Collector on the server's network and leave it on its own", () => {
    const snippet = snippetText(composeParts('agenttel-otlp-14318'))
    expect(snippet).toContain("networks: [default, agenttel]  # keep any others it's on")
    expect(snippet).toMatch(/networks:\n {2}agenttel:\n {4}external: true\n {4}name: agenttel-otlp-14318$/)
  })

  it('ask for the HTTP protocol wherever an SDK might default to gRPC', () => {
    for (const lang of ['env', 'python', 'node', 'java', 'go'] as const) {
      expect(text(lang)).toContain('OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf')
    }
  })
})
