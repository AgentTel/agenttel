package fleet

// What a figure is when it can't be a number.
const (
	NotExposed = "not exposed by this server"
	ResetNote  = "reset during the window"
	NoSamples  = "no samples in the window"
)

// Figure is one number of a summary, or the reason there is none. Note also qualifies a number ("≤ 30 s").
type Figure struct {
	Value float64 `json:"value"`
	Note  string  `json:"note,omitempty"`
	Has   bool    `json:"has_value"`
}

// Summary is what `fleet summarize` writes to summary.json.
type Summary struct {
	Runs []RunSummary `json:"runs"`
}

// RunSummary is one recorded step.
type RunSummary struct {
	Name           string   `json:"name"`
	GeneratorBound bool     `json:"generator_bound"`
	Notes          []string `json:"notes,omitempty"`
	WindowSeconds  float64  `json:"window_seconds"`

	TargetSpansPerSec      float64            `json:"target_spans_per_s"`
	AchievedSpansPerSec    float64            `json:"achieved_spans_per_s"`
	TargetRequestsPerSec   float64            `json:"target_requests_per_s"`
	AchievedRequestsPerSec float64            `json:"achieved_requests_per_s"`
	StatusShares           map[string]float64 `json:"status_shares"` // 2xx, 429, 503, other
	AckP50MS               Figure             `json:"ack_p50_ms"`
	AckP99MS               Figure             `json:"ack_p99_ms"`
	BehindLines            int                `json:"behind_lines"`
	ReportLines            int                `json:"report_lines"`

	// From /metrics deltas over the measured window.
	Figures map[string]Figure            `json:"figures"`
	Agents  map[string]map[string]Figure `json:"agents"`

	Containers map[string]ContainerFigures `json:"containers"`
	OOMKills   int                         `json:"oom_kills"`
	Restarts   int                         `json:"restarts"`
}

// ContainerFigures are one container's figures over the measured window.
type ContainerFigures struct {
	CPUMeanPct   float64 `json:"cpu_mean_pct"`
	CPUMaxPct    float64 `json:"cpu_max_pct"`
	AnonMaxBytes float64 `json:"anon_max_bytes"` // cgroup memory.stat anon; 0 when not read (the generator has no shell)
	MemMaxBytes  float64 `json:"docker_stats_mem_max_bytes"`
	OOMKilled    bool    `json:"oom_killed"`
	Restarts     int     `json:"restarts"` // RestartCount's rise over the run
}
