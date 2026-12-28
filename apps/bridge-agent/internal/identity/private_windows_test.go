//go:build windows

package identity

import (
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/sys/windows"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

func TestOnWindowsNoOtherUserMayReadTheIdentity(t *testing.T) {
	id, _ := selfSigned(t)
	dir := filepath.Join(t.TempDir(), "agent")
	if err := PrepareDir(dir); err != nil {
		t.Fatal(err)
	}
	if err := id.Save(dir); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{dir, filepath.Join(dir, File)} {
		descriptor, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
		if err != nil {
			t.Fatal(err)
		}
		acl := descriptor.String()
		for _, everyone := range []string{";;;BU)", ";;;WD)", ";;;AU)", ";;;IU)"} {
			if strings.Contains(acl, everyone) {
				t.Errorf("%s grants %s: %s", path, everyone, acl)
			}
		}
		if !strings.HasPrefix(acl, "D:P") {
			t.Errorf("%s inherits its parent's entries: %s", path, acl)
		}
	}
}

func TestTheServiceMayReadWhatAnAdministratorWrote(t *testing.T) {
	installed := serviceAccount
	t.Cleanup(func() { serviceAccount = installed })
	serviceAccount = `NT SERVICE\TrustedInstaller` // a service that every Windows has stands in for the agent's
	service, _, _, err := windows.LookupSID("", serviceAccount)
	if err != nil {
		t.Fatal(err)
	}
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	list := func(dir string) string {
		descriptor, err := privateACL(dir)
		if err != nil {
			t.Fatal(err)
		}
		return descriptor.String()
	}
	if acl := list(config.DefaultDir()); !strings.Contains(acl, service.String()) || strings.Contains(acl, user.User.Sid.String()) {
		t.Errorf("the service's folder is not the service's alone: %s", acl)
	}
	if acl := list(t.TempDir()); strings.Contains(acl, service.String()) || !strings.Contains(acl, user.User.Sid.String()) {
		t.Errorf("another folder is not of the account that runs the command: %s", acl)
	}
}
