// Command horizon-agent is Horizon's Bridge Agent: it runs inside a customer's network, connects only outbound
// to the ingestion gateway, and sends the customer's data to Horizon (ADR-0012, ADR-0022).
//
//	horizon-agent enrol --gateway https://agents.example --code <code>   once, with the code a tenant admin made
//	horizon-agent run                                                  heartbeat, rotation and updates
//	horizon-agent upload --dataset demand_history sales.csv            send one file
//	horizon-agent version
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/agent"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/update"
)

// version is set at build time (-ldflags "-X main.version=1.2.3"); "dev" never updates itself.
var version = "dev"

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	log := slog.New(slog.NewJSONHandler(stderr, nil))
	if len(args) == 0 {
		usage(stderr)
		return 2
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	var err error
	switch args[0] {
	case "enrol":
		err = enrol(ctx, args[1:], stdout)
	case "run":
		err = serve(ctx, args[1:], log)
	case "upload":
		err = upload(ctx, args[1:], stdout)
	case "version":
		_, err = fmt.Fprintln(stdout, version)
	default:
		usage(stderr)
		return 2
	}
	if err != nil {
		log.Error("failed", "command", args[0], "error", err)
		return 1
	}
	return 0
}

func usage(w io.Writer) {
	fmt.Fprintln(w, "usage: horizon-agent enrol|run|upload|version [flags]")
}

func dirFlag(fs *flag.FlagSet) *string {
	return fs.String("data", config.DefaultDir(), "the agent's data folder")
}

func enrol(ctx context.Context, args []string, stdout io.Writer) error {
	fs := flag.NewFlagSet("enrol", flag.ContinueOnError)
	dir := dirFlag(fs)
	gatewayURL := fs.String("gateway", "", "the ingestion gateway's https:// URL")
	code := fs.String("code", "", "the one-time enrolment code (or HORIZON_AGENT_CODE)")
	caBundle := fs.String("ca-bundle", "", "PEM file of the CAs that sign the gateway's certificate (optional)")
	window := fs.String("update-window", "", "local hours updates may be applied in, HH:MM-HH:MM (optional)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *code == "" {
		*code = os.Getenv("HORIZON_AGENT_CODE") // keeps the code out of the process list
	}
	if *code == "" {
		return errors.New("enrol needs --code or HORIZON_AGENT_CODE")
	}
	settings := config.Config{Gateway: *gatewayURL, CABundle: *caBundle, Update: config.Update{Window: *window}}
	id, err := agent.Enrol(ctx, *dir, settings, strings.TrimSpace(*code))
	if err != nil {
		return err
	}
	_, err = fmt.Fprintf(stdout, "enrolled; certificate %s valid until %s\n", id.Fingerprint()[:16], id.Leaf.NotAfter.UTC())
	return err
}

func serve(ctx context.Context, args []string, log *slog.Logger) error {
	fs := flag.NewFlagSet("run", flag.ContinueOnError)
	dir := dirFlag(fs)
	if err := fs.Parse(args); err != nil {
		return err
	}
	if exe, err := update.Executable(); err == nil {
		update.Clean(exe)
	}
	a, err := agent.Open(*dir, version, log)
	if err != nil {
		return err
	}
	restarted := make(chan string, 1)
	a.Updated = func(next string) { restarted <- next }
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- a.Run(ctx) }()
	log.Info("agent started", "version", version)
	select {
	case err := <-done:
		return err
	case next := <-restarted:
		cancel()
		if err := <-done; err != nil {
			log.Warn("the old version stopped with an error", "error", err) // the new one is in place: start it
		}
		log.Info("restarting into the new version", "version", next)
		return restart()
	}
}

func upload(ctx context.Context, args []string, stdout io.Writer) error {
	fs := flag.NewFlagSet("upload", flag.ContinueOnError)
	dir := dirFlag(fs)
	dataset := fs.String("dataset", "", "the canonical dataset, such as demand_history")
	contentType := fs.String("content-type", "text/csv", "text/csv or the XLSX media type")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if fs.NArg() != 1 || *dataset == "" {
		return errors.New("upload needs --dataset and one file")
	}
	a, err := agent.Open(*dir, version, slog.New(slog.DiscardHandler))
	if err != nil {
		return err
	}
	batch, err := a.Client.Upload(ctx, fs.Arg(0), *contentType, *dataset)
	if err != nil {
		return err
	}
	rows := "?"
	if batch.Rows != nil {
		rows = fmt.Sprint(*batch.Rows)
	}
	_, err = fmt.Fprintf(stdout, "batch %s: %s, %s rows, %d problems\n", batch.ID, batch.Status, rows, batch.Problems)
	return err
}
