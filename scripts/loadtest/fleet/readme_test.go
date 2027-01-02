package fleet

import (
	"flag"
	"os"
	"regexp"
	"sort"
	"strings"
	"testing"
)

// F10: every flag in the README's table is a send flag, and every send flag is in the table.
func TestReadmeFlags(t *testing.T) {
	readme, err := os.ReadFile("../README.md")
	if err != nil {
		t.Fatal(err)
	}
	row := regexp.MustCompile("(?m)^\\| `--([a-z-]+)`")
	inTable := map[string]bool{}
	for _, m := range row.FindAllStringSubmatch(string(readme), -1) {
		inTable[m[1]] = true
	}
	cfg := DefaultConfig()
	fs := SendFlags(&cfg)
	if fs == nil {
		t.Fatal("no send flags")
	}
	defined := map[string]bool{}
	fs.VisitAll(func(f *flag.Flag) { defined[f.Name] = true })
	if len(defined) == 0 {
		t.Fatal("no send flags")
	}
	var missing, extra []string
	for name := range defined {
		if !inTable[name] {
			missing = append(missing, name)
		}
	}
	for name := range inTable {
		if !defined[name] {
			extra = append(extra, name)
		}
	}
	sort.Strings(missing)
	sort.Strings(extra)
	if len(missing)+len(extra) > 0 {
		t.Fatalf("send flags not in the README's table: %v; in the table but not a flag: %v", missing, extra)
	}
}

// The gateway reads the ingest key through bearertokenauth, which trims the file's closing newline (the server writes
// one). ${file:...} in a header keeps it, and Go refuses such a header, so every export would fail.
func TestGatewayKeyIsTrimmed(t *testing.T) {
	b, err := os.ReadFile("../gateway.yaml")
	if err != nil {
		t.Fatal(err)
	}
	var lines []string // the configuration without its comments
	for _, line := range strings.Split(string(b), "\n") {
		if !strings.HasPrefix(strings.TrimSpace(line), "#") {
			lines = append(lines, line)
		}
	}
	conf := strings.Join(lines, "\n")
	for _, want := range []string{
		`(?m)^extensions:\n  bearertokenauth:\n    header: X-AgentTel-API-Key\n    scheme: ""\n    filename: /data/quickstart-ingest-key$`,
		`(?m)^    auth:\n      authenticator: bearertokenauth$`,
		`(?m)^  extensions: \[bearertokenauth\]$`,
	} {
		if !regexp.MustCompile(want).MatchString(conf) {
			t.Errorf("gateway.yaml lacks %q", want)
		}
	}
	if regexp.MustCompile(`\$\{file:`).MatchString(conf) {
		t.Error("gateway.yaml reads a file with ${file:...}, which keeps its newline")
	}
}
