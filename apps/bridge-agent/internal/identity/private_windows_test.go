//go:build windows

package identity

import (
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/sys/windows"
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
