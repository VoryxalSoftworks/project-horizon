//go:build !windows

package identity

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"syscall"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

// Become gives up root for the account that owns the data folder, for good. An administrator's `enrol` or `source add` then
// writes files that the service can read, and root never writes in a folder that a lesser account controls. Nothing
// happens when the folder is root's own or is not there yet, or when the command does not run as root.
func Become(dir string) error {
	if os.Geteuid() != 0 {
		return nil
	}
	info, err := os.Stat(dir) //nolint:gosec // G703: an administrator names the folder
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	owner, ok := info.Sys().(*syscall.Stat_t)
	if !ok || owner.Uid == 0 {
		return nil
	}
	uid, gid := int(owner.Uid), int(owner.Gid)
	if err := errors.Join(syscall.Setgroups([]int{gid}), syscall.Setgid(gid), syscall.Setuid(uid)); err != nil {
		return fmt.Errorf("switch to the account that owns %s: %w", dir, err)
	}
	return nil
}

// OpenDir opens the data folder. Its parent is root's, so nobody else can put a link in its place.
func OpenDir(dir string) (*os.Root, error) { return os.OpenRoot(dir) }

// PrepareDir makes the data folder, open to its owner only.
func PrepareDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return os.Chmod(dir, 0o700) //nolint:gosec // G302: a folder needs the execute bit; only its owner has it
}

// WritePrivate writes a file only its owner can read or write.
func WritePrivate(path string, data []byte) error {
	return config.WriteAtomic(path, data, 0o600)
}
