package fleet

import (
	"context"
	"net/http"
	"testing"
	"time"
)

// scriptedTransport answers each request with the next result, on a fake clock, and keeps when each came.
type scriptedTransport struct {
	clock   *fakeClock
	answers []Result
	at      []time.Time
}

func (s *scriptedTransport) Send(_ context.Context, _ Batch) Result {
	s.at = append(s.at, s.clock.now)
	r := s.answers[0]
	if len(s.answers) > 1 {
		s.answers = s.answers[1:]
	}
	return r
}

func exportOnce(t *testing.T, maxRetries int, answers ...Result) (*scriptedTransport, ReportLine) {
	t.Helper()
	cfg := testConfig()
	cfg.MaxRetries = maxRetries
	s := NewGenerator(cfg, mustPlan(t, cfg)).NewSender(0, 0)
	var tr Trace
	for !tr.Kept {
		tr = s.NextTrace()
	}
	clock := &fakeClock{now: cfg.StartTime}
	transport := &scriptedTransport{clock: clock, answers: answers}
	stats := NewStats()
	if err := s.export(context.Background(), clock, transport, stats, tr.Spans); err != nil {
		t.Fatal(err)
	}
	return transport, stats.Totals()
}

// Retries as OTLP/HTTP says: only a retryable answer is retried, after Retry-After when a 429 or 503 gives one, else
// after an exponential backoff; none past --max-retries; with 0, a refusal is counted and the batch dropped.
func TestRetries(t *testing.T) {
	for _, code := range []int{0, 408, 429, 502, 503, 504} {
		if !retryable(code) {
			t.Errorf("%d is retryable", code)
		}
	}
	for _, code := range []int{200, 400, 401, 403, 404, 413, 500, 501} {
		if retryable(code) {
			t.Errorf("%d isn't retryable", code)
		}
	}

	tr, tot := exportOnce(t, 3,
		Result{Code: 503, RetryAfter: 7 * time.Second}, Result{Code: 429}, Result{Code: 502}, Result{Code: 200})
	if len(tr.at) != 4 {
		t.Fatalf("%d attempts, want 4", len(tr.at))
	}
	waits := []time.Duration{tr.at[1].Sub(tr.at[0]), tr.at[2].Sub(tr.at[1]), tr.at[3].Sub(tr.at[2])}
	// The backoff doubles with every attempt, one that waited for Retry-After included
	if waits[0] != 7*time.Second || waits[1] != 2*retryBase || waits[2] != 4*retryBase {
		t.Fatalf("waits %v: Retry-After, then the backoff, doubled at each attempt from %v", waits, retryBase)
	}
	if tot.Requests["503"] != 1 || tot.Requests["429"] != 1 || tot.Requests["502"] != 1 || tot.Requests["200"] != 1 ||
		tot.SentSpans == 0 {
		t.Fatalf("requests %v, sent %d", tot.Requests, tot.SentSpans)
	}

	// Retry-After on a 502 isn't OTLP's: the backoff stands
	tr, _ = exportOnce(t, 1, Result{Code: 502, RetryAfter: 9 * time.Second}, Result{Code: 200})
	if len(tr.at) != 2 || tr.at[1].Sub(tr.at[0]) != retryBase {
		t.Fatalf("a 502's Retry-After: %d attempts, %v apart", len(tr.at), tr.at)
	}

	// Not retryable: one attempt, counted, dropped
	tr, tot = exportOnce(t, 3, Result{Code: 400})
	if len(tr.at) != 1 || tot.Requests["400"] != 1 || tot.SentSpans != 0 {
		t.Fatalf("a 400: %d attempts, requests %v, sent %d", len(tr.at), tot.Requests, tot.SentSpans)
	}
	// No retries asked for: one attempt
	tr, tot = exportOnce(t, 0, Result{Code: 503, RetryAfter: time.Second})
	if len(tr.at) != 1 || tot.Requests["503"] != 1 || tot.SentSpans != 0 {
		t.Fatalf("--max-retries 0: %d attempts, requests %v", len(tr.at), tot.Requests)
	}
	// Never past --max-retries
	tr, _ = exportOnce(t, 2, Result{Code: 503})
	if len(tr.at) != 3 {
		t.Fatalf("%d attempts with --max-retries 2, want 3", len(tr.at))
	}
	// No answer at all is retried too, and counted as a transport error
	tr, tot = exportOnce(t, 1, Result{Code: 0}, Result{Code: 200})
	if len(tr.at) != 2 || tot.TransportErrors != 1 {
		t.Fatalf("no answer: %d attempts, transport errors %d", len(tr.at), tot.TransportErrors)
	}

	// Retry-After in seconds or as an HTTP date; anything else is none
	if retryAfter("7") != 7*time.Second || retryAfter(" 2 ") != 2*time.Second || retryAfter("") != 0 ||
		retryAfter("soon") != 0 || retryAfter("-3") != 0 {
		t.Fatal("Retry-After in seconds")
	}
	if d := retryAfter(time.Now().Add(30 * time.Second).UTC().Format(http.TimeFormat)); d < 25*time.Second || d > 30*time.Second {
		t.Fatalf("Retry-After as a date: %v", d)
	}
	if retryAfter(time.Now().Add(-time.Minute).UTC().Format(http.TimeFormat)) != 0 {
		t.Fatal("a date in the past is no wait")
	}
}
