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

// Become only refuses a link in place of the data folder. No account is left on Windows: the access list names the service,
// whoever writes the file.
func Become(dir string) error {
	root, err := OpenDir(dir)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	return root.Close()
}

// OpenDir opens the data folder, and refuses a link. The service's account may replace the folder with one, and an
// administrator's command would then write or delete wherever it leads.
func OpenDir(dir string) (*os.Root, error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, err
	}
	opened, err := root.Stat(".")
	if err == nil {
		var named os.FileInfo
		if named, err = os.Lstat(dir); err == nil && !os.SameFile(opened, named) {
			err = fmt.Errorf("%s is a link, not a folder: remove it first", dir)
		}
	}
	if err != nil {
		return nil, errors.Join(err, root.Close())
	}
	return root, nil
}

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
	if err := os.MkdirAll(filepath.Dir(dir), 0o700); err != nil {
		return err
	}
	err := os.Mkdir(dir, 0o700)
	made := err == nil
	if errors.Is(err, fs.ErrExist) {
		err = os.MkdirAll(dir, 0o700) // an error unless it is a folder
	}
	if err != nil {
		return err
	}
	if err := protect(dir, dir); err != nil {
		return err
	}
	return ownAsAdministrator(dir, made)
}

// ownAsAdministrator gives a folder that an administrator's command made to the Administrators group. Windows may make the
// person its owner, and the installer of the service trusts no folder of a single account (PrepareServiceDir). One that
// was there before is given only if it is the person's own: another account's keeps its owner, and the installer refuses it.
func ownAsAdministrator(dir string, made bool) error {
	token := windows.GetCurrentProcessToken()
	if !token.IsElevated() {
		return nil
	}
	if !made {
		user, err := token.GetTokenUser()
		if err != nil {
			return err
		}
		descriptor, err := windows.GetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
		if err != nil {
			return err
		}
		if owner, _, err := descriptor.Owner(); err != nil || !owner.Equals(user.User.Sid) {
			return err
		}
	}
	administrators, err := windows.CreateWellKnownSid(windows.WinBuiltinAdministratorsSid)
	if err != nil {
		return err
	}
	return windows.SetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION, administrators, nil, nil, nil)
}

// PrepareServiceDir makes the data folder of the installed service, owned by Administrators. Any user may create a folder or
// a link in ProgramData: one that another account made is refused, with what it may hold.
func PrepareServiceDir(dir string) error {
	administrators, err := windows.CreateWellKnownSid(windows.WinBuiltinAdministratorsSid)
	if err != nil {
		return err
	}
	service, err := agentSID(dir)
	if err != nil {
		return err
	}
	var before []string // files that an administrator's commands wrote before there was a service
	if root, err := OpenDir(dir); err == nil {
		defer root.Close()
		descriptor, err := windows.GetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION)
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
		if !strings.Contains(descriptor.String(), service) { // else the service could have put a hard link here
			entries, err := fs.ReadDir(root.FS(), ".")
			if err != nil {
				return err
			}
			for _, entry := range entries {
				if entry.Type().IsRegular() {
					before = append(before, filepath.Join(dir, entry.Name()))
				}
			}
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	if err := PrepareDir(dir); err != nil {
		return err
	}
	for _, path := range before { // WritePrivate gave them a list of their own, without the service
		if err := protect(dir, path); err != nil {
			return err
		}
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
