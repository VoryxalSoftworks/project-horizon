//go:build !windows

package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os/exec"
	"time"
)

const unit = "horizon-agent.service" // packaging/linux

// systemd reads what the agent writes, and stops it with SIGTERM.
func serviceLog(stderr io.Writer) io.Writer { return stderr }

func asService(ctx context.Context, _ string, work func(context.Context) error) error {
	return work(ctx)
}

func prepareService() error { return errors.New("only the Windows installer needs this") }

// updateService looks once: horizon-agent-update.timer starts it again.
func updateService(ctx context.Context, dir, exe string, log *slog.Logger) error {
	next, err := upgrade(ctx, dir, exe, log)
	if err != nil || next == "" {
		return err
	}
	for try := 1; ; try++ { // now, because the next run finds nothing to update
		out, err := exec.CommandContext(ctx, "systemctl", "try-restart", unit).CombinedOutput()
		if err == nil {
			return nil
		}
		err = fmt.Errorf("version %s is in place, but the agent was not restarted: %w: %s", next, err, out)
		if try == 5 {
			return err
		}
		log.Warn("trying again", "error", err)
		select {
		case <-ctx.Done():
			return err
		case <-time.After(30 * time.Second):
		}
	}
}

func serviceRuns() (bool, error) {
	err := exec.Command("systemctl", "is-active", "--quiet", unit).Run()
	var stopped *exec.ExitError
	if errors.As(err, &stopped) || errors.Is(err, exec.ErrNotFound) { // no systemd: no service
		return false, nil
	}
	return err == nil, err
}
