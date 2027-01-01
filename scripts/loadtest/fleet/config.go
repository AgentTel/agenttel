package fleet

import (
	"errors"
	"flag"
	"fmt"
	"math"
	"time"
)

// DefaultConfig is `fleet send` with no flags: a fleet of 100 services, as the README explains.
func DefaultConfig() Config {
	return Config{
		Services:         100,
		OpsPerService:    20,
		RPS:              30,
		SpansPerRequest:  6,
		Pods:             3,
		ExportInterval:   5 * time.Second,
		MaxBatch:         512,
		ErrorRate:        0.005,
		LatencyMS:        40,
		Deps:             2,
		SampleRatio:      0.1,
		Encoding:         "protobuf",
		Gzip:             true,
		Endpoint:         "http://ingest:4318/v1/traces",
		KeyFile:          "/data/quickstart-ingest-key",
		Duration:         15 * time.Minute,
		Seed:             1,
		MaxRetries:       0,
		ReportEvery:      10 * time.Second,
		Out:              "stdout",
		Scenario:         "none",
		ScenarioStart:    5 * time.Minute,
		ScenarioSeconds:  300,
		ScenarioServices: 1,
		ScenarioFactor:   0,
	}
}

type timeValue struct{ t *time.Time }

func (v timeValue) String() string {
	if v.t == nil || v.t.IsZero() {
		return "now"
	}
	return v.t.UTC().Format(time.RFC3339Nano)
}

func (v timeValue) Set(s string) error {
	if s == "now" || s == "" {
		*v.t = time.Time{}
		return nil
	}
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		return fmt.Errorf("--start-time: now or an RFC 3339 time: %w", err)
	}
	*v.t = t.UTC()
	return nil
}

// SendFlags registers every flag of `fleet send` on a new flag set, writing to cfg.
func SendFlags(cfg *Config) *flag.FlagSet {
	fs := flag.NewFlagSet("send", flag.ContinueOnError)
	fs.IntVar(&cfg.Services, "services", cfg.Services, "services in the fleet")
	fs.IntVar(&cfg.OpsPerService, "ops-per-service", cfg.OpsPerService, "operations per service (at most 1000, the server's cap)")
	fs.Float64Var(&cfg.RPS, "rps", cfg.RPS, "requests per second at each service")
	fs.IntVar(&cfg.SpansPerRequest, "spans-per-request", cfg.SpansPerRequest, "spans in each request's trace: one SERVER root and its CLIENT children")
	fs.IntVar(&cfg.Pods, "pods", cfg.Pods, "senders per service, each with its own batch queue")
	fs.DurationVar(&cfg.ExportInterval, "export-interval", cfg.ExportInterval, "how often each sender exports (the SDK's scheduledDelayMillis)")
	fs.IntVar(&cfg.MaxBatch, "max-batch", cfg.MaxBatch, "spans per export at most; a full batch goes at once (the SDK's maxExportBatchSize)")
	fs.Float64Var(&cfg.ErrorRate, "error-rate", cfg.ErrorRate, "share of SERVER spans that fail")
	fs.Float64Var(&cfg.LatencyMS, "latency-ms", cfg.LatencyMS, "median SERVER span duration in milliseconds")
	fs.IntVar(&cfg.Deps, "deps", cfg.Deps, "services each service calls")
	fs.Float64Var(&cfg.SampleRatio, "sample-ratio", cfg.SampleRatio, "head sampling probability; below 1 each kept span carries the th threshold")
	fs.StringVar(&cfg.Encoding, "encoding", cfg.Encoding, "protobuf or json")
	fs.BoolVar(&cfg.Gzip, "gzip", cfg.Gzip, "gzip each request body")
	fs.StringVar(&cfg.Endpoint, "endpoint", cfg.Endpoint, "the OTLP/HTTP traces URL")
	fs.StringVar(&cfg.KeyFile, "key-file", cfg.KeyFile, "file holding the ingest key (surrounding whitespace trimmed); empty: no key")
	fs.DurationVar(&cfg.Duration, "duration", cfg.Duration, "how long to send")
	fs.Int64Var(&cfg.Seed, "seed", cfg.Seed, "seed for the fleet, its ids, errors and latencies")
	fs.IntVar(&cfg.MaxRetries, "max-retries", cfg.MaxRetries, "retries of a refused export (OTLP's retryable codes); 0: count it and drop the batch")
	fs.DurationVar(&cfg.ReportEvery, "report-every", cfg.ReportEvery, "how often to write a report line")
	fs.StringVar(&cfg.Out, "out", cfg.Out, "where report lines go: stdout or a file")
	fs.StringVar(&cfg.Scenario, "scenario", cfg.Scenario, "none, error-burst, slow-dependency or new-operations")
	fs.DurationVar(&cfg.ScenarioStart, "scenario-start", cfg.ScenarioStart, "when the scenario starts, after the send starts")
	fs.IntVar(&cfg.ScenarioSeconds, "scenario-seconds", cfg.ScenarioSeconds, "how long the scenario lasts")
	fs.IntVar(&cfg.ScenarioServices, "scenario-services", cfg.ScenarioServices, "how many services the scenario chooses")
	fs.Float64Var(&cfg.ScenarioFactor, "scenario-factor", cfg.ScenarioFactor, "error-burst: the error rate (0: 0.5); slow-dependency: the duration multiplier (0: 10)")
	fs.Var(timeValue{&cfg.StartTime}, "start-time", "now, or a fixed RFC 3339 time (for the golden batches)")
	return fs
}

