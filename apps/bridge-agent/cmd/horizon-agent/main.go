// Command horizon-agent is Horizon's Bridge Agent: it runs inside a customer's network, connects only outbound
// to the ingestion gateway, and sends the customer's data to Horizon (ADR-0012, ADR-0022).
//
//	horizon-agent enrol --gateway https://agents.example --code <code>   once, with the code a tenant admin made
//	horizon-agent run                                                  heartbeat, rotation, updates and waiting files
//	horizon-agent upload --dataset demand_history sales.csv            send one file
//	horizon-agent plan                                                 what Horizon may ask this agent to read
//	horizon-agent trust <fingerprint>                                  another key that may sign that plan
//	horizon-agent source add|list|remove|check|preview                 the databases it may read, on this machine only
//	horizon-agent remove-data --yes                                    delete what it keeps, before or after an uninstall
//	horizon-agent version
//
// The packages call two more: `update --service` replaces the binary with a newer release and restarts the service, and on
// Windows `prepare-service` finishes the installation.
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
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/update"
)

// exitRefused is how `run` ends when the gateway refuses the agent: it was revoked, so systemd does not start it again.
const exitRefused = 3

// version is set at build time (-ldflags "-X main.version=1.2.3"); "dev" never updates itself.
var version = "dev"

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	log := slog.New(slog.NewJSONHandler(serviceLog(stderr), nil))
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
		err = upload(ctx, args[1:], stdout, log)
	case "plan":
		err = showPlan(ctx, args[1:], stdout, log)
	case "trust":
		err = trust(args[1:], stdout)
	case "source":
		err = sources(ctx, args[1:], os.Stdin, stdout)
	case "update":
		err = updater(ctx, args[1:], log)
	case "prepare-service":
		err = prepareService()
	case "remove-data":
		err = removeData(args[1:], stdout)
	case "version":
		_, err = fmt.Fprintln(stdout, version)
	default:
		usage(stderr)
		return 2
	}
	if err != nil {
		log.Error("failed", "command", args[0], "error", err)
		if args[0] == "run" && gateway.Refused(err) {
			return exitRefused
		}
		return 1
	}
	return 0
}

func usage(w io.Writer) {
	fmt.Fprintln(w, "usage: horizon-agent enrol|run|upload|plan|trust|source|remove-data|version [flags]")
}

// open reads the flags, and then leaves root for the account that owns the data folder.
func open(fs *flag.FlagSet, dir *string, args []string) error {
	if err := fs.Parse(args); err != nil {
		return err
	}
	return identity.Become(*dir)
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
	if err := open(fs, dir, args); err != nil {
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
	service := fs.Bool("service", false, "run as the installed service: wait for the enrolment, and leave updates to the updater")
	if err := open(fs, dir, args); err != nil {
		return err
	}
	if *service {
		return asService(ctx, config.ServiceName, func(ctx context.Context) error {
			if err := enrolled(ctx, *dir, log); err != nil || ctx.Err() != nil {
				return err
			}
			a, err := agent.Open(*dir, version, log)
			if err != nil {
				return err
			}
			a.Settings.Update.Disabled = true
			log.Info("agent started", "version", version)
			return a.Run(ctx)
		})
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

// showPlan checks the agent's job plan and prints what it reads, so that the customer's IT can see it on their own
// machine. The names in it were checked: they hold no control character that a terminal could follow.
func showPlan(ctx context.Context, args []string, stdout io.Writer, log *slog.Logger) error {
	fs := flag.NewFlagSet("plan", flag.ContinueOnError)
	dir := dirFlag(fs)
	if err := open(fs, dir, args); err != nil {
		return err
	}
	a, err := agent.Open(*dir, version, log)
	if err != nil {
		return err
	}
	p, err := a.Plan(ctx)
	if err != nil {
		return err
	}
	if p == nil {
		_, err = fmt.Fprintln(stdout, "no job was approved for this agent")
		return err
	}
	_, _ = fmt.Fprintf(stdout, "plan %d, signed %q, %d jobs\n", p.Version, p.IssuedAt, len(p.Jobs))
	for _, job := range p.Jobs {
		m := job.Mapping
		_, err = fmt.Fprintf(stdout, "%s version %d: %q from %s.%s in %s, columns %s\n", job.MappingID, job.Version, m.Dataset,
			m.Relation.Schema, m.Relation.Name, m.Source, strings.Join(m.Reads(), ", "))
	}
	return err
}

func trust(args []string, stdout io.Writer) error {
	fs := flag.NewFlagSet("trust", flag.ContinueOnError)
	dir := dirFlag(fs)
	if err := open(fs, dir, args); err != nil {
		return err
	}
	if fs.NArg() != 1 {
		return errors.New("trust needs the fingerprint that the app shows")
	}
	settings, err := config.Load(*dir)
	if err != nil {
		return err
	}
	if settings.TenantID == "" || settings.AgentID == "" { // enrolled before the code said it: a person checks it
		id, err := identity.Load(*dir)
		if err != nil {
			return err
		}
		if settings.TenantID, settings.AgentID, err = id.Subject(); err != nil {
			return err
		}
	}
	if settings.PlanKeys, err = plan.Trust(settings.PlanKeys, strings.TrimSpace(fs.Arg(0)), plan.StoredKey(*dir)); err != nil {
		return err
	}
	if err := config.Save(*dir, settings); err != nil {
		return err
	}
	_, err = fmt.Fprintf(stdout, "job plans signed with this key are accepted from now on, for agent %q of tenant %q only: check "+
		"in Horizon that these are this agent's ids\n", settings.AgentID, settings.TenantID)
	return err
}

func upload(ctx context.Context, args []string, stdout io.Writer, log *slog.Logger) error {
	fs := flag.NewFlagSet("upload", flag.ContinueOnError)
	dir := dirFlag(fs)
	dataset := fs.String("dataset", "", "the canonical dataset, such as demand_history")
	contentType := fs.String("content-type", "text/csv", "text/csv, or the media type of XLSX or Parquet")
	if err := open(fs, dir, args); err != nil {
		return err
	}
	if fs.NArg() != 1 || *dataset == "" {
		return errors.New("upload needs --dataset and one file")
	}
	a, err := agent.Open(*dir, version, log)
	if err != nil {
		return err
	}
	batch, err := a.Upload(ctx, fs.Arg(0), *contentType, *dataset)
	if err != nil {
		return err
	}
	if batch == nil {
		_, err = fmt.Fprintln(stdout, "kept: the file could not be sent now, and `horizon-agent run` sends it later")
		return err
	}
	rows := "?"
	if batch.Rows != nil {
		rows = fmt.Sprint(*batch.Rows)
	}
	_, err = fmt.Fprintf(stdout, "batch %s: %s, %s rows, %d problems\n", batch.ID, batch.Status, rows, batch.Problems)
	return err
}
