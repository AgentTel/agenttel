package fleet

import (
	"context"
	"time"

	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
)

// maxQueueSize is the SDK batch span processor's default queue: past it, spans are dropped.
const maxQueueSize = 2048

// Backoff between retries when the server gives no Retry-After.
const (
	retryBase = time.Second
	retryMax  = 30 * time.Second
)

// step is how often a sender wakes: every export interval, or often enough to send a full batch as soon as it fills.
func (s *Sender) step() time.Duration {
	cfg := s.g.cfg
	step := cfg.ExportInterval
	perPod := cfg.RPS / float64(cfg.Pods) * float64(cfg.SpansPerRequest) * cfg.SampleRatio
	if perPod > 0 {
		fill := time.Duration(float64(cfg.MaxBatch) / perPod / 2 * float64(time.Second))
		step = min(step, fill)
	}
	return max(step, 10*time.Millisecond)
}

// Run sends this sender's requests from the generator's start until end, paced by clock, as an SDK's batch span
// processor does: a trace's spans join the queue when it ends; the queue goes every export interval, or at once when
// it holds a full batch. A step that starts more than a step late is counted as behind; its spans keep their own
// times (nothing is restamped), and spans past the queue's size are dropped and counted.
func (s *Sender) Run(ctx context.Context, clock Clock, tr Transport, stats *Stats, end time.Time) error {
	if s == nil {
		return errNoSender
	}
	cfg := s.g.cfg
	step := s.step()
	capacity := max(maxQueueSize, cfg.MaxBatch)
	var queue []*tracepb.Span
	var pending []Trace
	nextExport := s.g.start.Add(s.exportPhase + cfg.ExportInterval)
	sched := s.g.start.Add(s.exportPhase % step) // wakes on the pod's own export phase
	for {
		sched = sched.Add(step)
		if sched.After(end) {
			sched = end
		}
		if err := clock.SleepUntil(ctx, sched); err != nil {
			return nil // stopped
		}
		now := clock.Now()
		if now.Sub(sched) > step {
			stats.AddBehind()
			sched = now // pace from here: what was missed isn't made up by sending faster
		}
		final := !sched.Before(end)
		horizon := now
		if horizon.After(end) {
			horizon = end
		}
		for s.nextStart().Before(horizon) {
			if t := s.NextTrace(); t.Kept {
				pending = append(pending, t)
				stats.AddBuilt(len(t.Spans))
			}
		}
		// Ended traces join the queue. At the end, nothing more is built, and the traces in flight go once they end.
		if final && len(pending) > 0 {
			last := pending[0].End
			for _, t := range pending {
				if t.End.After(last) {
					last = t.End
				}
			}
			if err := clock.SleepUntil(ctx, last); err != nil {
				return nil
			}
			now = clock.Now()
		}
		kept := pending[:0]
		for _, t := range pending {
			if t.End.After(now) {
				kept = append(kept, t)
				continue
			}
			room := capacity - len(queue)
			if room < len(t.Spans) {
				stats.AddDrops(len(t.Spans) - max(room, 0))
				if room > 0 {
					queue = append(queue, t.Spans[:room]...)
				}
				continue
			}
			queue = append(queue, t.Spans...)
		}
		pending = kept
		for len(queue) >= cfg.MaxBatch {
			if err := s.export(ctx, clock, tr, stats, queue[:cfg.MaxBatch]); err != nil {
				return err
			}
			queue = queue[cfg.MaxBatch:]
		}
		if !now.Before(nextExport) || final {
			for len(queue) > 0 {
				n := min(len(queue), cfg.MaxBatch)
				if err := s.export(ctx, clock, tr, stats, queue[:n]); err != nil {
					return err
				}
				queue = queue[n:]
			}
			// On the schedule, as the SDK's timer: an ack that takes a while doesn't push the next export back
			for !nextExport.After(now) {
				nextExport = nextExport.Add(cfg.ExportInterval)
			}
		}
		if final {
			return nil
		}
	}
}

// retryable are OTLP's retryable codes; 0 is a request that got no answer.
func retryable(code int) bool {
	switch code {
	case 0, 408, 429, 502, 503, 504:
		return true
	}
	return false
}

func (s *Sender) export(ctx context.Context, clock Clock, tr Transport, stats *Stats, spans []*tracepb.Span) error {
	cfg := s.g.cfg
	batch, err := Encode(s.Request(spans), cfg.Encoding, cfg.Gzip, s.g.key)
	if err != nil {
		return err
	}
	backoff := retryBase
	for attempt := 0; ; attempt++ {
		res := tr.Send(ctx, batch)
		stats.AddResult(res, batch.Spans)
		if res.Err == nil && res.Code >= 200 && res.Code < 300 {
			return nil
		}
		if attempt >= cfg.MaxRetries || !retryable(res.Code) || ctx.Err() != nil {
			return nil // counted by its code; the batch is dropped
		}
		wait := backoff
		if res.RetryAfter > 0 && (res.Code == 429 || res.Code == 503) {
			wait = res.RetryAfter
		}
		backoff = min(backoff*2, retryMax)
		if err := clock.SleepUntil(ctx, clock.Now().Add(wait)); err != nil {
			return nil
		}
	}
}
