package fleet

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/hex"
	"io"
	"strings"
	"testing"
	"time"

	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/proto"
)

type fakeClock struct{ now time.Time }

func (c *fakeClock) Now() time.Time { return c.now }

func (c *fakeClock) SleepUntil(_ context.Context, t time.Time) error {
	if t.After(c.now) {
		c.now = t
	}
	return nil
}

type sent struct {
	at    time.Time
	spans []*tracepb.Span
}

// fakeTransport answers 200 after delay on the fake clock, and keeps what it got.
type fakeTransport struct {
	t     *testing.T
	clock *fakeClock
	delay time.Duration
	phase time.Duration // the sender's export phase
	got   []sent
}

func (f *fakeTransport) Send(_ context.Context, b Batch) Result {
	req, err := Decode(b)
	if err != nil {
		f.t.Fatalf("decode: %v", err)
	}
	var spans []*tracepb.Span
	for _, rs := range req.ResourceSpans {
		for _, ss := range rs.ScopeSpans {
			spans = append(spans, ss.Spans...)
		}
	}
	if len(spans) != b.Spans {
		f.t.Fatalf("batch says %d spans, holds %d", b.Spans, len(spans))
	}
	f.got = append(f.got, sent{at: f.clock.now, spans: spans})
	f.clock.now = f.clock.now.Add(f.delay)
	return Result{Code: 200, Latency: f.delay}
}

func runSenders(t *testing.T, cfg Config, delay time.Duration, d time.Duration) ([]*fakeTransport, *Stats) {
	t.Helper()
	plan := mustPlan(t, cfg)
	gen := NewGenerator(cfg, plan)
	if gen == nil {
		t.Fatal("no generator")
	}
	stats := NewStats()
	var out []*fakeTransport
	for svc := 0; svc < cfg.Services; svc++ {
		for pod := 0; pod < cfg.Pods; pod++ {
			clock := &fakeClock{now: cfg.StartTime}
			snd := gen.NewSender(svc, pod)
			tr := &fakeTransport{t: t, clock: clock, delay: delay, phase: snd.exportPhase}
			if err := snd.Run(context.Background(), clock, tr, stats, cfg.StartTime.Add(d)); err != nil {
				t.Fatal(err)
			}
			out = append(out, tr)
		}
	}
	return out, stats
}

// F6
func TestExportSchedule(t *testing.T) {
	cfg := testConfig()
	cfg.Services, cfg.Pods, cfg.RPS, cfg.SampleRatio, cfg.Encoding = 2, 2, 2, 1, "protobuf"
	cfg.ExportInterval = 5 * time.Second
	const d = 60 * time.Second

	// A low rate: one request per interval per sender, each on the sender's own phase of the interval, and the last
	// at the end, or once the traces still in flight then have ended
	end := cfg.StartTime.Add(d)
	onSchedule := func(s *fakeTransport, label string) {
		t.Helper()
		for i, b := range s.got {
			if i == len(s.got)-1 {
				if b.at.Before(end) || !b.at.Before(end.Add(time.Second)) {
					t.Fatalf("%s: the last batch at %v, want the end (%v) or within a second of it", label,
						b.at.Sub(cfg.StartTime), d)
				}
				continue
			}
			if want := cfg.StartTime.Add(s.phase + time.Duration(i+1)*cfg.ExportInterval); !b.at.Equal(want) {
				t.Fatalf("%s: batch %d at %v, want %v", label, i, b.at.Sub(cfg.StartTime), want.Sub(cfg.StartTime))
			}
		}
	}
	senders, stats := runSenders(t, cfg, 0, d)
	requests := 0
	phases := map[time.Duration]bool{}
	for _, s := range senders {
		onSchedule(s, "no delay")
		requests += len(s.got)
		if s.phase < 0 || s.phase >= cfg.ExportInterval {
			t.Fatalf("export phase %v outside the interval", s.phase)
		}
		phases[s.phase] = true
	}
	// Pods start at different times: their exports are spread over the interval, not sent all at once
	if len(phases) < len(senders) {
		t.Fatalf("%d export phases for %d senders", len(phases), len(senders))
	}
	if want := cfg.Services * cfg.Pods * int(d/cfg.ExportInterval); requests != want {
		t.Fatalf("%d requests over %v, want services x pods x D / interval = %d", requests, d, want)
	}
	tot := stats.Totals()
	if tot.Behind != 0 || tot.QueueDrops != 0 || tot.BuiltSpans != tot.SentSpans || tot.SentSpans == 0 {
		t.Fatalf("totals %+v", tot)
	}

	// An ack that takes a while doesn't stretch the interval: still one request per interval per sender, each
	// starting on its interval
	senders, _ = runSenders(t, cfg, 300*time.Millisecond, d)
	for _, s := range senders {
		if want := int(d / cfg.ExportInterval); len(s.got) != want {
			t.Fatalf("%d requests over %v with a 300 ms ack, want %d", len(s.got), d, want)
		}
		onSchedule(s, "a 300 ms ack")
	}

	// A high rate: batches split at --max-batch, never over it
	fast := cfg
	fast.Services, fast.Pods, fast.RPS, fast.MaxBatch = 1, 1, 200, 512
	senders, stats = runSenders(t, fast, 0, 20*time.Second)
	full := 0
	for _, b := range senders[0].got {
		if len(b.spans) > fast.MaxBatch {
			t.Fatalf("a batch of %d spans, over %d", len(b.spans), fast.MaxBatch)
		}
		if len(b.spans) == fast.MaxBatch {
			full++
		}
	}
	if full < len(senders[0].got)/2 {
		t.Fatalf("%d of %d batches full at 1200 spans/s", full, len(senders[0].got))
	}
	if tot := stats.Totals(); tot.BuiltSpans != tot.SentSpans {
		t.Fatalf("built %d, sent %d", tot.BuiltSpans, tot.SentSpans)
	}

	// A transport slower than the pace: behind, and no late span sent as if on time
	slow := cfg
	slow.Services, slow.Pods, slow.RPS = 1, 1, 50
	senders, stats = runSenders(t, slow, 2*slow.ExportInterval, 60*time.Second)
	tot = stats.Totals()
	if tot.Behind == 0 {
		t.Fatal("a sender that can't keep the pace says so")
	}
	var first uint64
	seen := map[uint64]bool{}
	step := uint64(time.Second / time.Duration(slow.RPS/float64(slow.Pods)))
	for _, b := range senders[0].got {
		for _, sp := range b.spans {
			if time.Unix(0, int64(sp.EndTimeUnixNano)).After(b.at) {
				t.Fatal("a span sent before it ended")
			}
			if len(sp.ParentSpanId) == 0 { // roots keep their own schedule, one request every 1/rate
				if first == 0 {
					first = sp.StartTimeUnixNano
				}
				// (a trace joins the queue when it ends, so roots needn't go in the order they started)
				off := int64(sp.StartTimeUnixNano) - int64(first)
				if off%int64(step) != 0 || seen[sp.StartTimeUnixNano] {
					t.Fatalf("a root at %+d ns, off its schedule of one every %d ns, or twice: restamped", off, step)
				}
				seen[sp.StartTimeUnixNano] = true
			}
		}
	}
	if len(seen) == 0 {
		t.Fatal("no root sent")
	}
	if tot.BuiltSpans != tot.SentSpans+tot.QueueDrops {
		t.Fatalf("built %d = sent %d + dropped %d", tot.BuiltSpans, tot.SentSpans, tot.QueueDrops)
	}
}

