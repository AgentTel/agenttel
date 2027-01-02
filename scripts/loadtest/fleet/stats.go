package fleet

import (
	"math"
	"math/rand/v2"
	"sort"
	"strconv"
	"sync"
	"time"
)

// counts are one report interval's, or the whole run's.
type counts struct {
	target          float64
	built, sent     int64
	requests        map[string]int64
	transportErrors int64
	acks            []float64 // ms, one per answered request; the run's: a uniform sample of at most maxTotalAcks
	acksSeen        int64     // the run's: answered requests the sample was drawn from
	hist            []int64
	drops, behind   int64
	t               float64
}

// maxTotalAcks bounds the run's ack sample, so a long run's memory stays flat; below it the totals' quantiles are exact.
const maxTotalAcks = 100_000

// keepAcks adds acks to the run's sample: every one while it has room, then each with an equal chance (reservoir
// sampling), so the sample stays uniform over the whole run.
func (c *counts) keepAcks(acks []float64, rng *rand.Rand) {
	for _, a := range acks {
		c.acksSeen++
		if len(c.acks) < maxTotalAcks {
			c.acks = append(c.acks, a)
		} else if j := rng.Int64N(c.acksSeen); j < maxTotalAcks {
			c.acks[j] = a
		}
	}
}

func newCounts() counts {
	return counts{requests: map[string]int64{}, hist: make([]int64, len(AckBucketsMS)+1)}
}

// Stats counts what the senders did; safe for every sender at once.
type Stats struct {
	mu       sync.Mutex
	interval counts
	total    counts
	rng      *rand.Rand // for the run's ack sample
}

// NewStats is an empty count.
func NewStats() *Stats {
	return &Stats{interval: newCounts(), total: newCounts(), rng: rand.New(rand.NewPCG(1, 2))}
}

// AddBuilt counts spans built (kept by head sampling).
func (s *Stats) AddBuilt(n int) {
	s.mu.Lock()
	s.interval.built += int64(n)
	s.mu.Unlock()
}

// AddResult counts one export request's answer; its spans count as sent only on a 2xx.
func (s *Stats) AddResult(r Result, spans int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if r.Err != nil || r.Code == 0 {
		s.interval.transportErrors++
		return
	}
	s.interval.requests[strconv.Itoa(r.Code)]++
	if r.Code >= 200 && r.Code < 300 {
		s.interval.sent += int64(spans)
	}
	ms := float64(r.Latency) / float64(time.Millisecond)
	s.interval.acks = append(s.interval.acks, ms)
	s.interval.hist[ackBucket(ms)]++
}

// AddDrops counts spans the full queue dropped.
func (s *Stats) AddDrops(n int) {
	s.mu.Lock()
	s.interval.drops += int64(n)
	s.mu.Unlock()
}

// AddBehind counts one sender step that started more than a step late.
func (s *Stats) AddBehind() {
	s.mu.Lock()
	s.interval.behind++
	s.mu.Unlock()
}

func ackBucket(ms float64) int {
	for i, le := range AckBucketsMS {
		if ms <= le {
			return i
		}
	}
	return len(AckBucketsMS)
}

// Line is the report line for the interval since the last one, which it adds to the totals.
func (s *Stats) Line(t time.Time, target float64) ReportLine {
	s.mu.Lock()
	defer s.mu.Unlock()
	c := s.interval
	c.target = target
	c.t = float64(t.UnixNano()) / 1e9
	s.interval = newCounts()
	tot := &s.total
	tot.target += c.target
	tot.built += c.built
	tot.sent += c.sent
	for k, v := range c.requests {
		tot.requests[k] += v
	}
	tot.transportErrors += c.transportErrors
	tot.keepAcks(c.acks, s.rng)
	for i, n := range c.hist {
		tot.hist[i] += n
	}
	tot.drops += c.drops
	tot.behind += c.behind
	tot.t = c.t
	return c.line()
}

// Totals is every line so far added up, and what no line has reported yet.
func (s *Stats) Totals() ReportLine {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.total.plus(s.interval, s.rng).line()
}

func (c counts) plus(o counts, rng *rand.Rand) counts {
	out := newCounts()
	out.target, out.t = c.target+o.target, c.t
	out.built, out.sent = c.built+o.built, c.sent+o.sent
	for _, m := range []map[string]int64{c.requests, o.requests} {
		for k, v := range m {
			out.requests[k] += v
		}
	}
	out.transportErrors = c.transportErrors + o.transportErrors
	out.acks, out.acksSeen = append(out.acks, c.acks...), c.acksSeen
	out.keepAcks(o.acks, rng)
	for i := range out.hist {
		out.hist[i] = c.hist[i] + o.hist[i]
	}
	out.drops, out.behind = c.drops+o.drops, c.behind+o.behind
	return out
}

func (c counts) line() ReportLine {
	requests := make(map[string]int64, len(c.requests))
	for k, v := range c.requests {
		requests[k] = v
	}
	acks := append([]float64(nil), c.acks...) // a copy: the run's sample keeps its order for the reservoir
	sort.Float64s(acks)
	return ReportLine{
		T: c.t, TargetSpans: c.target, BuiltSpans: c.built, SentSpans: c.sent, Requests: requests,
		TransportErrors: c.transportErrors,
		AckP50MS:        nearestRank(acks, 0.50), AckP95MS: nearestRank(acks, 0.95), AckP99MS: nearestRank(acks, 0.99),
		AckHist: append([]int64(nil), c.hist...), QueueDrops: c.drops, Behind: c.behind,
	}
}

// nearestRank is the q quantile of sorted values: the smallest value with at least q of them at or below it.
func nearestRank(sorted []float64, q float64) float64 {
	if len(sorted) == 0 {
		return 0
	}
	i := int(math.Ceil(q*float64(len(sorted)))) - 1
	return sorted[min(max(i, 0), len(sorted)-1)]
}
