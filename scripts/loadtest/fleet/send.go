package fleet

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

// exportTimeout is the SDK batch span processor's default exportTimeoutMillis.
const exportTimeout = 30 * time.Second

type wallClock struct{}

func (wallClock) Now() time.Time { return time.Now() }

func (wallClock) SleepUntil(ctx context.Context, t time.Time) error {
	d := time.Until(t)
	if d <= 0 {
		return ctx.Err()
	}
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}

type httpTransport struct {
	client *http.Client
	url    string
}

func (h httpTransport) Send(ctx context.Context, b Batch) Result {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, h.url, bytes.NewReader(b.Body))
	if err != nil {
		return Result{Err: err}
	}
	for k, v := range b.Headers {
		req.Header.Set(k, v)
	}
	started := time.Now()
	resp, err := h.client.Do(req)
	if err != nil {
		return Result{Err: err, Latency: time.Since(started)}
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	return Result{Code: resp.StatusCode, RetryAfter: retryAfter(resp.Header.Get("Retry-After")), Latency: time.Since(started)}
}

// retryAfter reads Retry-After: seconds, or an HTTP date.
func retryAfter(v string) time.Duration {
	if v == "" {
		return 0
	}
	if n, err := strconv.Atoi(strings.TrimSpace(v)); err == nil && n >= 0 {
		return time.Duration(n) * time.Second
	}
	if t, err := http.ParseTime(v); err == nil {
		return max(time.Until(t), 0)
	}
	return 0
}

// ReadKey reads the ingest key file, surrounding whitespace trimmed (the server writes it with a newline).
func ReadKey(path string) (string, error) {
	if path == "" {
		return "", nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return "", fmt.Errorf("--key-file: %w", err)
	}
	return strings.TrimSpace(string(raw)), nil
}

// Send runs `fleet send`: every (service, pod) sender on its own goroutine until --duration is up, and a report line
// every --report-every, then one with the totals and the flags.
func Send(ctx context.Context, cfg Config, out io.Writer) error {
	plan, err := NewPlan(cfg)
	if err != nil {
		return err
	}
	key, err := ReadKey(cfg.KeyFile)
	if err != nil {
		return err
	}
	if cfg.StartTime.IsZero() {
		cfg.StartTime = time.Now().Add(time.Second).Truncate(time.Second)
	}
	gen := NewGenerator(cfg, plan)
	gen.key = key
	end := cfg.StartTime.Add(cfg.Duration)
	senders := cfg.Services * cfg.Pods
	transport := httpTransport{url: cfg.Endpoint, client: &http.Client{
		Timeout: exportTimeout,
		Transport: &http.Transport{
			Proxy: nil, MaxIdleConns: senders, MaxIdleConnsPerHost: senders, IdleConnTimeout: 90 * time.Second,
			DisableCompression: true,
		},
	}}
	stats := NewStats()
	enc := json.NewEncoder(out)
	var outMu sync.Mutex
	write := func(v any) {
		outMu.Lock()
		defer outMu.Unlock()
		_ = enc.Encode(v)
	}

	rate := cfg.keptSpansPerSecond()
	last := cfg.StartTime
	targetUntil := func(t time.Time) float64 {
		if t.After(end) {
			t = end
		}
		from := last
		last = t
		if !t.After(from) {
			return 0
		}
		return rate * t.Sub(from).Seconds()
	}

	var wg sync.WaitGroup
	errs := make(chan error, senders)
	for svc := 0; svc < cfg.Services; svc++ {
		for pod := 0; pod < cfg.Pods; pod++ {
			s := gen.NewSender(svc, pod)
			wg.Add(1)
			go func() {
				defer wg.Done()
				if err := s.Run(ctx, wallClock{}, transport, stats, end); err != nil {
					errs <- err
				}
			}()
		}
	}
	done := make(chan struct{})
	go func() { wg.Wait(); close(done) }()
	_ = wallClock{}.SleepUntil(ctx, cfg.StartTime)
	ticker := time.NewTicker(cfg.ReportEvery)
	defer ticker.Stop()
loop:
	for {
		select {
		case <-done:
			break loop
		case now := <-ticker.C:
			write(stats.Line(now, targetUntil(now)))
		}
	}
	now := time.Now()
	write(stats.Line(now, targetUntil(now)))
	write(Totals{Totals: stats.Totals(), Flags: cfg.flagValues()})
	close(errs)
	return <-errs // the first sender's error, or nil
}
