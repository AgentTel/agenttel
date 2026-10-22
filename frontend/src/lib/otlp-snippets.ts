// Quick Start snippets for the Data Sources page (#167): plain OpenTelemetry pointed at
// AgentTel's ingest service, as in docs/guides/plain-opentelemetry.md. Every SDK and
// auto-instrumentation reads the same OTEL_EXPORTER_OTLP_* variables, so each snippet is
// the standard setup for its language, not an AgentTel-specific API.

// The ingest service (OTLP/HTTP). Behind a reverse proxy, /v1/* on the AgentTel host.
export const OTLP_ENDPOINT = 'http://localhost:4318'
export const INGEST_KEY_HEADER = 'X-AgentTel-API-Key'

export type SnippetLang = 'env' | 'python' | 'node' | 'java' | 'go' | 'collector' | 'curl'

export const SNIPPET_LABELS: Record<SnippetLang, string> = {
  env: 'Any SDK',
  python: 'Python',
  node: 'Node.js',
  java: 'Java',
  go: 'Go',
  collector: 'Collector',
  curl: 'Test (cURL)',
}

const ENV = `export OTEL_EXPORTER_OTLP_ENDPOINT=${OTLP_ENDPOINT}
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_HEADERS=${INGEST_KEY_HEADER}=YOUR_INGEST_KEY
export OTEL_SERVICE_NAME=checkout-api`

export const SNIPPETS: Record<SnippetLang, string> = {
  env: `# Every OpenTelemetry SDK and auto-instrumentation reads these
${ENV}`,
  python: `pip install opentelemetry-distro opentelemetry-exporter-otlp-proto-http
opentelemetry-bootstrap -a install

${ENV}
opentelemetry-instrument python app.py`,
  node: `npm install @opentelemetry/api @opentelemetry/auto-instrumentations-node

${ENV}
node --require @opentelemetry/auto-instrumentations-node/register app.js`,
  java: `curl -LO https://github.com/open-telemetry/opentelemetry-java-instrumentation/releases/latest/download/opentelemetry-javaagent.jar

${ENV}
java -javaagent:opentelemetry-javaagent.jar -jar app.jar`,
  go: `// go get go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp
// Run with the OTEL_EXPORTER_OTLP_* and OTEL_SERVICE_NAME variables from "Any SDK".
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
  collector: `# OpenTelemetry Collector in front (e.g. for gRPC exporters)
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317
exporters:
  otlphttp/agenttel:
    endpoint: ${OTLP_ENDPOINT}
    headers:
      ${INGEST_KEY_HEADER}: YOUR_INGEST_KEY
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [otlphttp/agenttel]`,
  curl: `# 200 means the ingest service is up and the key works
curl -i -X POST ${OTLP_ENDPOINT}/v1/traces \\
  -H "Content-Type: application/json" \\
  -H "${INGEST_KEY_HEADER}: YOUR_INGEST_KEY" \\
  -d '{"resourceSpans": []}'`,
}
