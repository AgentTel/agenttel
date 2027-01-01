package fleet

import (
	"math"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func near(a, b float64) bool { return math.Abs(a-b) < 1e-9 }

func figure(t *testing.T, m map[string]Figure, key string) Figure {
	t.Helper()
	f, ok := m[key]
	if !ok {
		t.Fatalf("no figure %q in %v", key, m)
	}
	return f
}

// F9: the fixtures' known answers, worked by hand from testdata/summary/ (histogram_quantile's rules on the bucket
// deltas between the first scrape at or after the window's start and the last at or before its end).
func TestSummarize(t *testing.T) {
	dir := t.TempDir()
	if err := os.CopyFS(dir, os.DirFS("../testdata/summary")); err != nil {
		t.Fatal(err)
	}
	sum, err := Summarize(dir)
	if err != nil {
		t.Fatal(err)
	}
	if sum == nil || len(sum.Runs) != 2 {
		t.Fatalf("runs: %+v", sum)
	}
	runs := map[string]RunSummary{}
	for _, r := range sum.Runs {
		runs[r.Name] = r
	}
	r1, r2 := runs["run1"], runs["run2"]

	if r1.WindowSeconds != 600 {
		t.Fatalf("window %v", r1.WindowSeconds)
	}
	// Generator: 6 report lines in the window, one behind: over 5 %, so generator-bound
	if !r1.GeneratorBound || r1.BehindLines != 1 || r1.ReportLines != 6 {
		t.Fatalf("run1 bound %v behind %d of %d", r1.GeneratorBound, r1.BehindLines, r1.ReportLines)
	}
	// run2 kept its pace and built its target; the server refused 1 in 8 with 429: the server's doing, not the
	// generator's, so not generator-bound, and the refusals are in the shares
	if r2.GeneratorBound || !near(r2.StatusShares["429"], 0.125) || !near(r2.AchievedSpansPerSec, 9) {
		t.Fatalf("run2 bound %v, shares %v, achieved %v", r2.GeneratorBound, r2.StatusShares, r2.AchievedSpansPerSec)
	}
	if !near(r1.TargetSpansPerSec, 10) || !near(r1.AchievedSpansPerSec, 9.9) {
		t.Fatalf("spans/s target %v achieved %v", r1.TargetSpansPerSec, r1.AchievedSpansPerSec)
	}
	if !near(r1.TargetRequestsPerSec, 6) || !near(r1.AchievedRequestsPerSec, 0.15) {
		t.Fatalf("requests/s target %v achieved %v", r1.TargetRequestsPerSec, r1.AchievedRequestsPerSec)
	}
	if !near(r1.StatusShares["2xx"], 0.9375) || !near(r1.StatusShares["503"], 0.0625) ||
		r1.StatusShares["429"] != 0 || r1.StatusShares["other"] != 0 {
		t.Fatalf("shares %v", r1.StatusShares)
	}
	if !near(r1.AckP50MS.Value, 5) || !near(r1.AckP99MS.Value, 92) {
		t.Fatalf("ack p50 %v p99 %v", r1.AckP50MS, r1.AckP99MS)
	}

	// /metrics deltas: quantiles from bucket deltas, with linear interpolation inside a bucket. The last ingest
	// scrape in the window (700) missed and is empty, so the window's last is 690; the backend's scrapes have the
	// store family too, for metric points only, so the span writes are read from ingest's
	for key, want := range map[string]float64{
		"ingest_request_seconds_p50": 0.1,
		"ingest_request_seconds_p99": 0.475,
		"store_write_seconds_p99":    0.475,
		"shed_requests":              7,
		"spans_rejected":             0,
		"pass_aggregate_p95":         0.235,
		"pass_derive_p95":            0.235,
	} {
		if f := figure(t, r1.Figures, key); !f.Has || !near(f.Value, want) {
			t.Errorf("%s: %+v, want %v", key, f, want)
		}
	}
	// A counter lower at the last scrape than at the first: reset, never a delta
	if f := figure(t, r1.Figures, "spans_accepted"); f.Has || f.Note != ResetNote {
		t.Errorf("spans_accepted %+v, want %q", f, ResetNote)
	}
	slo := r1.Agents["slo-agent"]
	if f := figure(t, slo, "cycle_p50"); !near(f.Value, 0.3125) {
		t.Errorf("cycle p50 %+v", f)
	}
	if f := figure(t, slo, "cycle_p95"); !near(f.Value, 8.75) {
		t.Errorf("cycle p95 %+v", f)
	}
	if f := figure(t, slo, "cycle_max"); !near(f.Value, 10) || f.Note != "≤ 10 s" {
		t.Errorf("cycle max %+v: the highest bucket reached, said so", f)
	}
	if f := figure(t, slo, "outcome_ok"); !near(f.Value, 5) {
		t.Errorf("outcome ok %+v", f)
	}
	// This server has no phase, lag or over-interval families: not exposed, never 0
	for _, key := range []string{"phase_observe_p95", "phase_learn_p95", "lag_p95", "over_interval"} {
		if f := figure(t, slo, key); f.Has || f.Note != NotExposed {
			t.Errorf("%s %+v, want %q", key, f, NotExposed)
		}
	}
	// run2 scraped ingest only
	if f := figure(t, r2.Figures, "pass_aggregate_p95"); f.Has || f.Note != NotExposed {
		t.Errorf("run2 pass %+v", f)
	}

	// Containers: inside the window only; anon from memory.stat; restarts and OOM kills read
	be := r1.Containers["backend"]
	if !near(be.CPUMeanPct, 100) || !near(be.CPUMaxPct, 150) || be.AnonMaxBytes != 150e6 {
		t.Errorf("backend %+v", be)
	}
	if ing := r1.Containers["ingest"]; ing.Restarts != 1 || !ing.OOMKilled {
		t.Errorf("ingest %+v", ing)
	}
	if gen, ok := r1.Containers["loadgen"]; !ok || !near(gen.CPUMeanPct, 30) {
		t.Errorf("the generator's own CPU: %+v", gen)
	}
	if r1.OOMKills != 1 || r1.Restarts != 1 {
		t.Errorf("oom %d restarts %d", r1.OOMKills, r1.Restarts)
	}

	// Written out
	if err := WriteSummary(dir, sum); err != nil {
		t.Fatal(err)
	}
	md, err := os.ReadFile(filepath.Join(dir, "summary.md"))
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"generator-bound", NotExposed, ResetNote, "≤ 10 s"} {
		if !strings.Contains(string(md), want) {
			t.Errorf("summary.md lacks %q", want)
		}
	}
	if _, err := os.Stat(filepath.Join(dir, "summary.json")); err != nil {
		t.Fatal(err)
	}
}
