// Command fleet sends OTLP/HTTP traces shaped like a fleet of services (`fleet send`), and summarizes what a load
// step recorded (`fleet summarize <dir>`). See scripts/loadtest/README.md.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"syscall"

	"github.com/AgentTel/agenttel/scripts/loadtest/fleet"
)

const usage = `usage:
  fleet send [flags]       send a fleet's traces (fleet send -h for the flags)
  fleet summarize <dir>    write <dir>/summary.json and summary.md from what run.sh recorded
`

func main() {
	if len(os.Args) < 2 {
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	switch os.Args[1] {
	case "send":
		os.Exit(send(os.Args[2:]))
	case "summarize":
		os.Exit(summarize(os.Args[2:]))
	default:
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
}

func send(args []string) int {
	cfg := fleet.DefaultConfig()
	fs := fleet.SendFlags(&cfg)
	if err := fs.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		return 2
	}
	if err := cfg.Validate(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 2
	}
	var out io.Writer = os.Stdout
	if cfg.Out != "" && cfg.Out != "stdout" && cfg.Out != "-" {
		f, err := os.Create(cfg.Out)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			return 1
		}
		defer f.Close()
		out = f
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := fleet.Send(ctx, cfg, out); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	return 0
}

func summarize(args []string) int {
	if len(args) != 1 {
		fmt.Fprint(os.Stderr, usage)
		return 2
	}
	s, err := fleet.Summarize(args[0])
	if err == nil {
		err = fleet.WriteSummary(args[0], s)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	md, err := os.ReadFile(args[0] + "/summary.md")
	if err == nil {
		_, _ = os.Stdout.Write(md)
	}
	return 0
}
