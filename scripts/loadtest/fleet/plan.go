package fleet

import (
	"fmt"
	"math"
	"math/rand/v2"
	"sort"
)

// latencySpread is the log-normal sigma of operations' medians around --latency-ms, and of requests around their
// operation's median.
const latencySpread = 0.5

// NewPlan lays out the fleet for a seed: services svc-0001…, their operations, each with its own median latency,
// and whom each calls. A service calls only services of a higher index, so the call graph has no loop.
func NewPlan(cfg Config) (*Plan, error) {
	if err := cfg.Validate(); err != nil {
		return nil, err
	}
	rng := rand.New(rand.NewPCG(uint64(cfg.Seed), 0x5eed_0f_f1ee7))
	plan := &Plan{Services: make([]Service, cfg.Services)}
	for i := range plan.Services {
		s := Service{Index: i, Name: serviceName(i)}
		s.Ops = make([]Operation, cfg.OpsPerService)
		for j := range s.Ops {
			method := "GET"
			if j%5 == 4 {
				method = "POST"
			}
			route := fmt.Sprintf("/api/r%04d", j+1)
			s.Ops[j] = Operation{
				Name: method + " " + route, Method: method, Route: route,
				MedianMS: cfg.LatencyMS * math.Exp(latencySpread*rng.NormFloat64()),
			}
		}
		higher := cfg.Services - 1 - i
		n := min(cfg.Deps, higher)
		picked := map[int]bool{}
		for len(picked) < n {
			picked[i+1+rng.IntN(higher)] = true
		}
		for d := range picked {
			s.Deps = append(s.Deps, d)
		}
		sort.Ints(s.Deps)
		plan.Services[i] = s
	}
	return plan, nil
}

func serviceName(i int) string { return fmt.Sprintf("svc-%04d", i+1) }

// Chosen are the k services a scenario acts on: those the most other services call, ties to the lower index.
func (p *Plan) Chosen(k int) []int {
	callers := make([]int, len(p.Services))
	for _, s := range p.Services {
		for _, d := range s.Deps {
			callers[d]++
		}
	}
	order := make([]int, len(p.Services))
	for i := range order {
		order[i] = i
	}
	sort.SliceStable(order, func(a, b int) bool { return callers[order[a]] > callers[order[b]] })
	return order[:min(k, len(order))]
}
