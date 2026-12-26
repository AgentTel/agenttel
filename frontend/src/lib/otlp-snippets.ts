// The setup snippets Connect your app hands out: plain OpenTelemetry pointed at
// AgentTel's ingest service. Every SDK and auto-instrumentation reads the same
// OTEL_EXPORTER_OTLP_* variables, so each snippet is the standard setup for its
// language, not an AgentTel-specific API. This server's address, the key and the
// service name are filled in: nothing to edit.

export const INGEST_KEY_HEADER = 'X-AgentTel-API-Key'
/** Where the key goes when the snippet can't show it (a viewer, or after the first span). */
export const KEY_PLACEHOLDER = 'YOUR_INGEST_KEY'
/** This server's address for a container on its otlp_network (docker-compose.yml). */
export const CONTAINER_ENDPOINT = 'http://agenttel:4318'
/** The service name until one is typed. */
export const SERVICE_PLACEHOLDER = 'your-service'

export type SnippetLang = 'env' | 'python' | 'node' | 'java' | 'go' | 'collector' | 'curl'

export const SNIPPET_LANGS: SnippetLang[] = ['env', 'python', 'node', 'java', 'go', 'collector', 'curl']

export const SNIPPET_LABELS: Record<SnippetLang, string> = {
  env: 'Any SDK',
  python: 'Python',
  node: 'Node.js',
  java: 'Java',
  go: 'Go',
  collector: 'Collector',
  curl: 'Test (cURL)',
}

export function isSnippetLang(value: string | null | undefined): value is SnippetLang {
  return SNIPPET_LANGS.includes(value as SnippetLang)
}

export interface SnippetValues {
  /** Where apps send OTLP: the server's `otlp_endpoint`, without /v1. */
  endpoint: string
  /** The ingest key, or KEY_PLACEHOLDER; null when the server takes data without one (auth off). */
  key: string | null
  /** OTEL_SERVICE_NAME; SERVICE_PLACEHOLDER when empty. */
  service: string
}

/** A run of snippet text: plain, a value filled in for you (highlighted), or a comment. */
export type SnippetPart = string | { text: string; kind: 'fill' | 'comment' }

const fill = (text: string): SnippetPart => ({ text, kind: 'fill' })
const comment = (text: string): SnippetPart => ({ text, kind: 'comment' })

/** A template whose values are parts (or runs of parts), kept apart so they can be highlighted. */
function s(strings: TemplateStringsArray, ...values: (SnippetPart | SnippetPart[])[]): SnippetPart[] {
  const out: SnippetPart[] = []
  strings.forEach((text, i) => {
    if (text) out.push(text)
    const value = values[i]
    if (value === undefined) return
    if (Array.isArray(value)) out.push(...value)
    else out.push(value)
  })
  return out
}

/** A value as one shell word: as it is when that's safe, else in single quotes. */
function shellWord(value: string): string {
  return /^[A-Za-z0-9._/:@-]+$/.test(value) ? value : `'${value.replace(/'/g, `'\\''`)}'`
}

/** The service name as a JSON string inside a single-quoted shell argument. */
function jsonInShell(value: string): string {
  return JSON.stringify(value).replace(/'/g, `'\\''`)
}

function envLines({ endpoint, key, service }: SnippetValues): SnippetPart[] {
  return s`export OTEL_EXPORTER_OTLP_ENDPOINT=${fill(shellWord(endpoint))}
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
${key ? s`export OTEL_EXPORTER_OTLP_HEADERS=${INGEST_KEY_HEADER}=${fill(shellWord(key))}\n` : []}export OTEL_SERVICE_NAME=${fill(shellWord(service))}`
}

/** The span the cURL test sends. The server leaves it out of what SLOs cover (TEST_OPERATION in models/service.py). */
export const TEST_OPERATION = 'GET /agenttel-test'

/**
 * One real span, so step 3 sees it arrive, sent by `curl`: the command, up to its arguments. The span's IDs and times
 * come from the clock of the shell it's pasted into, so a later run sends a new one.
 */
function curlTest(curl: SnippetPart[], { endpoint, key, service }: SnippetValues): SnippetPart[] {
  return s`${comment('# Sends one test span; a 200 means the address and the key work')}
${curl} -i -X POST ${fill(shellWord(`${endpoint}/v1/traces`))} \\
  -H "Content-Type: application/json" \\
${key ? s`  -H "${INGEST_KEY_HEADER}: ${fill(key)}" \\
` : []}  -d '{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":${fill(jsonInShell(service))}}}]},"scopeSpans":[{"spans":[{"traceId":"0000000000000000000000'$(date +%s)'","spanId":"000000'$(date +%s)'","name":"${TEST_OPERATION}","kind":2,"startTimeUnixNano":'$(date +%s)'000000000,"endTimeUnixNano":'$(date +%s)'000000000}]}]}]}'`
}