// Validate says what is wrong with a configuration, if anything.
func (c Config) Validate() error {
	var errs []error
	check := func(ok bool, format string, args ...any) {
		if !ok {
			errs = append(errs, fmt.Errorf(format, args...))
		}
	}
	check(c.Services >= 1, "--services must be at least 1")
	check(c.OpsPerService >= 1 && c.OpsPerService <= MaxOpsPerService,
		"--ops-per-service must be 1 to %d: past %d the server stores names as __other__", MaxOpsPerService, MaxOpsPerService)
	check(c.RPS > 0 && !math.IsInf(c.RPS, 0), "--rps must be above 0")
	check(c.SpansPerRequest >= 1, "--spans-per-request must be at least 1")
	check(c.Pods >= 1, "--pods must be at least 1")
	check(c.ExportInterval > 0, "--export-interval must be above 0")
	check(c.MaxBatch >= 1, "--max-batch must be at least 1")
	check(c.ErrorRate >= 0 && c.ErrorRate <= 1, "--error-rate must be 0 to 1")
	check(c.LatencyMS > 0, "--latency-ms must be above 0")
	check(c.Deps >= 0, "--deps must be 0 or more")
	check(c.SampleRatio >= math.Ldexp(1, -56) && c.SampleRatio <= 1, "--sample-ratio must be 2^-56 to 1")
	check(c.Encoding == "protobuf" || c.Encoding == "json", "--encoding must be protobuf or json")
	check(c.Duration > 0, "--duration must be above 0")
	check(c.MaxRetries >= 0, "--max-retries must be 0 or more")
	check(c.ReportEvery > 0, "--report-every must be above 0")
	switch c.Scenario {
	case "none", "error-burst", "slow-dependency", "new-operations":
	default:
		check(false, "--scenario must be none, error-burst, slow-dependency or new-operations")
	}
	check(c.ScenarioStart >= 0 && c.ScenarioSeconds >= 0, "--scenario-start and --scenario-seconds must be 0 or more")
	check(c.ScenarioServices >= 0 && c.ScenarioServices <= c.Services, "--scenario-services must be 0 to --services")
	check(c.ScenarioFactor >= 0, "--scenario-factor must be 0 or more")
	if c.Scenario == "error-burst" {
		check(c.ScenarioFactor <= 1, "--scenario-factor is an error rate for error-burst: 0 to 1")
	}
	return errors.Join(errs...)
}

// factor is the scenario's factor, or its default.
func (c Config) factor() float64 {
	if c.ScenarioFactor > 0 {
		return c.ScenarioFactor
	}
	if c.Scenario == "slow-dependency" {
		return 10
	}
	return 0.5
}

// flagValues are the flags as the report's last line gives them: never the key, only its file.
func (c Config) flagValues() map[string]any {
	start := "now"
	if !c.StartTime.IsZero() {
		start = c.StartTime.UTC().Format(time.RFC3339Nano)
	}
	return map[string]any{
		"services": c.Services, "ops_per_service": c.OpsPerService, "rps": c.RPS,
		"spans_per_request": c.SpansPerRequest, "pods": c.Pods, "export_interval": c.ExportInterval.String(),
		"max_batch": c.MaxBatch, "error_rate": c.ErrorRate, "latency_ms": c.LatencyMS, "deps": c.Deps,
		"sample_ratio": c.SampleRatio, "encoding": c.Encoding, "gzip": c.Gzip, "endpoint": c.Endpoint,
		"key_file": c.KeyFile, "duration": c.Duration.String(), "seed": c.Seed, "max_retries": c.MaxRetries,
		"report_every": c.ReportEvery.String(), "scenario": c.Scenario, "scenario_start": c.ScenarioStart.String(),
		"scenario_seconds": c.ScenarioSeconds, "scenario_services": c.ScenarioServices,
		"scenario_factor": c.ScenarioFactor, "start_time": start,
	}
}

// keptSpansPerSecond is the fleet's target: every service's requests, their spans, after head sampling.
func (c Config) keptSpansPerSecond() float64 {
	return float64(c.Services) * c.RPS * float64(c.SpansPerRequest) * c.SampleRatio
}
