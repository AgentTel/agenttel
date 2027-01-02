package fleet

import (
	"encoding/binary"
	"fmt"
	"math"
	"math/rand/v2"
	"time"

	commonpb "go.opentelemetry.io/proto/otlp/common/v1"
	resourcepb "go.opentelemetry.io/proto/otlp/resource/v1"
	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
)

// W3C trace flags on each span: sampled (0x01) and random trace id (0x02, Trace Context Level 2).
const spanFlags = 0x01 | 0x02

// Generator builds the fleet's requests. Each (service, pod) sender has its own seeded randomness, so what a sender
// makes doesn't depend on the others or on timing.
type Generator struct {
	cfg        Config
	plan       *Plan
	threshold  uint64
	traceState string
	start      time.Time
	chosen     map[int]bool
	slowTarget int // slow-dependency: the service whose calls are slow; -1 otherwise
	winStart   time.Time
	winEnd     time.Time
	key        string // the ingest key, sent in KeyHeader
}

// NewGenerator is the generator for a plan; a zero cfg.StartTime means now.
func NewGenerator(cfg Config, plan *Plan) *Generator {
	if plan == nil {
		return nil
	}
	start := cfg.StartTime
	if start.IsZero() {
		start = time.Now()
	}
	g := &Generator{cfg: cfg, plan: plan, threshold: Threshold(cfg.SampleRatio), start: start, slowTarget: -1,
		chosen: map[int]bool{}}
	if g.threshold > 0 {
		g.traceState = "ot=th:" + ThresholdString(g.threshold)
	}
	if cfg.Scenario != "none" && cfg.Scenario != "" {
		chosen := plan.Chosen(cfg.ScenarioServices)
		for _, c := range chosen {
			g.chosen[c] = true
		}
		if cfg.Scenario == "slow-dependency" && len(chosen) > 0 {
			g.slowTarget = chosen[0]
		}
		g.winStart = start.Add(cfg.ScenarioStart)
		g.winEnd = g.winStart.Add(time.Duration(cfg.ScenarioSeconds) * time.Second)
	}
	return g
}

// Sender is one pod of one service: its requests on their schedule, and its batch queue when it runs.
type Sender struct {
	g        *Generator
	svc      *Service
	pod      int
	rng      *rand.Rand
	period   time.Duration // between this pod's requests
	phase    time.Duration
	next     int64 // the next request's number
	resource *resourcepb.Resource
	// exportPhase is where in the export interval this pod's timer runs: pods start at different times, so a
	// fleet's exports are spread over the interval, not sent all at once
	exportPhase time.Duration
}

// NewSender is the sender for a service (0-based) and pod (0-based).
func (g *Generator) NewSender(service, pod int) *Sender {
	if g == nil || service < 0 || service >= len(g.plan.Services) {
		return nil
	}
	svc := &g.plan.Services[service]
	seed := uint64(g.cfg.Seed)*0x9e3779b97f4a7c15 + uint64(service)<<20 + uint64(pod)
	rng := rand.New(rand.NewPCG(seed, 0xf1ee7_5e4d))
	period := time.Duration(float64(time.Second) * float64(g.cfg.Pods) / g.cfg.RPS)
	if period <= 0 {
		period = 1
	}
	s := &Sender{g: g, svc: svc, pod: pod, rng: rng, period: period,
		phase: time.Duration(rng.Int64N(int64(period)))}
	if g.cfg.ExportInterval > 0 { // its own stream, so the requests are the same whatever the interval
		s.exportPhase = time.Duration(rand.New(rand.NewPCG(seed, 0xe4b0_7e75)).Int64N(int64(g.cfg.ExportInterval)))
	}
	s.resource = &resourcepb.Resource{Attributes: []*commonpb.KeyValue{
		str("service.name", svc.Name),
		str("service.instance.id", fmt.Sprintf("%s-pod-%d", svc.Name, pod+1)),
		str("deployment.environment.name", "loadtest"),
	}}
	return s
}

// nextStart is when the sender's next request starts.
func (s *Sender) nextStart() time.Time {
	return s.g.start.Add(s.phase + time.Duration(s.next)*s.period)
}

func (s *Sender) inWindow(t time.Time) bool {
	return !s.g.winStart.IsZero() && !t.Before(s.g.winStart) && t.Before(s.g.winEnd)
}

func (s *Sender) id16() (id [16]byte) {
	binary.BigEndian.PutUint64(id[:8], s.rng.Uint64())
	binary.BigEndian.PutUint64(id[8:], s.rng.Uint64())
	return id
}

func (s *Sender) id8() []byte {
	b := make([]byte, 8)
	binary.BigEndian.PutUint64(b, s.rng.Uint64()|1) // never all zeros
	return b
}

