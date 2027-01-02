package fleet

import (
	"math"
	"strings"
	"testing"
	"time"

	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
)

func mustPlan(t *testing.T, cfg Config) *Plan {
	t.Helper()
	plan, err := NewPlan(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return plan
}

func testConfig() Config {
	c := DefaultConfig()
	c.Services, c.OpsPerService, c.Deps = 12, 5, 2
	c.StartTime = time.Date(2030, 1, 2, 3, 4, 5, 0, time.UTC)
	return c
}

// F1
func TestFleetPlan(t *testing.T) {
	cfg := testConfig()
	plan, err := NewPlan(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if len(plan.Services) != cfg.Services {
		t.Fatalf("services: %d, want %d", len(plan.Services), cfg.Services)
	}
	names := map[string]bool{}
	for i, s := range plan.Services {
		if s.Index != i || !strings.HasPrefix(s.Name, "svc-") {
			t.Fatalf("service %d: %+v", i, s)
		}
		if len(s.Ops) != cfg.OpsPerService {
			t.Fatalf("%s has %d operations, want %d", s.Name, len(s.Ops), cfg.OpsPerService)
		}
		for _, op := range s.Ops {
			key := s.Name + " " + op.Name
			if names[key] {
				t.Fatalf("duplicate %s", key)
			}
			names[key] = true
			if op.Name != op.Method+" "+op.Route || !strings.HasPrefix(op.Route, "/api/r") || op.MedianMS <= 0 {
				t.Fatalf("operation %+v", op)
			}
		}
		if want := min(cfg.Deps, cfg.Services-1-i); len(s.Deps) != want {
			t.Fatalf("%s calls %d services, want %d", s.Name, len(s.Deps), want)
		}
		for _, d := range s.Deps {
			if d <= i || d >= cfg.Services {
				t.Fatalf("%s calls %d: not higher and inside the fleet, so the graph could loop", s.Name, d)
			}
		}
	}
	if len(names) != cfg.Services*cfg.OpsPerService {
		t.Fatalf("%d unique names, want %d", len(names), cfg.Services*cfg.OpsPerService)
	}
	again := mustPlan(t, cfg)
	for i := range plan.Services {
		a, b := plan.Services[i], again.Services[i]
		if a.Name != b.Name || len(a.Deps) != len(b.Deps) || a.Ops[0] != b.Ops[0] {
			t.Fatalf("a seed makes one plan: %+v vs %+v", a, b)
		}
		for j := range a.Deps {
			if a.Deps[j] != b.Deps[j] {
				t.Fatalf("deps differ for %s", a.Name)
			}
		}
	}
	other := cfg
	other.Seed = 2
	if p2 := mustPlan(t, other); p2.Services[0].Ops[0].MedianMS == plan.Services[0].Ops[0].MedianMS {
		t.Fatalf("another seed, another latency profile")
	}

	cfg.OpsPerService = MaxOpsPerService + 1
	if _, err := NewPlan(cfg); err == nil {
		t.Fatal("--ops-per-service 1001 must be refused")
	}
	if err := cfg.Validate(); err == nil {
		t.Fatal("Validate must refuse --ops-per-service 1001")
	}
}

// F2
func TestSamplingThreshold(t *testing.T) {
	cases := []struct {
		p  float64
		th string
	}{
		{0.5, "8"},
		{0.25, "c"},
		{0.1, "e6666666666666"},
		{0.01, "fd70a3d70a3d71"},
		{1.0 / 3, "aaaaaaaaaaaaac"},
	}
	for _, c := range cases {
		T := Threshold(c.p)
		// The spec's integer form: T = (1 - p) * 2^56, rounded; here as 2^56 - round(p * 2^56).
		want := uint64(1<<56) - uint64(math.Round(c.p*(1<<56)))
		if T != want {
			t.Errorf("p=%v: T=%x, want %x", c.p, T, want)
		}
		if got := ThresholdString(T); got != c.th {
			t.Errorf("p=%v: th=%q, want %q", c.p, got, c.th)
		}
		if adj := AdjustedCount(ThresholdString(T)); math.Abs(adj-1/c.p) > 1e-9*(1/c.p) {
			t.Errorf("p=%v: the server's adjusted count %v, want 1/p=%v", c.p, adj, 1/c.p)
		}
	}
	if Threshold(1) != 0 {
		t.Errorf("p=1: T=%x, want 0", Threshold(1))
	}
	// The spec's own example: 1 % at 5 digits of precision is fd70a4; at full precision its first digits are fd70a.
	if got := ThresholdString(Threshold(0.01)); !strings.HasPrefix(got, "fd70a") {
		t.Errorf("1 %%: %s", got)
	}
}

// F3
func TestSamplingIsPerTrace(t *testing.T) {
	cfg := testConfig()
	cfg.SampleRatio = 0.25
	plan := mustPlan(t, cfg)
	gen := NewGenerator(cfg, plan)
	s := gen.NewSender(0, 0)
	T := Threshold(cfg.SampleRatio)
	const n = 100_000
	kept := 0
	for i := 0; i < n; i++ {
		tr := s.NextTrace()
		r := uint64(0)
		for _, b := range tr.ID[9:] {
			r = r<<8 | uint64(b)
		}
		if Randomness(tr.ID) != r {
			t.Fatalf("R is the id's low 56 bits: %x vs %x", Randomness(tr.ID), r)
		}
		if tr.Kept != (r >= T) || Keep(tr.ID, T) != tr.Kept {
			t.Fatalf("kept when R >= T: R=%x T=%x kept=%v", r, T, tr.Kept)
		}
		if !tr.Kept {
			if len(tr.Spans) != 0 {
				t.Fatal("a dropped trace is never built")
			}
			continue
		}
		kept++
		if len(tr.Spans) != cfg.SpansPerRequest {
			t.Fatalf("a kept trace keeps all its spans: %d of %d", len(tr.Spans), cfg.SpansPerRequest)
		}
		for _, sp := range tr.Spans {
			if string(sp.TraceId) != string(tr.ID[:]) {
				t.Fatal("every span of a trace has its id")
			}
			if sp.TraceState != "ot=th:c" {
				t.Fatalf("tracestate %q", sp.TraceState)
			}
			if sp.Flags&0x02 == 0 || sp.Flags&0x01 == 0 {
				t.Fatalf("flags %x: sampled and random", sp.Flags)
			}
		}
	}
	share := float64(kept) / n
	t.Logf("kept %d of %d (%.4f) at p=%.2f", kept, n, share, cfg.SampleRatio)
	if math.Abs(share-cfg.SampleRatio) > 0.01 {
		t.Fatalf("kept share %.4f, want %.2f within 0.01", share, cfg.SampleRatio)
	}

	cfg.SampleRatio = 1
	plan = mustPlan(t, cfg)
	s = NewGenerator(cfg, plan).NewSender(0, 0)
	for i := 0; i < 100; i++ {
		tr := s.NextTrace()
		if !tr.Kept {
			t.Fatal("p=1 keeps every trace")
		}
		for _, sp := range tr.Spans {
			if sp.TraceState != "" {
				t.Fatalf("p=1 writes no th: %q", sp.TraceState)
			}
		}
	}
}

func attr(sp *tracepb.Span, key string) (string, bool) {
	for _, kv := range sp.Attributes {
		if kv.Key == key {
			return kv.Value.GetStringValue(), true
		}
	}
	return "", false
}

func intAttr(sp *tracepb.Span, key string) (int64, bool) {
	for _, kv := range sp.Attributes {
		if kv.Key == key {
			return kv.Value.GetIntValue(), true
		}
	}
	return 0, false
}

func keptTraces(t *testing.T, s *Sender, n int) []Trace {
	t.Helper()
	var out []Trace
	for i := 0; len(out) < n; i++ {
		if i > 100*n+1000 {
			t.Fatalf("only %d kept of %d", len(out), i)
		}
		if tr := s.NextTrace(); tr.Kept {
			out = append(out, tr)
		}
	}
	return out
}

// F4
func TestRequestShape(t *testing.T) {
	cfg := testConfig()
	cfg.SampleRatio = 1
	cfg.SpansPerRequest = 6
	plan := mustPlan(t, cfg)
	gen := NewGenerator(cfg, plan)
	s := gen.NewSender(0, 1)
	svc := plan.Services[0]
	deps := map[string]bool{}
	for _, d := range svc.Deps {
		deps[plan.Services[d].Name] = true
	}
	sawDep, sawDB := false, false
	for _, tr := range keptTraces(t, s, 50) {
		if len(tr.Spans) != cfg.SpansPerRequest {
			t.Fatalf("%d spans, want %d", len(tr.Spans), cfg.SpansPerRequest)
		}
		root := tr.Spans[0]
		if root.Kind != tracepb.Span_SPAN_KIND_SERVER || len(root.ParentSpanId) != 0 {
			t.Fatalf("root %v", root.Kind)
		}
		method, ok1 := attr(root, "http.request.method")
		route, ok2 := attr(root, "http.route")
		if !ok1 || !ok2 || root.Name != method+" "+route {
			t.Fatalf("root %q method %q route %q", root.Name, method, route)
		}
		servers := 0
		for _, sp := range tr.Spans[1:] {
			if sp.Kind == tracepb.Span_SPAN_KIND_SERVER {
				servers++
			}
			if string(sp.ParentSpanId) != string(root.SpanId) {
				t.Fatal("each child's parent is the root")
			}
			if sp.StartTimeUnixNano < root.StartTimeUnixNano || sp.EndTimeUnixNano > root.EndTimeUnixNano ||
				sp.EndTimeUnixNano < sp.StartTimeUnixNano {
				t.Fatal("a child inside its parent's time")
			}
			if sp.Kind != tracepb.Span_SPAN_KIND_CLIENT {
				t.Fatalf("child kind %v", sp.Kind)
			}
			if peer, ok := attr(sp, "peer.service"); ok {
				if !deps[peer] {
					t.Fatalf("peer.service %q isn't a dependency", peer)
				}
				if addr, _ := attr(sp, "server.address"); addr != peer {
					t.Fatalf("server.address %q", addr)
				}
				sawDep = true
			} else if db, ok := attr(sp, "db.system.name"); ok && db != "" {
				if old, _ := attr(sp, "db.system"); old != db {
					t.Fatalf("db.system %q beside db.system.name %q", old, db)
				}
				sawDB = true
			} else {
				t.Fatalf("a child names neither a dependency nor a database: %v", sp.Attributes)
			}
		}
		if servers != 0 {
			t.Fatal("one SERVER span per trace")
		}
	}
	if !sawDep || !sawDB {
		t.Fatalf("children to a dependency %v, to a database %v", sawDep, sawDB)
	}
	// A service with no dependency calls only its database
	last := NewGenerator(cfg, plan).NewSender(cfg.Services-1, 0)
	for _, tr := range keptTraces(t, last, 5) {
		for _, sp := range tr.Spans[1:] {
			if _, ok := attr(sp, "peer.service"); ok {
				t.Fatal("the last service calls no service")
			}
		}
	}
}

func failed(sp *tracepb.Span) bool {
	return sp.Status != nil && sp.Status.Code == tracepb.Status_STATUS_CODE_ERROR
}

// F5
func TestErrorsAndScenarios(t *testing.T) {
	cfg := testConfig()
	cfg.SampleRatio, cfg.ErrorRate = 1, 0.2
	plan := mustPlan(t, cfg)
	s := NewGenerator(cfg, plan).NewSender(1, 0)
	const n = 20_000
	fails, with500 := 0, 0
	for _, tr := range keptTraces(t, s, n) {
		if failed(tr.Spans[0]) {
			fails++
			if code, _ := intAttr(tr.Spans[0], "http.response.status_code"); code == 500 {
				with500++
			}
		}
		for _, sp := range tr.Spans[1:] {
			if failed(sp) {
				t.Fatal("children never carry the error")
			}
			if code, ok := intAttr(sp, "http.response.status_code"); ok && code >= 500 {
				t.Fatal("children never carry a 5xx")
			}
		}
	}
	share := float64(fails) / n
	if math.Abs(share-cfg.ErrorRate) > 0.01 {
		t.Fatalf("failed share %.4f, want %.2f", share, cfg.ErrorRate)
	}
	if half := float64(with500) / float64(fails); math.Abs(half-0.5) > 0.03 {
		t.Fatalf("share of failures with 500: %.3f, want 0.5", half)
	}

	// error-burst: the chosen services' rate is the factor, inside the window only
	burst := testConfig()
	burst.SampleRatio, burst.ErrorRate, burst.RPS, burst.Pods = 1, 0, 10, 1
	burst.Scenario, burst.ScenarioServices, burst.ScenarioFactor = "error-burst", 2, 1.0
	burst.ScenarioStart, burst.ScenarioSeconds = 10*time.Second, 10
	plan = mustPlan(t, burst)
	g := NewGenerator(burst, plan)
	winStart := burst.StartTime.Add(burst.ScenarioStart)
	winEnd := winStart.Add(time.Duration(burst.ScenarioSeconds) * time.Second)
	chosenSet := map[int]bool{}
	for _, c := range plan.Chosen(burst.ScenarioServices) {
		chosenSet[c] = true
	}
	if len(chosenSet) != burst.ScenarioServices {
		t.Fatalf("chosen %v", chosenSet)
	}
	for svc := 0; svc < burst.Services; svc++ {
		s := g.NewSender(svc, 0)
		inside, insideFailed, outsideFailed := 0, 0, 0
		for i := 0; i < 400; i++ { // 40 s at 10 requests/s
			tr := s.NextTrace()
			in := !tr.Start.Before(winStart) && tr.Start.Before(winEnd)
			if in {
				inside++
			}
			if failed(tr.Spans[0]) {
				if in {
					insideFailed++
				} else {
					outsideFailed++
				}
			}
		}
		if outsideFailed != 0 {
			t.Fatalf("svc %d: %d failed outside the window", svc, outsideFailed)
		}
		if chosen := chosenSet[svc]; chosen && insideFailed != inside || !chosen && insideFailed != 0 {
			t.Fatalf("svc %d (chosen %v): %d of %d failed inside the window", svc, chosen, insideFailed, inside)
		}
	}

	// slow-dependency: calls to the first chosen service take factor times as long, and so do their callers
	slow := testConfig()
	slow.SampleRatio, slow.ErrorRate, slow.Services, slow.Deps, slow.Pods = 1, 0, 2, 1, 1
	slow.Scenario, slow.ScenarioServices, slow.ScenarioFactor = "slow-dependency", 1, 10
	slow.ScenarioStart, slow.ScenarioSeconds = 0, 3600
	base := slow
	base.Scenario = "none"
	pSlow := mustPlan(t, slow)
	pBase := mustPlan(t, base)
	// The chosen services are those the most others call: here svc-0002, the only one svc-0001 can call.
	if c := pSlow.Chosen(1); len(c) != 1 || c[0] != 1 {
		t.Fatalf("chosen %v, want [1]", c)
	}
	a := NewGenerator(slow, pSlow).NewSender(0, 0).NextTrace()
	b := NewGenerator(base, pBase).NewSender(0, 0).NextTrace()
	var callA, callB *tracepb.Span
	for i, sp := range a.Spans {
		if p, _ := attr(sp, "peer.service"); p == pSlow.Services[1].Name {
			callA, callB = sp, b.Spans[i]
			break
		}
	}
	if callA == nil {
		t.Fatal("no call to the slow dependency")
	}
	dur := func(sp *tracepb.Span) float64 { return float64(sp.EndTimeUnixNano - sp.StartTimeUnixNano) }
	if r := dur(callA) / dur(callB); math.Abs(r-slow.ScenarioFactor) > 1e-6 {
		t.Fatalf("the call took %.3fx, want %vx", r, slow.ScenarioFactor)
	}
	if dur(a.Spans[0]) <= dur(b.Spans[0]) || dur(a.Spans[0]) < dur(callA) {
		t.Fatal("the caller's SERVER span holds the slow call")
	}
	own := NewGenerator(slow, pSlow).NewSender(1, 0).NextTrace()
	ownBase := NewGenerator(base, pBase).NewSender(1, 0).NextTrace()
	if dur(own.Spans[0]) != dur(ownBase.Spans[0]) {
		t.Fatal("the slow service's own SERVER spans are as before")
	}

	// new-operations: each chosen service gets one new operation name every minute of the window
	newOps := testConfig()
	newOps.SampleRatio, newOps.RPS, newOps.Pods = 1, 20, 1
	newOps.Scenario, newOps.ScenarioServices = "new-operations", 1
	newOps.ScenarioStart, newOps.ScenarioSeconds = time.Minute, 180
	plan = mustPlan(t, newOps)
	g = NewGenerator(newOps, plan)
	names := map[string]time.Time{}
	chosen := plan.Chosen(1)[0]
	s = g.NewSender(chosen, 0)
	for i := 0; i < 20*300; i++ { // 5 minutes
		tr := s.NextTrace()
		if _, ok := names[tr.Spans[0].Name]; !ok {
			names[tr.Spans[0].Name] = tr.Start
		}
	}
	fresh := 0
	for name, first := range names {
		if strings.Contains(name, "/api/r") {
			continue
		}
		fresh++
		if first.Before(newOps.StartTime.Add(newOps.ScenarioStart)) ||
			!first.Before(newOps.StartTime.Add(newOps.ScenarioStart+time.Duration(newOps.ScenarioSeconds)*time.Second)) {
			t.Fatalf("%s first seen at %v, outside the window", name, first)
		}
	}
	if fresh != newOps.ScenarioSeconds/60 {
		t.Fatalf("%d new operations, want one a minute: %d", fresh, newOps.ScenarioSeconds/60)
	}
	other := g.NewSender((chosen+1)%newOps.Services, 0)
	for i := 0; i < 20*300; i++ {
		if tr := other.NextTrace(); !strings.Contains(tr.Spans[0].Name, "/api/r") {
			t.Fatal("a service not chosen keeps its operations")
		}
	}
}
