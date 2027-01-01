package fleet

import (
	"fmt"
	"math"
	"strconv"
	"strings"
)

// Head sampling as the OpenTelemetry probability sampling spec has it (tracestate-probability-sampling.md):
//
//	T, the rejection threshold = (1 - p) * 2^56, here 2^56 - round(p * 2^56) at full 56-bit precision
//	R, the randomness          = the trace id's least significant 56 bits (the W3C random flag is set)
//	kept when R >= T; each kept span carries tracestate ot=th:<T as 14 hex digits, trailing zeros removed>
//	adjusted count             = 2^56 / (2^56 - T) = 1/p
const thresholdSpace = uint64(1) << 56

// Threshold is the rejection threshold T for a sampling probability p; 0 keeps everything.
func Threshold(p float64) uint64 {
	if p >= 1 {
		return 0
	}
	keep := uint64(math.Round(p * float64(thresholdSpace)))
	if keep == 0 {
		keep = 1
	}
	return thresholdSpace - keep
}

// ThresholdString is T as the th sub-key writes it: 14 hex digits with trailing zeros removed ("0" for 0).
func ThresholdString(t uint64) string {
	if t == 0 {
		return "0"
	}
	return strings.TrimRight(fmt.Sprintf("%014x", t), "0")
}

// Randomness is R: the trace id's least significant 56 bits.
func Randomness(id [16]byte) uint64 {
	var r uint64
	for _, b := range id[9:] {
		r = r<<8 | uint64(b)
	}
	return r
}

// Keep is the sampling decision for a trace: R >= T.
func Keep(id [16]byte, t uint64) bool { return Randomness(id) >= t }

// AdjustedCount is what a span with this th stands for, by the server's formula: 2^56 / (2^56 - T), T being th
// extended with trailing zeros to 14 digits. 0 when th isn't a valid threshold.
func AdjustedCount(th string) float64 {
	if len(th) == 0 || len(th) > 14 {
		return 0
	}
	t, err := strconv.ParseUint(th+strings.Repeat("0", 14-len(th)), 16, 64)
	if err != nil || t >= thresholdSpace {
		return 0
	}
	return float64(thresholdSpace) / float64(thresholdSpace-t)
}
