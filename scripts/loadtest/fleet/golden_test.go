package fleet

import (
	"bytes"
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

var update = flag.Bool("update", false, "rewrite the golden batches in testdata/")

// F11: the generator still makes exactly the three batches in testdata/. `go test ./fleet -run TestGolden -update`
// rewrites them.
func TestGolden(t *testing.T) {
	batches, err := GoldenBatches()
	if err != nil {
		t.Fatal(err)
	}
	if len(batches) != 3 {
		t.Fatalf("%d golden batches, want 3", len(batches))
	}
	for name, b := range batches {
		if !strings.HasPrefix(name, "batch-") || len(b.Body) == 0 || len(b.Body) >= 64<<10 {
			t.Fatalf("%s: %d bytes", name, len(b.Body))
		}
		path := filepath.Join("..", "testdata", name)
		if *update {
			if err := os.WriteFile(path, b.Body, 0o644); err != nil {
				t.Fatal(err)
			}
			continue
		}
		want, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(b.Body, want) {
			t.Fatalf("%s: the generator no longer makes this batch (rewrite with -update if that is meant)", name)
		}
	}
	// Each has kept spans with th, failed SERVER spans, and CLIENT and database children, and no span id is in two of
	// them (a store may keep one row per span id)
	seen := map[string]string{}
	for name, b := range batches {
		req, err := Decode(b)
		if err != nil {
			t.Fatal(err)
		}
		th, failedRoots, clients, dbs := 0, 0, 0, 0
		for _, rs := range req.ResourceSpans {
			for _, ss := range rs.ScopeSpans {
				for _, sp := range ss.Spans {
					id := string(sp.SpanId)
					if other, ok := seen[id]; ok {
						t.Fatalf("span id %x is in %s and %s", sp.SpanId, other, name)
					}
					seen[id] = name
					if strings.HasPrefix(sp.TraceState, "ot=th:") {
						th++
					}
					if len(sp.ParentSpanId) == 0 && failed(sp) {
						failedRoots++
					}
					if _, ok := attr(sp, "peer.service"); ok {
						clients++
					}
					_, current := attr(sp, "db.system.name")
					if _, older := attr(sp, "db.system"); current && older {
						dbs++
					}
				}
			}
		}
		if th == 0 || failedRoots == 0 || clients == 0 || dbs == 0 {
			t.Fatalf("%s: th %d, failed roots %d, calls %d, database calls %d", name, th, failedRoots, clients, dbs)
		}
	}
}
