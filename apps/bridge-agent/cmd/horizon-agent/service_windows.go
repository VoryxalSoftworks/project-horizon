//go:build windows

package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"time"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/eventlog"
	"golang.org/x/sys/windows/svc/mgr"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
)

const stopWait = time.Minute

// events writes each log line to the Windows event log.
type events struct{ log *eventlog.Log }

func (e events) Write(line []byte) (int, error) {
	text := string(line[:min(len(line), 30000)]) // the event log takes 31,839 characters
	var err error
	switch {
	case bytes.Contains(line, []byte(`"level":"ERROR"`)):
		err = e.log.Error(1, text)
	case bytes.Contains(line, []byte(`"level":"WARN"`)):
		err = e.log.Warning(1, text)
	default:
		err = e.log.Info(1, text)
	}
	return len(line), err
}

// serviceLog is the event log for a service, which has no console.
func serviceLog(stderr io.Writer) io.Writer {
	if service, err := svc.IsWindowsService(); err != nil || !service {
		return stderr
	}
	log, err := eventlog.Open(config.ServiceName)
	if err != nil {
		return stderr
	}
	return events{log}
}

// asService answers the service manager while work runs. In a console it only runs work.
func asService(ctx context.Context, name string, work func(context.Context) error) error {
	service, err := svc.IsWindowsService()
	if err != nil {
		return err
	}
	if !service {
		return work(ctx)
	}
	h := &handler{work: work}
	return errors.Join(svc.Run(name, h), h.err)
}

type handler struct {
	work func(context.Context) error
	err  error
}

// Execute is the service's life. A revoked agent stops, which the service manager leaves so. Any other error ends the process
// without a word to it, which it takes as a crash: it starts the service again (prepareService).
func (h *handler) Execute(_ []string, requests <-chan svc.ChangeRequest, status chan<- svc.Status) (bool, uint32) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- h.work(ctx) }()
	status <- svc.Status{State: svc.Running, Accepts: svc.AcceptStop | svc.AcceptShutdown}
	for {
		select {
		case err := <-done:
			if err == nil {
				return false, 0
			}
			slog.New(slog.NewJSONHandler(serviceLog(os.Stderr), nil)).Error("the service ended", "error", err)
			if !gateway.Refused(err) {
				os.Exit(1)
			}
			return true, exitRefused
		case request := <-requests:
			switch request.Cmd {
			case svc.Interrogate:
				status <- request.CurrentStatus
			case svc.Stop, svc.Shutdown:
				status <- svc.Status{State: svc.StopPending, WaitHint: uint32(stopWait / time.Millisecond)}
				cancel()
				select {
				case h.err = <-done:
				case <-time.After(stopWait):
				}
				return false, 0
			}
		}
	}
}

// errReplaced ends the updater after an update, so that the service manager starts its new version.
var errReplaced = errors.New("updated: starting the new version")

func updateService(ctx context.Context, dir, exe string, log *slog.Logger) error {
	return asService(ctx, config.UpdaterName, func(ctx context.Context) error {
		replaced, stopped := false, false
		for {
			wait := updateEvery
			if !replaced {
				next, err := upgrade(ctx, dir, exe, log)
				if err != nil {
					log.Warn("update failed; trying again later", "error", err)
				}
				replaced = next != ""
			}
			if replaced { // until it works: the new version of this updater would find nothing to do
				err := restartAgent(ctx, &stopped)
				if err == nil {
					return errReplaced
				}
				log.Warn("the new version is in place, but the agent was not restarted; trying again", "error", err)
				wait = time.Minute
			}
			select {
			case <-ctx.Done():
				return nil
			case <-time.After(wait):
			}
		}
	})
}

// withAgent opens the agent's service.
func withAgent(name string, access uint32, use func(*mgr.Service) error) error {
	manager, err := windows.OpenSCManager(nil, nil, windows.SC_MANAGER_CONNECT)
	if err != nil {
		return err
	}
	defer windows.CloseServiceHandle(manager) //nolint:errcheck // nothing to do about it
	wide, err := windows.UTF16PtrFromString(name)
	if err != nil {
		return err
	}
	handle, err := windows.OpenService(manager, wide, access)
	if err != nil {
		return err
	}
	service := &mgr.Service{Name: name, Handle: handle}
	defer service.Close()
	return use(service)
}

// restartAgent stops and starts the agent's service. One that an administrator stopped stays stopped; stopped says that an
// earlier try did it.
func restartAgent(ctx context.Context, stopped *bool) error {
	return withAgent(config.ServiceName, windows.SERVICE_QUERY_STATUS|windows.SERVICE_START|windows.SERVICE_STOP, func(s *mgr.Service) error {
		status, err := s.Query()
		if err != nil || status.State == svc.Stopped && !*stopped {
			return err
		}
		if status.State != svc.Stopped && status.State != svc.StopPending {
			if _, err := s.Control(svc.Stop); err != nil && !errors.Is(err, windows.ERROR_SERVICE_NOT_ACTIVE) {
				return err
			}
		}
		*stopped = true
		for deadline := time.Now().Add(2 * stopWait); ; {
			status, err := s.Query()
			if err != nil {
				return err
			}
			if status.State == svc.Stopped {
				return s.Start()
			}
			if time.Now().After(deadline) {
				return errors.New("it did not stop")
			}
			select {
			case <-ctx.Done():
				return s.Start() // the machine's own stop comes for both; a start is refused then
			case <-time.After(200 * time.Millisecond):
			}
		}
	})
}

// serviceRuns says whether the agent's service is anything but stopped.
func serviceRuns() (bool, error) {
	running := false
	err := withAgent(config.ServiceName, windows.SERVICE_QUERY_STATUS, func(s *mgr.Service) error {
		status, err := s.Query()
		running = status.State != svc.Stopped
		return err
	})
	if errors.Is(err, windows.ERROR_SERVICE_DOES_NOT_EXIST) {
		return false, nil
	}
	return running, err
}

// prepareService is the part of the installation that the MSI leaves to the agent, as SYSTEM and once the services exist: the
// data folder with its access list, and a new start 10 seconds after a crash.
func prepareService() error {
	err := prepare()
	if err != nil { // the MSI says only that it failed
		if log, opened := eventlog.Open(config.ServiceName); opened == nil {
			_ = log.Error(1, "the installation failed: "+err.Error())
			_ = log.Close()
		}
	}
	return err
}

func prepare() error {
	if err := identity.PrepareServiceDir(config.DefaultDir()); err != nil {
		return fmt.Errorf("prepare the data folder: %w", err)
	}
	for _, name := range []string{config.ServiceName, config.UpdaterName} {
		// SERVICE_START is what a restart action asks for.
		err := withAgent(name, windows.SERVICE_CHANGE_CONFIG|windows.SERVICE_START, func(s *mgr.Service) error {
			return s.SetRecoveryActions([]mgr.RecoveryAction{{Type: mgr.ServiceRestart, Delay: 10 * time.Second}}, 24*60*60)
		})
		if err != nil {
			return fmt.Errorf("the recovery of the service %s: %w", name, err)
		}
	}
	return nil
}