// NextTrace is the sender's next request, on its schedule. A trace head sampling drops is never built.
func (s *Sender) NextTrace() Trace {
	if s == nil {
		return Trace{}
	}
	cfg := s.g.cfg
	start := s.nextStart()
	s.next++
	tr := Trace{ID: s.id16(), Start: start}
	tr.Kept = Keep(tr.ID, s.g.threshold)
	if !tr.Kept {
		return tr
	}
	r := s.rng

	// The operation: one of the service's, or, under new-operations, one of the new names so far too.
	ops := len(s.svc.Ops)
	fresh := 0
	if cfg.Scenario == "new-operations" && s.g.chosen[s.svc.Index] && s.inWindow(start) {
		fresh = int(start.Sub(s.g.winStart)/time.Minute) + 1
	}
	pick := r.IntN(ops + fresh)
	var op Operation
	if pick < ops {
		op = s.svc.Ops[pick]
	} else {
		route := fmt.Sprintf("/api/n%04d", pick-ops+1)
		op = Operation{Name: "GET " + route, Method: "GET", Route: route, MedianMS: cfg.LatencyMS}
	}

	// Its time, whether it fails and how, drawn the same way in every scenario so only the scenario differs.
	rootNS := int64(op.MedianMS * math.Exp(latencySpread*r.NormFloat64()) * 1e6)
	rootNS = max(rootNS, 1000)
	failDraw, codeDraw := r.Float64(), r.Float64()
	rate := cfg.ErrorRate
	if cfg.Scenario == "error-burst" && s.g.chosen[s.svc.Index] && s.inWindow(start) {
		rate = cfg.factor()
	}
	failed := failDraw < rate
	with500 := failed && codeDraw < 0.5

	traceID := tr.ID[:]
	rootID := s.id8()
	children := cfg.SpansPerRequest - 1
	targets := make([]int, 0, len(s.svc.Deps)+1)
	targets = append(targets, s.svc.Deps...)
	targets = append(targets, -1) // the service's database
	childNS := make([]int64, children)
	var sum int64
	for i := range childNS {
		d := int64(float64(rootNS) * 0.8 / float64(children) * (0.5 + 0.5*r.Float64()))
		d = max(d, 1)
		if t := targets[i%len(targets)]; t >= 0 && t == s.g.slowTarget && s.inWindow(start) {
			d = int64(float64(d) * cfg.factor())
		}
		childNS[i] = d
		sum += d
	}
	gap := int64(float64(rootNS) * 0.2 / float64(children+1))
	if total := sum + gap*int64(children+1); total > rootNS {
		rootNS = total
	}

	startNS := uint64(start.UnixNano())
	status := 200
	if with500 {
		status = 500
	}
	root := &tracepb.Span{
		TraceId: traceID, SpanId: rootID, TraceState: s.g.traceState, Flags: spanFlags,
		Name: op.Name, Kind: tracepb.Span_SPAN_KIND_SERVER,
		StartTimeUnixNano: startNS, EndTimeUnixNano: startNS + uint64(rootNS),
		Attributes: []*commonpb.KeyValue{
			str("http.request.method", op.Method), str("http.route", op.Route),
			integer("http.response.status_code", int64(status)),
		},
	}
	if failed {
		root.Status = &tracepb.Status{Code: tracepb.Status_STATUS_CODE_ERROR}
	}
	spans := make([]*tracepb.Span, 0, cfg.SpansPerRequest)
	spans = append(spans, root)
	at := startNS + uint64(gap)
	for i, d := range childNS {
		child := &tracepb.Span{
			TraceId: traceID, SpanId: s.id8(), ParentSpanId: rootID, TraceState: s.g.traceState, Flags: spanFlags,
			Kind: tracepb.Span_SPAN_KIND_CLIENT, StartTimeUnixNano: at, EndTimeUnixNano: at + uint64(d),
		}
		if t := targets[i%len(targets)]; t >= 0 {
			dep := s.g.plan.Services[t].Name
			child.Name = "GET " + dep
			child.Attributes = []*commonpb.KeyValue{
				str("peer.service", dep), str("server.address", dep), str("http.request.method", "GET"),
				integer("http.response.status_code", 200),
			}
		} else {
			db := s.svc.Name + "-db"
			child.Name = "SELECT " + db
			// Both names of the database system: older SDKs send db.system, and during the
			// semantic conventions' transition many send both.
			child.Attributes = []*commonpb.KeyValue{
				str("db.system.name", "postgresql"), str("db.system", "postgresql"), str("server.address", db),
			}
		}
		spans = append(spans, child)
		at += uint64(d + gap)
	}
	tr.Spans = spans
	tr.End = time.Unix(0, int64(root.EndTimeUnixNano))
	return tr
}

// Request is one export request from this sender: its resource and the spans.
func (s *Sender) Request(spans []*tracepb.Span) *tracepb.TracesData {
	if s == nil {
		return nil
	}
	return &tracepb.TracesData{ResourceSpans: []*tracepb.ResourceSpans{{
		Resource: s.resource,
		ScopeSpans: []*tracepb.ScopeSpans{{
			Scope: &commonpb.InstrumentationScope{Name: "agenttel-loadtest-fleet"},
			Spans: spans,
		}},
	}}}
}

func str(k, v string) *commonpb.KeyValue {
	return &commonpb.KeyValue{Key: k, Value: &commonpb.AnyValue{Value: &commonpb.AnyValue_StringValue{StringValue: v}}}
}

func integer(k string, v int64) *commonpb.KeyValue {
	return &commonpb.KeyValue{Key: k, Value: &commonpb.AnyValue{Value: &commonpb.AnyValue_IntValue{IntValue: v}}}
}
