import { describe, expect, it } from 'vitest'
import { INGEST_KEY_HEADER, OTLP_ENDPOINT, SNIPPETS } from '../otlp-snippets'

// #167: the Quick Start showed port 4320 and AgentTelSDK builder calls that don't exist.
describe('Data Sources Quick Start snippets', () => {
  it('point at the ingest service on 4318', () => {
    expect(OTLP_ENDPOINT).toBe('http://localhost:4318')
    for (const snippet of Object.values(SNIPPETS)) {
      expect(snippet).not.toContain('4320')
      expect(snippet).not.toContain(':8000')
    }
  })

  it('send the ingest key in the header ingest reads', () => {
    for (const [lang, snippet] of Object.entries(SNIPPETS)) {
      if (lang === 'go') continue // reads the variables from the "Any SDK" tab
      expect(snippet, lang).toContain(INGEST_KEY_HEADER)
    }
    expect(INGEST_KEY_HEADER).toBe('X-AgentTel-API-Key')
  })

  it('use plain OpenTelemetry, not an AgentTel SDK API that does not exist', () => {
    for (const snippet of Object.values(SNIPPETS)) {
      expect(snippet).not.toMatch(/AgentTelSDK|sdk\.start\(\)|agenttel\.NewSDK/)
    }
  })

  it('ask for the HTTP protocol wherever an SDK might default to gRPC', () => {
    for (const lang of ['env', 'python', 'node'] as const) {
      expect(SNIPPETS[lang]).toContain('OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf')
    }
  })
})
