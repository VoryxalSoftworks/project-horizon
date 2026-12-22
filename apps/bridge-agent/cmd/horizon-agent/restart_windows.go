//go:build windows

package main

import (
	"os"
	"os/exec"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/update"
)

// restart starts the new binary with the same arguments, and this process ends.
func restart() error {
	exe, err := update.Executable()
	if err != nil {
		return err
	}
	cmd := exec.Command(exe, os.Args[1:]...) // #nosec G204 -- the agent's own binary
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	return cmd.Start()
}
