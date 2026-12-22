//go:build windows

package identity

import (
	"os"

	"golang.org/x/sys/windows"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

// privateACL gives full control to SYSTEM, the Administrators group and the account that runs the agent, and to
// nobody else. "P" drops what the parent folder grants (ProgramData lets every user read); "OICI" passes the
// entries on to every file made inside, so a file is private from the moment it exists.
func privateACL() (*windows.SECURITY_DESCRIPTOR, error) {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return nil, err
	}
	return windows.SecurityDescriptorFromString(
		"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;" + user.User.Sid.String() + ")")
}

func protect(path string) error {
	descriptor, err := privateACL()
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
	return protect(dir)
}

// writePrivate writes the file inside the private folder, then sets the private list on the file itself too.
func writePrivate(path string, data []byte) error {
	if err := config.WriteAtomic(path, data, 0o600); err != nil {
		return err
	}
	return protect(path)
}
