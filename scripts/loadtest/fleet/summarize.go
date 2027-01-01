package fleet

import (
	"bufio"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// What `run.sh` records in a step's folder (record.sh writes all but window.txt, fleet.jsonl and setup.json):
//
//	window.txt         project <name>, start <unix s>, end <unix s>: the measured window
//	scrapes/<t>-<target>.prom   agenttel_* lines of backend's and ingest's /metrics, every 10 s
//	stats.jsonl        {"t": <unix s>, "stats": <docker stats --format json>} per container and sample
//	anon.txt           <t> <container> <cgroup memory.stat anon bytes>
//	inspect.txt        <t> <container> <State.OOMKilled> <RestartCount>
//	oom-events.jsonl   docker events of type oom for the project
//	fleet.jsonl        the generator's report lines, then its totals and flags

var phases = []string{"observe", "reason", "decide", "act", "learn"}

// Families that come and go together: when one of a group is on a server, another of it missing only had no sample
// yet (a multiprocess /metrics leaves out a labeled family until it has one), so it reads as 0, not "not exposed".
var familyGroups = [][]string{
	{"agenttel_ingest_requests_total", "agenttel_ingest_request_seconds", "agenttel_ingest_spans_total",
		"agenttel_ingest_shed_total", "agenttel_telemetry_store_write_seconds"},
	{"agenttel_agent_cycles_total", "agenttel_agent_cycle_seconds"},
	{"agenttel_agent_phase_seconds", "agenttel_agent_cycle_lag_seconds", "agenttel_agent_cycles_over_interval_total"},
	{"agenttel_background_pass_seconds"},
}

type sample struct {
	name   string
	labels map[string]string
	value  float64
}

type scrape struct {
	t       float64
	samples []sample
	types   map[string]bool // families with a TYPE line
}

var sampleLine = regexp.MustCompile(`^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)`)
var labelPair = regexp.MustCompile(`([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"`)

func readScrape(path string, t float64) (scrape, error) {
	f, err := os.Open(path)
	if err != nil {
		return scrape{}, err
	}
	defer f.Close()
	sc := scrape{t: t, types: map[string]bool{}}
	in := bufio.NewScanner(f)
	in.Buffer(make([]byte, 1<<20), 1<<24)
	for in.Scan() {
		line := strings.TrimSpace(in.Text())
		if strings.HasPrefix(line, "# TYPE ") {
			if fields := strings.Fields(line); len(fields) >= 3 {
				sc.types[fields[2]] = true
			}
			continue
		}
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		m := sampleLine.FindStringSubmatch(line)
		if m == nil {
			continue
		}
		v, err := strconv.ParseFloat(m[3], 64)
		if err != nil {
			continue
		}
		labels := map[string]string{}
		for _, p := range labelPair.FindAllStringSubmatch(m[2], -1) {
			labels[p[1]] = p[2]
		}
		sc.samples = append(sc.samples, sample{name: m[1], labels: labels, value: v})
	}
	return sc, in.Err()
}

// has says whether a scrape has a family: a TYPE line or any of its samples.
func (s scrape) has(family string) bool {
	if s.types[family] || s.types[strings.TrimSuffix(family, "_total")] {
		return true
	}
	for _, x := range s.samples {
		if x.name == family || strings.HasPrefix(x.name, family+"_") {
			return true
		}
	}
	return false
}

func matches(labels, want map[string]string) bool {
	for k, v := range want {
		if labels[k] != v {
			return false
		}
	}
	return true
}

// sum adds up a series' samples that carry the wanted labels.
func (s scrape) sum(name string, want map[string]string) float64 {
	total := 0.0
	for _, x := range s.samples {
		if x.name == name && matches(x.labels, want) {
			total += x.value
		}
	}
	return total
}

// buckets are a histogram's cumulative counts by upper bound, over the samples with the wanted labels.
func (s scrape) buckets(family string, want map[string]string) map[float64]float64 {
	out := map[float64]float64{}
	for _, x := range s.samples {
		if x.name != family+"_bucket" || !matches(x.labels, want) {
			continue
		}
		le, err := strconv.ParseFloat(x.labels["le"], 64)
		if err != nil {
			continue
		}
		out[le] += x.value
	}
	return out
}

// window is a step's measured window and its scrapes, first and last inside it, per target.
type window struct {
	project     string
	start, end  float64
	first, last map[string]scrape
	all         []scrape
}

func (w window) exposed(family string) bool {
	for _, group := range familyGroups {
		in := false
		for _, f := range group {
			in = in || f == family
		}
		if !in {
			continue
		}
		for _, sc := range w.all {
			for _, f := range group {
				if sc.has(f) {
					return true
				}
			}
		}
		return false
	}
	for _, sc := range w.all {
		if sc.has(family) {
			return true
		}
	}
	return false
}

// hasSeries says whether the scrape has a sample of the family with the wanted labels.
func (s scrape) hasSeries(family string, want map[string]string) bool {
	for _, x := range s.samples {
		if (x.name == family || strings.HasPrefix(x.name, family+"_")) && matches(x.labels, want) {
			return true
		}
	}
	return false
}

// pair is the first and last scrape in the window of the target that has the series (the family with the wanted
// labels: the backend and ingest can both expose a family, each with its own series), else of the target that has
// the family.
func (w window) pair(family string, want map[string]string) (scrape, scrape, bool) {
	for _, target := range []string{"backend", "ingest"} {
		f, okF := w.first[target]
		l, okL := w.last[target]
		if okF && okL && (f.hasSeries(family, want) || l.hasSeries(family, want)) {
			return f, l, true
		}
	}
	for _, target := range []string{"backend", "ingest"} {
		f, okF := w.first[target]
		l, okL := w.last[target]
		if okF && okL && (f.has(family) || l.has(family)) {
			return f, l, true
		}
	}
	for _, target := range []string{"ingest", "backend"} {
		f, okF := w.first[target]
		l, okL := w.last[target]
		if okF && okL {
			return f, l, true
		}
	}
	return scrape{}, scrape{}, false
}

// counterDelta is a counter's rise over the window.
func (w window) counterDelta(family string, want map[string]string) Figure {
	if !w.exposed(family) {
		return Figure{Note: NotExposed}
	}
	first, last, ok := w.pair(family, want)
	if !ok {
		return Figure{Note: NoSamples}
	}
	d := last.sum(family, want) - first.sum(family, want)
	if d < 0 {
		return Figure{Note: ResetNote}
	}
	return Figure{Value: d, Has: true}
}

// histDelta is a histogram's bucket counts over the window, upper bounds ascending; note says why there are none.
func (w window) histDelta(family string, want map[string]string) (les, counts []float64, note string) {
	if !w.exposed(family) {
		return nil, nil, NotExposed
	}
	first, last, ok := w.pair(family, want)
	if !ok {
		return nil, nil, NoSamples
	}
	a, b := first.buckets(family, want), last.buckets(family, want)
	for le := range b {
		les = append(les, le)
	}
	for le := range a {
		if _, ok := b[le]; !ok {
			les = append(les, le)
		}
	}
	sort.Float64s(les)
	for _, le := range les {
		d := b[le] - a[le]
		if d < 0 {
			return nil, nil, ResetNote
		}
		counts = append(counts, d)
	}
	if len(counts) == 0 || counts[len(counts)-1] == 0 {
		return nil, nil, NoSamples
	}
	return les, counts, ""
}

// histogramQuantile is Prometheus's histogram_quantile over cumulative bucket counts: linear interpolation inside
// the bucket, the lowest bucket starting at 0, and the highest finite bound for a quantile in the +Inf bucket.
func histogramQuantile(q float64, les, cum []float64) float64 {
	total := cum[len(cum)-1]
	rank := q * total
	i := sort.Search(len(cum), func(i int) bool { return cum[i] >= rank })
	if i >= len(les) {
		i = len(les) - 1
	}
	if math.IsInf(les[i], 1) {
		if i == 0 {
			return math.NaN()
		}
		return les[i-1]
	}
	lower, below := 0.0, 0.0
	if i > 0 {
		lower, below = les[i-1], cum[i-1]
	}
	if cum[i] == below {
		return les[i]
	}
	return lower + (les[i]-lower)*(rank-below)/(cum[i]-below)
}

func (w window) quantile(family string, want map[string]string, q float64) Figure {
	les, cum, note := w.histDelta(family, want)
	if note != "" {
		return Figure{Note: note}
	}
	return Figure{Value: histogramQuantile(q, les, cum), Has: true}
}

// maxBucket is the upper bound of the highest bucket any observation reached, said as such.
func (w window) maxBucket(family string, want map[string]string) Figure {
	les, cum, note := w.histDelta(family, want)
	if note != "" {
		return Figure{Note: note}
	}
	top := 0
	for i := range cum {
		prev := 0.0
		if i > 0 {
			prev = cum[i-1]
		}
		if cum[i] > prev {
			top = i
		}
	}
	if math.IsInf(les[top], 1) {
		v := les[max(top-1, 0)]
		return Figure{Value: v, Has: true, Note: "> " + seconds(v)}
	}
	return Figure{Value: les[top], Has: true, Note: "≤ " + seconds(les[top])}
}

func seconds(v float64) string { return strconv.FormatFloat(v, 'g', -1, 64) + " s" }

// agents are the agent label values the scrapes carry.
func (w window) agents() []string {
	seen := map[string]bool{}
	for _, sc := range w.all {
		for _, x := range sc.samples {
			if a := x.labels["agent"]; a != "" && strings.HasPrefix(x.name, "agenttel_agent_") {
				seen[a] = true
			}
		}
	}
	var out []string
	for a := range seen {
		out = append(out, a)
	}
	sort.Strings(out)
	return out
}

func readWindow(dir string) (window, error) {
	w := window{first: map[string]scrape{}, last: map[string]scrape{}}
	raw, err := os.ReadFile(filepath.Join(dir, "window.txt"))
	if err != nil {
		return w, err
	}
	var haveStart, haveEnd bool
	for _, line := range strings.Split(string(raw), "\n") {
		f := strings.Fields(line)
		if len(f) != 2 {
			continue
		}
		switch f[0] {
		case "project":
			w.project = f[1]
		case "start":
			w.start, err = strconv.ParseFloat(f[1], 64)
			haveStart = err == nil
		case "end":
			w.end, err = strconv.ParseFloat(f[1], 64)
			haveEnd = err == nil
		}
	}
	if !haveStart || !haveEnd || w.end <= w.start {
		return w, fmt.Errorf("%s: window.txt needs a start and a later end", dir)
	}
	files, _ := filepath.Glob(filepath.Join(dir, "scrapes", "*.prom"))
	for _, path := range files {
		base := strings.TrimSuffix(filepath.Base(path), ".prom")
		ts, target, ok := strings.Cut(base, "-")
		if !ok {
			continue
		}
		t, err := strconv.ParseFloat(ts, 64)
		if err != nil {
			continue
		}
		sc, err := readScrape(path, t)
		if err != nil {
			return w, err
		}
		if len(sc.samples) == 0 { // a scrape that missed: no figure is read from it
			continue
		}
		w.all = append(w.all, sc)
		if t < w.start || t > w.end {
			continue
		}
		if f, ok := w.first[target]; !ok || t < f.t {
			w.first[target] = sc
		}
		if l, ok := w.last[target]; !ok || t > l.t {
			w.last[target] = sc
		}
	}
	return w, nil
}

// shortName is a compose container's service: "<project>-ingest-1" → ingest, "<project>-loadgen-run-ab12" → loadgen.
func shortName(project, name string) string {
	s := strings.TrimPrefix(name, project+"-")
	if i := strings.Index(s, "-run-"); i > 0 {
		return s[:i]
	}
	if i := strings.LastIndex(s, "-"); i > 0 {
		if _, err := strconv.Atoi(s[i+1:]); err == nil {
			return s[:i]
		}
	}
	return s
}

var sizeUnits = map[string]float64{
	"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40,
}

func parseSize(s string) float64 {
	s = strings.TrimSpace(s)
	i := strings.IndexFunc(s, func(r rune) bool { return (r < '0' || r > '9') && r != '.' })
	if i <= 0 {
		return 0
	}
	v, err := strconv.ParseFloat(s[:i], 64)
	if err != nil {
		return 0
	}
	return v * sizeUnits[strings.TrimSpace(s[i:])]
}

func readLines(path string) []string {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var out []string
	for _, l := range strings.Split(string(raw), "\n") {
		if strings.TrimSpace(l) != "" {
			out = append(out, l)
		}
	}
	return out
}

func containers(dir string, w window) (map[string]ContainerFigures, int, int) {
	out := map[string]ContainerFigures{}
	cpuSum, cpuN := map[string]float64{}, map[string]int{}
	for _, line := range readLines(filepath.Join(dir, "stats.jsonl")) {
		var rec struct {
			T     float64 `json:"t"`
			Stats struct {
				Name, CPUPerc, MemUsage string
			} `json:"stats"`
		}
		if json.Unmarshal([]byte(line), &rec) != nil || rec.T < w.start || rec.T > w.end {
			continue
		}
		name := shortName(w.project, rec.Stats.Name)
		c := out[name]
		cpu, _ := strconv.ParseFloat(strings.TrimSuffix(rec.Stats.CPUPerc, "%"), 64)
		cpuSum[name] += cpu
		cpuN[name]++
		c.CPUMaxPct = math.Max(c.CPUMaxPct, cpu)
		used, _, _ := strings.Cut(rec.Stats.MemUsage, "/")
		c.MemMaxBytes = math.Max(c.MemMaxBytes, parseSize(used))
		out[name] = c
	}
	for name, n := range cpuN {
		c := out[name]
		c.CPUMeanPct = cpuSum[name] / float64(n)
		out[name] = c
	}
	for _, line := range readLines(filepath.Join(dir, "anon.txt")) {
		f := strings.Fields(line)
		if len(f) != 3 {
			continue
		}
		t, _ := strconv.ParseFloat(f[0], 64)
		v, _ := strconv.ParseFloat(f[2], 64)
		if t < w.start || t > w.end {
			continue
		}
		name := shortName(w.project, f[1])
		c := out[name]
		c.AnonMaxBytes = math.Max(c.AnonMaxBytes, v)
		out[name] = c
	}
	// Restarts and OOM kills over the whole recording: a kill just before the window still marks the step.
	lo, hi := map[string]int{}, map[string]int{}
	for _, line := range readLines(filepath.Join(dir, "inspect.txt")) {
		f := strings.Fields(line)
		if len(f) != 4 {
			continue
		}
		name := shortName(w.project, f[1])
		n, _ := strconv.Atoi(f[3])
		if _, ok := lo[name]; !ok || n < lo[name] {
			lo[name] = n
		}
		hi[name] = max(hi[name], n)
		c := out[name]
		c.OOMKilled = c.OOMKilled || f[2] == "true"
		out[name] = c
	}
	restarts := 0
	for name := range hi {
		c := out[name]
		c.Restarts = hi[name] - lo[name]
		restarts += c.Restarts
		out[name] = c
	}
	events := readLines(filepath.Join(dir, "oom-events.jsonl"))
	for _, line := range events {
		var ev struct {
			Actor struct {
				Attributes map[string]string
			}
		}
		if json.Unmarshal([]byte(line), &ev) == nil {
			if name := ev.Actor.Attributes["name"]; name != "" {
				short := shortName(w.project, name)
				c := out[short]
				c.OOMKilled = true
				out[short] = c
			}
		}
	}
	killed := 0
	for _, c := range out {
		if c.OOMKilled {
			killed++
		}
	}
	return out, max(len(events), killed), restarts
}

func summarizeRun(dir string) (RunSummary, error) {
	w, err := readWindow(dir)
	if err != nil {
		return RunSummary{}, err
	}
	r := RunSummary{Name: filepath.Base(dir), WindowSeconds: w.end - w.start, StatusShares: map[string]float64{},
		Figures: map[string]Figure{}, Agents: map[string]map[string]Figure{}}

	// The generator's report lines inside the window
	var target, built, sent float64
	reqs := map[string]float64{}
	hist := make([]float64, len(AckBucketsMS)+1)
	var flags map[string]any
	for _, line := range readLines(filepath.Join(dir, "fleet.jsonl")) {
		var probe map[string]json.RawMessage
		if json.Unmarshal([]byte(line), &probe) != nil {
			continue
		}
		if raw, ok := probe["flags"]; ok {
			_ = json.Unmarshal(raw, &flags)
			continue
		}
		var l ReportLine
		if json.Unmarshal([]byte(line), &l) != nil || l.T <= w.start || l.T > w.end {
			continue
		}
		r.ReportLines++
		if l.Behind > 0 {
			r.BehindLines++
		}
		target += l.TargetSpans
		built += float64(l.BuiltSpans)
		sent += float64(l.SentSpans)
		for k, v := range l.Requests {
			reqs[k] += float64(v)
		}
		for i, n := range l.AckHist {
			if i < len(hist) {
				hist[i] += float64(n)
			}
		}
	}
	r.TargetSpansPerSec = target / r.WindowSeconds
	r.AchievedSpansPerSec = sent / r.WindowSeconds
	var all, ok2xx float64
	for k, v := range reqs {
		all += v
		code, _ := strconv.Atoi(k)
		switch {
		case code >= 200 && code < 300:
			ok2xx += v
			r.StatusShares["2xx"] += v
		case k == "429" || k == "503":
			r.StatusShares[k] += v
		default:
			r.StatusShares["other"] += v
		}
	}
	for _, k := range []string{"2xx", "429", "503", "other"} {
		if all > 0 {
			r.StatusShares[k] /= all
		} else {
			r.StatusShares[k] = 0
		}
	}
	r.AchievedRequestsPerSec = ok2xx / r.WindowSeconds
	if flags != nil {
		num := func(k string) float64 { v, _ := flags[k].(float64); return v }
		interval, _ := time.ParseDuration(fmt.Sprint(flags["export_interval"]))
		if pods := num("pods"); interval > 0 && pods > 0 && num("max_batch") > 0 {
			perPod := num("rps") / pods * num("spans_per_request") * num("sample_ratio")
			r.TargetRequestsPerSec = num("services") * pods * math.Max(1/interval.Seconds(), perPod/num("max_batch"))
		}
	}
	cum := make([]float64, len(hist))
	running := 0.0
	for i, n := range hist {
		running += n
		cum[i] = running
	}
	if running > 0 {
		les := append(append([]float64(nil), AckBucketsMS...), math.Inf(1))
		r.AckP50MS = Figure{Value: histogramQuantile(0.5, les, cum), Has: true}
		r.AckP99MS = Figure{Value: histogramQuantile(0.99, les, cum), Has: true}
	} else {
		r.AckP50MS, r.AckP99MS = Figure{Note: NoSamples}, Figure{Note: NoSamples}
	}
	behindShare := 0.0
	if r.ReportLines > 0 {
		behindShare = float64(r.BehindLines) / float64(r.ReportLines)
	}
	// What the generator built, not what the server took: refusals are the server's, in the status shares
	if behindShare > 0.05 || target > 0 && built < 0.95*target || r.ReportLines == 0 {
		r.GeneratorBound = true
	}

	// /metrics deltas
	traces := map[string]string{"route": "/v1/traces"}
	r.Figures["ingest_request_seconds_p50"] = w.quantile("agenttel_ingest_request_seconds", traces, 0.5)
	r.Figures["ingest_request_seconds_p99"] = w.quantile("agenttel_ingest_request_seconds", traces, 0.99)
	spans := map[string]string{"signal": "spans"}
	r.Figures["store_write_seconds_p99"] = w.quantile("agenttel_telemetry_store_write_seconds", spans, 0.99)
	for _, o := range []string{"accepted", "rejected", "truncated", "renamed"} {
		r.Figures["spans_"+o] = w.counterDelta("agenttel_ingest_spans_total", map[string]string{"outcome": o})
	}
	r.Figures["shed_requests"] = w.counterDelta("agenttel_ingest_shed_total", nil)
	for _, code := range []string{"200", "429", "503"} {
		r.Figures["ingest_requests_"+code] = w.counterDelta("agenttel_ingest_requests_total",
			map[string]string{"route": "/v1/traces", "code": code})
	}
	for _, pass := range []string{"aggregate", "derive"} {
		r.Figures["pass_"+pass+"_p95"] = w.quantile("agenttel_background_pass_seconds", map[string]string{"name": pass}, 0.95)
	}
	agents := w.agents()
	for _, a := range agents {
		one := map[string]string{"agent": a}
		f := map[string]Figure{
			"cycle_p50":     w.quantile("agenttel_agent_cycle_seconds", one, 0.5),
			"cycle_p95":     w.quantile("agenttel_agent_cycle_seconds", one, 0.95),
			"cycle_max":     w.maxBucket("agenttel_agent_cycle_seconds", one),
			"lag_p95":       w.quantile("agenttel_agent_cycle_lag_seconds", one, 0.95),
			"over_interval": w.counterDelta("agenttel_agent_cycles_over_interval_total", one),
		}
		for _, p := range phases {
			f["phase_"+p+"_p95"] = w.quantile("agenttel_agent_phase_seconds", map[string]string{"agent": a, "phase": p}, 0.95)
		}
		for _, o := range []string{"ok", "llm_fallback", "budget_exhausted", "refused", "error"} {
			f["outcome_"+o] = w.counterDelta("agenttel_agent_cycles_total", map[string]string{"agent": a, "outcome": o})
		}
		r.Agents[a] = f
	}
	r.Containers, r.OOMKills, r.Restarts = containers(dir, w)
	return r, nil
}

// Summarize reads one recorded step (a folder with window.txt), or every step in a folder's subfolders.
func Summarize(dir string) (*Summary, error) {
	if _, err := os.Stat(filepath.Join(dir, "window.txt")); err == nil {
		r, err := summarizeRun(dir)
		if err != nil {
			return nil, err
		}
		return &Summary{Runs: []RunSummary{r}}, nil
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, err
	}
	s := &Summary{}
	for _, e := range entries {
		sub := filepath.Join(dir, e.Name())
		if _, err := os.Stat(filepath.Join(sub, "window.txt")); !e.IsDir() || err != nil {
			continue
		}
		r, err := summarizeRun(sub)
		if err != nil {
			return nil, err
		}
		s.Runs = append(s.Runs, r)
	}
	if len(s.Runs) == 0 {
		return nil, fmt.Errorf("%s: no window.txt in it or its folders", dir)
	}
	return s, nil
}

func (f Figure) text(unit string) string {
	switch {
	case !f.Has:
		return f.Note
	case f.Note != "":
		return f.Note
	default:
		return strconv.FormatFloat(f.Value, 'g', 4, 64) + unit
	}
}

// WriteSummary writes summary.json and summary.md into dir.
func WriteSummary(dir string, s *Summary) error {
	if s == nil {
		return fmt.Errorf("no summary")
	}
	js, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(dir, "summary.json"), append(js, '\n'), 0o644); err != nil {
		return err
	}
	var b strings.Builder
	for _, r := range s.Runs {
		fmt.Fprintf(&b, "## %s\n\n", r.Name)
		if r.GeneratorBound {
			fmt.Fprintf(&b, "**generator-bound**: behind in %d of %d report lines, or under 95 %% of its target: "+
				"these figures say what the generator could send, not what the server can take.\n\n",
				r.BehindLines, r.ReportLines)
		}
		fmt.Fprintf(&b, "Measured window: %.0f s.\n\n| Figure | Value |\n|---|---|\n", r.WindowSeconds)
		row := func(k, v string) { fmt.Fprintf(&b, "| %s | %s |\n", k, v) }
		row("spans/s, target / achieved", fmt.Sprintf("%.1f / %.1f", r.TargetSpansPerSec, r.AchievedSpansPerSec))
		row("export requests/s, target / achieved (2xx)", fmt.Sprintf("%.2f / %.2f", r.TargetRequestsPerSec, r.AchievedRequestsPerSec))
		row("status shares 2xx / 429 / 503 / other", fmt.Sprintf("%.4f / %.4f / %.4f / %.4f",
			r.StatusShares["2xx"], r.StatusShares["429"], r.StatusShares["503"], r.StatusShares["other"]))
		row("ack p50 / p99", r.AckP50MS.text(" ms")+" / "+r.AckP99MS.text(" ms"))
		keys := make([]string, 0, len(r.Figures))
		for k := range r.Figures {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			unit := ""
			if strings.Contains(k, "seconds") || strings.HasPrefix(k, "pass_") {
				unit = " s"
			}
			row(k, r.Figures[k].text(unit))
		}
		agents := make([]string, 0, len(r.Agents))
		for a := range r.Agents {
			agents = append(agents, a)
		}
		sort.Strings(agents)
		for _, a := range agents {
			fk := make([]string, 0, len(r.Agents[a]))
			for k := range r.Agents[a] {
				fk = append(fk, k)
			}
			sort.Strings(fk)
			for _, k := range fk {
				unit := " s"
				if k == "over_interval" || strings.HasPrefix(k, "outcome_") {
					unit = ""
				}
				row(a+" "+k, r.Agents[a][k].text(unit))
			}
		}
		names := make([]string, 0, len(r.Containers))
		for n := range r.Containers {
			names = append(names, n)
		}
		sort.Strings(names)
		for _, n := range names {
			c := r.Containers[n]
			anon := "not read"
			if c.AnonMaxBytes > 0 {
				anon = fmt.Sprintf("%.0f MiB", c.AnonMaxBytes/(1<<20))
			}
			row(n, fmt.Sprintf("CPU mean %.1f %%, max %.1f %%; anon max %s; docker stats max %.0f MiB; "+
				"OOM-killed %v; restarts %d", c.CPUMeanPct, c.CPUMaxPct, anon, c.MemMaxBytes/(1<<20), c.OOMKilled, c.Restarts))
		}
		row("OOM kills / restarts", fmt.Sprintf("%d / %d", r.OOMKills, r.Restarts))
		b.WriteString("\n")
	}
	return os.WriteFile(filepath.Join(dir, "summary.md"), []byte(b.String()), 0o644)
}