const BUILDERS: Record<SnippetLang, (v: SnippetValues) => SnippetPart[]> = {
  env: v => s`${comment('# Every OpenTelemetry SDK and auto-instrumentation reads these')}
${envLines(v)}`,

  python: v => s`pip install opentelemetry-distro opentelemetry-exporter-otlp-proto-http
opentelemetry-bootstrap -a install

${envLines(v)}
opentelemetry-instrument python app.py`,

  node: v => s`npm install @opentelemetry/api @opentelemetry/auto-instrumentations-node

${envLines(v)}
node --require @opentelemetry/auto-instrumentations-node/register app.js`,

  java: v => s`curl -LO https://github.com/open-telemetry/opentelemetry-java-instrumentation/releases/latest/download/opentelemetry-javaagent.jar

${envLines(v)}
java -javaagent:opentelemetry-javaagent.jar -jar app.jar`,

  go: v => s`${comment('# Set these where your app starts; otlptracehttp.New reads them')}
${envLines(v)}

${comment('// go get go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp')}
import (
    "context"
    "log"

    "go.opentelemetry.io/otel"
    "go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
    sdktrace "go.opentelemetry.io/otel/sdk/trace"
)

exporter, err := otlptracehttp.New(context.Background())
if err != nil {
    log.Fatal(err)
}
tp := sdktrace.NewTracerProvider(sdktrace.WithBatcher(exporter))
defer tp.Shutdown(context.Background())
otel.SetTracerProvider(tp)`,

  // Apps that send OTLP/HTTP need the http receiver. Beside AgentTel, its ingest already
  // holds 4318 (docker-compose.yml), so a Collector there listens on 4319.
  collector: ({ endpoint, key }) => s`${comment('# Have a config already? Add the exporter, and list it under traces')}
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317
      http:
${endpoint === CONTAINER_ENDPOINT
    ? s`        endpoint: 0.0.0.0:4318
`
    : s`        endpoint: 0.0.0.0:4319  ${comment("# 4318 is AgentTel's on this machine: point your apps here")}
`}processors:
  batch: {}
exporters:
  otlphttp/agenttel:  ${comment('# newer Collectors call this otlp_http')}
    endpoint: ${fill(endpoint)}
${key ? s`    headers:
      ${INGEST_KEY_HEADER}: ${fill(key)}
` : []}service:
  pipelines:
    traces:
      receivers: [otlp]
      processors: [batch]
      exporters: [otlphttp/agenttel]`,

  curl: v => curlTest(['curl'], v),
}

/** The cURL test run in a throwaway container on this server's network, where its address is CONTAINER_ENDPOINT. */
export function testFromContainerParts(network: string, { key, service }: Omit<SnippetValues, 'endpoint'>): SnippetPart[] {
  return curlTest(s`docker run --rm --network ${fill(shellWord(network))} curlimages/curl`, {
    endpoint: CONTAINER_ENDPOINT,
    key,
    service: service.trim() || SERVICE_PLACEHOLDER,
  })
}

/** The snippet for a language, in parts: the filled-in values and comments kept apart. */
export function snippetParts(lang: SnippetLang, values: SnippetValues): SnippetPart[] {
  const service = values.service.trim() || SERVICE_PLACEHOLDER
  return BUILDERS[lang]({ ...values, endpoint: values.endpoint.replace(/\/+$/, ''), service })
}

/** What joins this server's network: its service name in a docker-compose.yml, and the comments beside it. */
interface ComposeService {
  name: string
  file: string
  note: string
}

export const COLLECTOR_SERVICE: ComposeService = {
  name: 'otel-collector',
  file: "# docker-compose.yml of your Collector's project",
  note: "# your Collector's service name",
}
export const APP_SERVICE: ComposeService = {
  name: 'app',
  file: "# docker-compose.yml of your app's project",
  note: "# your app's service name",
}

/** The docker-compose.yml lines that put a Collector, or an app, on this server's network. */
export function composeParts(network: string, { name, file, note }: ComposeService = COLLECTOR_SERVICE): SnippetPart[] {
  return s`${comment(file)}
services:
  ${name}:  ${comment(note)}
    networks: [default, agenttel]  ${comment("# keep any others it's on")}
networks:
  agenttel:
    external: true
    name: ${fill(network)}`
}

/** The command that puts a running container on this server's network. */
export function networkConnectParts(network: string): SnippetPart[] {
  return s`docker network connect ${fill(shellWord(network))} <container>`
}

/** The text to copy. */
export function snippetText(parts: SnippetPart[]): string {
  return parts.map(p => (typeof p === 'string' ? p : p.text)).join('')
}
