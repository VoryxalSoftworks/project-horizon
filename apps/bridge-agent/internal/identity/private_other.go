//go:build !windows

package identity

import (
	"os"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

// PrepareDir makes the data folder, open to its owner only.
func PrepareDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return os.Chmod(dir, 0o700) //nolint:gosec // G302: a folder needs the execute bit; only its owner has it
}

// writePrivate writes a file only its owner can read or write.
func writePrivate(path string, data []byte) error {
	return config.WriteAtomic(path, data, 0o600)
}