// F7
func TestEncodings(t *testing.T) {
	cfg := testConfig()
	cfg.SampleRatio, cfg.ErrorRate = 0.5, 0.2
	plan := mustPlan(t, cfg)
	s := NewGenerator(cfg, plan).NewSender(0, 0)
	var spans []*tracepb.Span
	for len(spans) < 60 {
		spans = append(spans, s.NextTrace().Spans...)
	}
	req := s.Request(spans)
	if req == nil || len(req.ResourceSpans) != 1 {
		t.Fatal("one resource per request")
	}
	const key = "k-test-not-a-key"
	var decoded []*tracepb.TracesData
	for _, c := range []struct {
		enc  string
		gz   bool
		ct   string
		body func([]byte) string
	}{
		{"protobuf", false, "application/x-protobuf", nil},
		{"protobuf", true, "application/x-protobuf", nil},
		{"json", false, "application/json", func(b []byte) string { return string(b) }},
		{"json", true, "application/json", func(b []byte) string {
			r, err := gzip.NewReader(bytes.NewReader(b))
			if err != nil {
				t.Fatal(err)
			}
			out, _ := io.ReadAll(r)
			return string(out)
		}},
	} {
		b, err := Encode(req, c.enc, c.gz, key)
		if err != nil {
			t.Fatal(err)
		}
		if b.Headers[KeyHeader] != key || b.Headers["Content-Type"] != c.ct {
			t.Fatalf("%s gzip=%v headers %v", c.enc, c.gz, b.Headers)
		}
		if (b.Headers["Content-Encoding"] == "gzip") != c.gz {
			t.Fatalf("Content-Encoding %q, gzip %v", b.Headers["Content-Encoding"], c.gz)
		}
		if b.Spans != len(spans) {
			t.Fatalf("%d spans, want %d", b.Spans, len(spans))
		}
		if c.body != nil {
			text := c.body(b.Body)
			id := hex.EncodeToString(spans[0].TraceId)
			for _, want := range []string{`"traceId":"` + id + `"`, `"kind":2`, `"startTimeUnixNano":"`, `"resourceSpans"`, `"scopeSpans"`, `"traceState":"ot=th:8"`} {
				if !strings.Contains(text, want) {
					t.Fatalf("OTLP JSON has %s: %.300s", want, text)
				}
			}
			if strings.Contains(text, "SPAN_KIND") || strings.Contains(text, "resource_spans") {
				t.Fatal("enums as integers, keys in lowerCamelCase")
			}
		}
		got, err := Decode(b)
		if err != nil {
			t.Fatal(err)
		}
		decoded = append(decoded, got)
	}
	for i, d := range decoded {
		if !proto.Equal(d, req) {
			t.Fatalf("encoding %d decodes to another request", i)
		}
	}
}
