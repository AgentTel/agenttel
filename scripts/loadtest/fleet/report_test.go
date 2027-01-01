package fleet

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"strings"
	"testing"
	"time"
)

// F8
func TestReport(t *testing.T) {
	s := NewStats()
	if s == nil {
		t.Fatal("no stats")
	}
	for i := 1; i <= 100; i++ {
		s.AddResult(Result{Code: 200, Latency: time.Duration(i) * time.Millisecond}, 10)
	}
	s.AddResult(Result{Code: 503, RetryAfter: time.Second, Latency: time.Millisecond}, 10)
	s.AddResult(Result{Code: 429, Latency: time.Millisecond}, 10)
	s.AddResult(Result{Err: errors.New("connection refused")}, 10)
	s.AddBuilt(1040)
	s.AddDrops(5)
	s.AddBehind()

	line := s.Line(time.Unix(1000, 0), 1234.5)
	if line.T != 1000 || line.TargetSpans != 1234.5 || line.BuiltSpans != 1040 {
		t.Fatalf("line %+v", line)
	}
	if line.SentSpans != 1000 {
		t.Fatalf("sent spans counts 2xx only: %d", line.SentSpans)
	}
	want := map[string]int64{"200": 100, "503": 1, "429": 1}
	if len(line.Requests) != len(want) {
		t.Fatalf("requests %v", line.Requests)
	}
	for k, v := range want {
		if line.Requests[k] != v {
			t.Fatalf("requests %v, want %v", line.Requests, want)
		}
	}
	if line.TransportErrors != 1 || line.QueueDrops != 5 || line.Behind != 1 {
		t.Fatalf("line %+v", line)
	}
	// Ack latency over answered requests (102 of them: 100 at 1..100 ms, two at 1 ms), nearest rank
	if line.AckP50MS != 49 || line.AckP95MS != 95 || line.AckP99MS != 99 {
		t.Fatalf("ack p50 %v p95 %v p99 %v", line.AckP50MS, line.AckP95MS, line.AckP99MS)
	}
	var hist int64
	for _, n := range line.AckHist {
		hist += n
	}
	if len(line.AckHist) != len(AckBucketsMS)+1 || hist != 102 {
		t.Fatalf("ack histogram %v", line.AckHist)
	}

	// The next line counts from here
	s.AddResult(Result{Code: 200, Latency: 3 * time.Millisecond}, 7)
	next := s.Line(time.Unix(1010, 0), 10)
	if next.SentSpans != 7 || next.Requests["200"] != 1 || next.TransportErrors != 0 || next.Behind != 0 {
		t.Fatalf("next line %+v", next)
	}

	// The totals add every line up
	tot := s.Totals()
	if tot.SentSpans != 1007 || tot.Requests["200"] != 101 || tot.TargetSpans != 1244.5 || tot.QueueDrops != 5 {
		t.Fatalf("totals %+v", tot)
	}

	// A line is one JSON object with the report's names
	var buf bytes.Buffer
	if err := json.NewEncoder(&buf).Encode(line); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{`"t":`, `"target_spans":`, `"built_spans":`, `"sent_spans":`, `"requests":`,
		`"transport_errors":`, `"ack_p50_ms":`, `"ack_p95_ms":`, `"ack_p99_ms":`, `"queue_drops":`, `"behind":`} {
		if !strings.Contains(buf.String(), key) {
			t.Fatalf("line lacks %s: %s", key, buf.String())
		}
	}
}

// The run's ack sample stays bounded however long the run, and its quantiles stay those of every answer.
func TestTotalsAckSampleIsBounded(t *testing.T) {
	s := NewStats()
	const n = 3 * maxTotalAcks
	for i := 0; i < n; i++ {
		ms := float64(i%1000) + 1 // 1..1000 ms, evenly
		s.AddResult(Result{Code: 200, Latency: time.Duration(ms * float64(time.Millisecond))}, 1)
		if i%50_000 == 0 {
			s.Line(time.Unix(int64(i), 0), 0)
		}
	}
	tot := s.Totals()
	if len(s.total.acks) != maxTotalAcks || s.total.acksSeen+int64(len(s.interval.acks)) != n {
		t.Fatalf("sample %d of %d seen", len(s.total.acks), s.total.acksSeen)
	}
	if tot.Requests["200"] != n || tot.SentSpans != n {
		t.Fatalf("totals %+v", tot.Requests)
	}
	if math.Abs(tot.AckP50MS-500) > 20 || math.Abs(tot.AckP99MS-990) > 10 {
		t.Fatalf("p50 %v p99 %v from the sample, want about 500 and 990", tot.AckP50MS, tot.AckP99MS)
	}
}
