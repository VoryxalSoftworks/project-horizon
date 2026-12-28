package identity

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

// Needs root: the job `agent-linux` of `ci` runs it so. The switch is for good, so a second process makes it.
func TestRootBecomesTheOwnerOfTheFolder(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Skip("not root")
	}
	if dir := os.Getenv("HORIZON_AGENT_TEST_BECOME"); dir != "" {
		if err := Become(dir); err != nil {
			t.Fatal(err)
		}
		if err := WritePrivate(filepath.Join(dir, "written"), nil); err != nil {
			t.Fatal(err)
		}
		if _, err := os.ReadFile("/etc/shadow"); os.Getuid() != 4321 || os.Getgid() != 4321 || err == nil {
			t.Fatalf("still root: %d, %d, %v", os.Getuid(), os.Getgid(), err)
		}
		return
	}
	parent, err := os.MkdirTemp("/tmp", "become") // t.TempDir's parent is closed to other users
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(parent)
	dir := filepath.Join(parent, "agent")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(parent, 0o755); err != nil { //nolint:gosec // G302: the other user passes through it
		t.Fatal(err)
	}
	if err := os.Chown(dir, 4321, 4321); err != nil {
		t.Fatal(err)
	}
	again := exec.Command(os.Args[0], "-test.run=^"+t.Name()+"$") //nolint:gosec // G204, G702: this test's own binary
	again.Env = append(os.Environ(), "HORIZON_AGENT_TEST_BECOME="+dir)
	if out, err := again.CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
}
