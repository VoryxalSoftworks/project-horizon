//go:build windows

package identity

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"

	"golang.org/x/sys/windows"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

// Become does nothing on Windows: the access list names the service, whoever writes the file.
func Become(string) error { return nil }

// serviceAccount is the account that the installed agent runs as. Windows makes it with the service.
var serviceAccount = `NT SERVICE\` + config.ServiceName

// agentSID is the account that the agent of this data folder runs as: the service's in the default folder once the service
// is installed, and otherwise the account that runs this command.
func agentSID(dir string) (string, error) {
	if strings.EqualFold(filepath.Clean(dir), filepath.Clean(config.DefaultDir())) {
		if sid, _, _, err := windows.LookupSID("", serviceAccount); err == nil {
			return sid.String(), nil
		}
	}
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return "", err
	}
	return user.User.Sid.String(), nil
}

// privateACL gives full control to SYSTEM, the Administrators group and the account that the agent runs as, and to
// nobody else. "P" drops what the parent folder grants (ProgramData lets every user read); "OICI" passes the
// entries on to every file made inside, so a file is private from the moment it exists.
func privateACL(dir string) (*windows.SECURITY_DESCRIPTOR, error) {
	sid, err := agentSID(dir)
	if err != nil {
		return nil, err
	}
	return windows.SecurityDescriptorFromString(
		"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;" + sid + ")")
}

func protect(dir, path string) error {
	descriptor, err := privateACL(dir)
	if err != nil {
		return err
	}
	dacl, _, err := descriptor.DACL()
	if err != nil {
		return err
	}
	return windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil)
}

// PrepareDir makes the data folder and gives it the private access list, which its files inherit.
func PrepareDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return protect(dir, dir)
}

// PrepareServiceDir makes the data folder of the installed service, owned by Administrators. Any user may create a folder or
// a link in ProgramData: one that another account made is refused, with what it may hold.
func PrepareServiceDir(dir string) error {
	administrators, err := windows.CreateWellKnownSid(windows.WinBuiltinAdministratorsSid)
	if err != nil {
		return err
	}
	if info, err := os.Lstat(dir); err == nil {
		if !info.IsDir() || info.Mode()&(os.ModeSymlink|os.ModeIrregular) != 0 {
			return fmt.Errorf("%s is not a plain folder: remove it first", dir)
		}
		descriptor, err := windows.GetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
		if err != nil {
			return err
		}
		owner, _, err := descriptor.Owner()
		if err != nil {
			return err
		}
		if !owner.Equals(administrators) && !owner.IsWellKnown(windows.WinLocalSystemSid) {
			return fmt.Errorf("%s belongs to %s, not to Administrators: remove it, or make them its owner", dir, owner)
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	if err := PrepareDir(dir); err != nil {
		return err
	}
	return windows.SetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION, administrators, nil, nil, nil)
}

// WritePrivate writes the file inside the private folder, then sets the private list on the file itself too.
func WritePrivate(path string, data []byte) error {
	if err := config.WriteAtomic(path, data, 0o600); err != nil {
		return err
	}
	return protect(filepath.Dir(path), path)
}
