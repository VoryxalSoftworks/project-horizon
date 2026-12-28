//go:build windows

package main

import (
	"context"
	"log/slog"
	"os"
	"path/filepath"
	"testing"
	"time"

	"golang.org/x/sys/windows/svc"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

// The service manager's side is played by the test: no service is installed.
func TestTheServiceStartsStopsAndWaitsForEnrolment(t *testing.T) {
	dir := t.TempDir()
	waited := make(chan struct{})
	h := &handler{work: func(ctx context.Context) error {
		if err := enrolled(ctx, dir, slog.New(slog.DiscardHandler)); err != nil {
			return err
		}
		close(waited)
		<-ctx.Done()
		return nil
	}}
	requests, status := make(chan svc.ChangeRequest), make(chan svc.Status, 4)
	type end struct {
		specific bool
		code     uint32
	}
	ended := make(chan end, 1)
	go func() {
		specific, code := h.Execute(nil, requests, status)
		ended <- end{specific, code}
	}()
	if s := <-status; s.State != svc.Running || s.Accepts&svc.AcceptStop == 0 {
		t.Fatalf("it did not start: %+v", s)
	}
	select {
	case <-waited:
		t.Fatal("it did not wait for the enrolment")
	case <-time.After(100 * time.Millisecond):
	}
	if err := os.WriteFile(filepath.Join(dir, config.File), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	select {
	case <-waited:
	case <-time.After(2 * enrolledEvery):
		t.Fatal("it did not see the enrolment")
	}
	requests <- svc.ChangeRequest{Cmd: svc.Stop}
	if s := <-status; s.State != svc.StopPending {
		t.Fatalf("it does not say that it stops: %+v", s)
	}
	if e := <-ended; e.specific || e.code != 0 {
		t.Fatalf("it stopped with an error: %+v", e)
	}
}
