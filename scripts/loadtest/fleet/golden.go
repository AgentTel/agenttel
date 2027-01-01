package fleet

import (
	"time"

	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
)

// GoldenConfig is the fixed fleet the golden batches come from: small, with head sampling at 0.25 (th "c"), failures,
// and calls to other services and to a database.
func GoldenConfig() Config {
	c := DefaultConfig()
	c.Services, c.OpsPerService, c.RPS, c.Pods, c.Deps = 3, 2, 60, 3, 2
	c.ErrorRate, c.SampleRatio, c.MaxBatch, c.Seed = 0.3, 0.25, 48, 7
	c.StartTime = time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)
	return c
}

// GoldenBatches are the first --max-batch spans of each of the golden fleet's first service's three senders, as one
// export request each: protobuf from the first pod, protobuf gzip from the second, JSON from the third, with no key.
// Each holds its own traces, as a fleet's exports do, so a store that keeps one row per span id takes all three.
// testdata/batch-* hold them; a backend test ingests them.
func GoldenBatches() (map[string]Batch, error) {
	cfg := GoldenConfig()
	plan, err := NewPlan(cfg)
	if err != nil {
		return nil, err
	}
	gen := NewGenerator(cfg, plan)
	out := map[string]Batch{}
	for name, enc := range map[string]struct {
		pod      int
		encoding string
		gz       bool
	}{
		"batch-protobuf.bin":      {0, "protobuf", false},
		"batch-protobuf-gzip.bin": {1, "protobuf", true},
		"batch-json.json":         {2, "json", false},
	} {
		s := gen.NewSender(0, enc.pod)
		var spans []*tracepb.Span
		for len(spans)+cfg.SpansPerRequest <= cfg.MaxBatch {
			if t := s.NextTrace(); t.Kept {
				spans = append(spans, t.Spans...)
			}
		}
		b, err := Encode(s.Request(spans), enc.encoding, enc.gz, "")
		if err != nil {
			return nil, err
		}
		out[name] = b
	}
	return out, nil
}
