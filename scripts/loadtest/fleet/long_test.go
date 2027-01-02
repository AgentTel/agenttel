package fleet

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"
)

// A minute of the default fleet, at full sampling so the target is exact, sent over HTTP to a stub that answers 200:
// what was sent is within 1 % of the target, and no sender ran behind or dropped spans. It takes a minute and most of
// two CPUs, so it runs only with FLEET_LONG=1.
func TestSendKeepsPace(t *testing.T) {
	if os.Getenv("FLEET_LONG") != "1" {
		t.Skip("FLEET_LONG=1 runs it")
	}
	stub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(http.StatusOK)
	}))
	defer stub.Close()

	cfg := DefaultConfig()
	cfg.SampleRatio = 1
	cfg.Endpoint = stub.URL + "/v1/traces"
	cfg.KeyFile = ""
	cfg.Duration = time.Minute
	var out bytes.Buffer
	if err := Send(context.Background(), cfg, &out); err != nil {
		t.Fatal(err)
	}

	var lines []ReportLine
	var totals Totals
	scan := bufio.NewScanner(&out)
	for scan.Scan() {
		if bytes.HasPrefix(scan.Bytes(), []byte(`{"totals"`)) {
			if err := json.Unmarshal(scan.Bytes(), &totals); err != nil {
				t.Fatal(err)
			}
			continue
		}
		var l ReportLine
		if err := json.Unmarshal(scan.Bytes(), &l); err != nil {
			t.Fatal(err)
		}
		lines = append(lines, l)
	}
	tot := totals.Totals
	want := float64(cfg.Services*cfg.SpansPerRequest) * cfg.RPS * cfg.Duration.Seconds()
	if tot.TargetSpans < 0.999*want || tot.TargetSpans > 1.001*want {
		t.Fatalf("target %v, want %v", tot.TargetSpans, want)
	}
	if ratio := float64(tot.SentSpans) / tot.TargetSpans; ratio < 0.99 || ratio > 1.01 {
		t.Fatalf("sent %d of a target %v (%.4f)", tot.SentSpans, tot.TargetSpans, ratio)
	}
	if tot.Behind != 0 || tot.QueueDrops != 0 || tot.TransportErrors != 0 || len(tot.Requests) != 1 {
		t.Fatalf("behind %d, queue drops %d, transport errors %d, requests %v",
			tot.Behind, tot.QueueDrops, tot.TransportErrors, tot.Requests)
	}
	// At this rate no batch fills before its interval: at least one export per sender per interval (a slow ack
	// mustn't stretch it), and at most two more each at the end (its last interval's and the final one)
	senders := int64(cfg.Services * cfg.Pods)
	if n, want := tot.Requests["200"], senders*int64(cfg.Duration/cfg.ExportInterval); n < want || n > want+2*senders {
		t.Fatalf("%d requests, want one per sender per interval (%d), and at most two more each", n, want)
	}
	if len(lines) < 6 {
		t.Fatalf("%d report lines in a minute at one per 10 s", len(lines))
	}
	t.Logf("target %.0f, sent %d, %d requests, ack p99 %.1f ms", tot.TargetSpans, tot.SentSpans, tot.Requests["200"],
		tot.AckP99MS)
}
