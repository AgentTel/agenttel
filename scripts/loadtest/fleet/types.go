// Package fleet sends OTLP/HTTP traces shaped like a fleet of services, and summarizes what a load step recorded.
package fleet

import (
	"context"
	"time"

	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
)

// MaxOpsPerService is the server's cap on operation names per service: past it, names are stored as "__other__".
const MaxOpsPerService = 1000

// KeyHeader carries the ingest key.
const KeyHeader = "X-AgentTel-API-Key"

// Config is every flag of `fleet send`.
type Config struct {
	Services         int
	OpsPerService    int
	RPS              float64 // requests per second, per service
	SpansPerRequest  int
	Pods             int // senders per service
	ExportInterval   time.Duration
	MaxBatch         int
	ErrorRate        float64
	LatencyMS        float64 // the median SERVER span
	Deps             int     // services each service calls
	SampleRatio      float64
	Encoding         string // protobuf or json
	Gzip             bool
	Endpoint         string
	KeyFile          string
	Duration         time.Duration
	Seed             int64
	MaxRetries       int
	ReportEvery      time.Duration
	Out              string
	Scenario         string // none, error-burst, slow-dependency, new-operations
	ScenarioStart    time.Duration
	ScenarioSeconds  int
	ScenarioServices int
	ScenarioFactor   float64
	StartTime        time.Time // zero: now
}

// Plan is the fleet: its services, their operations and whom each calls.
type Plan struct {
	Services []Service
}

// Service is one service of the fleet.
type Service struct {
	Index int // 0-based
	Name  string
	Ops   []Operation
	Deps  []int // indexes of the services it calls, each higher than its own
}

// Operation is one operation of a service, with its own latency profile.
type Operation struct {
	Name     string // "GET /api/r0001"
	Method   string
	Route    string
	MedianMS float64
}

// Trace is one request at a service: its id, whether head sampling kept it, and its spans when it did.
type Trace struct {
	ID    [16]byte
	Kept  bool
	Start time.Time
	End   time.Time
	Spans []*tracepb.Span
}

// Batch is one export request, encoded.
type Batch struct {
	Body    []byte
	Headers map[string]string
	Spans   int
}

// Result is what one export request got back.
type Result struct {
	Code       int // 0 when the request got no response
	RetryAfter time.Duration
	Err        error
	Latency    time.Duration
}

// Clock is the wall clock a sender paces itself by.
type Clock interface {
	Now() time.Time
	SleepUntil(ctx context.Context, t time.Time) error
}

// Transport sends one export request.
type Transport interface {
	Send(ctx context.Context, b Batch) Result
}

// ReportLine is one line of `send`'s report: counts over the interval since the last line.
type ReportLine struct {
	T               float64          `json:"t"` // Unix seconds
	TargetSpans     float64          `json:"target_spans"`
	BuiltSpans      int64            `json:"built_spans"`
	SentSpans       int64            `json:"sent_spans"` // in requests answered 2xx
	Requests        map[string]int64 `json:"requests"`   // by HTTP status code
	TransportErrors int64            `json:"transport_errors"`
	AckP50MS        float64          `json:"ack_p50_ms"`
	AckP95MS        float64          `json:"ack_p95_ms"`
	AckP99MS        float64          `json:"ack_p99_ms"`
	AckHist         []int64          `json:"ack_hist"` // counts per AckBucketsMS bucket, the last one +Inf
	QueueDrops      int64            `json:"queue_drops"`
	Behind          int64            `json:"behind"` // sender steps that started more than a step late
}

// Totals is the report's last line.
type Totals struct {
	Totals ReportLine     `json:"totals"`
	Flags  map[string]any `json:"flags"`
}

// AckBucketsMS are the upper bounds of the ack latency histogram in report lines; a last bucket is +Inf.
var AckBucketsMS = []float64{1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000}
