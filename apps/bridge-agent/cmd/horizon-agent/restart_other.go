//go:build !windows

package main

import (
	"os"
	"syscall"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/update"
)

// restart replaces this process with the new binary, same arguments and environment.
func restart() error {
	exe, err := update.Executable()
	if err != nil {
		return err
	}
	return syscall.Exec(exe, os.Args, os.Environ()) //nolint:gosec // G204, G702: the agent's own binary with the arguments it was started with, no shell
}
