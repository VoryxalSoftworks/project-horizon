//go:build windows

package identity

import (
	"os"
	"os/exec"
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
	for dir, sid := range map[string]string{config.DefaultDir(): service.String(), t.TempDir(): user.User.Sid.String()} {
		got, err := privateACL(dir)
		if err != nil {
			t.Fatal(err)
		}
		// Through a descriptor too, since Windows prints some accounts by a short name.
		want, err := windows.SecurityDescriptorFromString("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;" + sid + ")")
		if err != nil {
			t.Fatal(err)
		}
		if got.String() != want.String() {
			t.Errorf("%s: %s, not %s", dir, got, want)
		}
	}
}

func TestALinkInPlaceOfTheFolderIsRefused(t *testing.T) {
	target, link := t.TempDir(), filepath.Join(t.TempDir(), "agent")
	if out, err := exec.Command("cmd", "/c", "mklink", "/J", link, target).CombinedOutput(); err != nil { //nolint:gosec // G204: the test's own folders
		t.Fatalf("%v: %s", err, out)
	}
	if root, err := OpenDir(link); err == nil {
		_ = root.Close()
		t.Error("the link was opened")
	}
	if Become(link) == nil {
		t.Error("a command would work through the link")
	}
	if err := Become(target); err != nil {
		t.Error(err)
	}
}

func TestAnAdministratorsFolderBelongsToTheGroup(t *testing.T) {
	token := windows.GetCurrentProcessToken()
	user, err := token.GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	want := user.User.Sid.String()
	if token.IsElevated() {
		want = "S-1-5-32-544"
	}
	dir := filepath.Join(t.TempDir(), "data")
	for range 2 { // made, and found there
		if err := PrepareDir(dir); err != nil {
			t.Fatal(err)
		}
		descriptor, err := windows.GetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
		if err != nil {
			t.Fatal(err)
		}
		if owner, _, err := descriptor.Owner(); err != nil || owner.String() != want {
			t.Fatalf("the owner is %v, not %s (%v)", owner, want, err)
		}
	}
	file := filepath.Join(t.TempDir(), "file")
	if err := os.WriteFile(file, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if PrepareDir(file) == nil {
		t.Fatal("a file was taken for the folder")
	}
}
