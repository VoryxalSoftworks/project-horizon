package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/update"
)

const (
	enrolledEvery = 5 * time.Second
	updateEvery   = 15 * time.Minute // an update window shorter than this could be missed
)

// enrolled waits until the data folder has the settings, which an enrolment writes last. A service that was just installed is
// then ready by itself.
func enrolled(ctx context.Context, dir string, log *slog.Logger) error {
	for said := false; ; said = true {
		_, err := os.Stat(filepath.Join(dir, config.File))
		if !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		if !said {
			log.Info("waiting for `horizon-agent enrol`", "data", dir)
		}
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(enrolledEvery):
		}
	}
}

// updater is the only part of an installed agent that may write the binary (ADR-0030). With --service it restarts the agent
// too; on Windows it is then a service of its own, and goes on until it is stopped.
func updater(ctx context.Context, args []string, log *slog.Logger) error {
	fs := flag.NewFlagSet("update", flag.ContinueOnError)
	dir := dirFlag(fs)
	service := fs.Bool("service", false, "restart the installed service after an update")
	if err := fs.Parse(args); err != nil { // not open: it needs its rights to replace the binary
		return err
	}
	exe, err := update.Executable()
	if err != nil {
		return err
	}
	update.Clean(exe)
	if *service {
		return updateService(ctx, *dir, exe, log)
	}
	_, err = upgrade(ctx, *dir, exe, log)
	return err
}

func upgrade(ctx context.Context, dir, exe string, log *slog.Logger) (string, error) {
	settings, err := config.Load(dir)
	if errors.Is(err, fs.ErrNotExist) {
		return "", nil // not enrolled yet
	}
	if err != nil {
		return "", err
	}
	next, err := update.Upgrade(ctx, update.Client(), settings.Update, version, exe, time.Now())
	if next != "" {
		log.Info("updated", "from", version, "to", next)
	}
	return next, err
}

// kept is everything that the agent writes in its data folder.
var kept = []string{config.File, "identity.pem", "plan.json", "sources.json", "jobs", "work", "queue", ".tmp-*"}

// removeData deletes what the agent keeps, and the folder if nothing else is in it.
func removeData(args []string, stdout io.Writer) error {
	flags := flag.NewFlagSet("remove-data", flag.ContinueOnError)
	dir := dirFlag(flags)
	yes := flags.Bool("yes", false, "really delete it")
	if err := flags.Parse(args); err != nil { // not open: only an administrator may remove the folder itself
		return err
	}
	if !*yes {
		return fmt.Errorf("this deletes the agent's key, the databases' passwords and what waits to be sent from %s, "+
			"and nothing brings them back: add --yes", *dir)
	}
	if *dir == config.DefaultDir() {
		running, err := serviceRuns()
		if err != nil {
			return err
		}
		if running {
			return errors.New("the agent's service is running: stop it first")
		}
	}
	root, err := identity.OpenDir(*dir)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer root.Close()
	for _, pattern := range kept { // through root: no link leads out of the folder
		names, err := fs.Glob(root.FS(), pattern)
		if err != nil {
			return err
		}
		for _, name := range names {
			if err := root.RemoveAll(name); err != nil {
				return err
			}
		}
	}
	if err := root.Close(); err != nil { // Windows keeps an open folder
		return err
	}
	if err := os.Remove(*dir); err != nil && !errors.Is(err, fs.ErrNotExist) {
		_, err = fmt.Fprintf(stdout, "the agent's data is gone; %s stays: %v\n", *dir, err)
		return err
	}
	_, err = fmt.Fprintf(stdout, "removed %s\n", *dir)
	return err
}
