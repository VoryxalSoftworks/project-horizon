//go:build !windows

package packaging

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

const (
	binary  = "/usr/bin/horizon-agent"
	folder  = "/usr/libexec/horizon-agent"
	service = "horizon-agent.service"
	timer   = "horizon-agent-update.timer"
)

func debian() bool { return exists("/usr/bin/dpkg") }

func quiet(name string, args ...string) bool {
	return exec.Command(name, args...).Run() == nil //nolint:gosec // G204: the test's own commands
}

func logs() string {
	out, _ := exec.Command("journalctl", "--no-pager", "-n", "60", "-u", "horizon-agent*").CombinedOutput()
	return string(out)
}

// trust puts the certificate of the test's servers where both units read it.
func trust(t *testing.T, certificate []byte) string {
	t.Helper()
	const bundle = "/etc/horizon-agent/ca.crt"
	if err := os.MkdirAll(filepath.Dir(bundle), 0o755); err != nil { //nolint:gosec // G301: the service reads it
		t.Fatal(err)
	}
	for path, data := range map[string][]byte{bundle: certificate, "/etc/horizon-agent/environment": []byte("SSL_CERT_FILE=" + bundle + "\n")} {
		if err := os.WriteFile(path, data, 0o644); err != nil { //nolint:gosec // G306: the service reads it
			t.Fatal(err)
		}
	}
	return bundle
}

func install(t *testing.T, release string) {
	t.Helper()
	version := filepath.Base(release)
	if debian() {
		command(t, "dpkg", "--install", filepath.Join(release, fmt.Sprintf("horizon-agent_%s_%s.deb", version, runtime.GOARCH)))
		return
	}
	arch := map[string]string{"amd64": "x86_64", "arm64": "aarch64"}[runtime.GOARCH]
	command(t, "rpm", "--upgrade", filepath.Join(release, fmt.Sprintf("horizon-agent-%s-1.%s.rpm", version, arch)))
}

func uninstall(t *testing.T, _ string, data bool) {
	t.Helper()
	switch {
	case debian() && data:
		command(t, "dpkg", "--purge", "horizon-agent")
	case debian():
		command(t, "dpkg", "--remove", "horizon-agent")
	default:
		if data {
			command(t, binary, "remove-data", "--yes")
		}
		command(t, "rpm", "--erase", "horizon-agent")
	}
}

func running() bool      { return quiet("systemctl", "is-active", "--quiet", service) }
func updaterReady() bool { return quiet("systemctl", "is-active", "--quiet", timer) }
func stop(t *testing.T)  { t.Helper(); command(t, "systemctl", "stop", service) }
func start(t *testing.T) { t.Helper(); command(t, "systemctl", "start", service) }
func lookForUpdate(t *testing.T) {
	t.Helper()
	command(t, "systemctl", "start", "horizon-agent-update.service")
}

func checkInstalled(t *testing.T) {
	t.Helper()
	command(t, "systemctl", "is-enabled", service, timer) // they start with the machine
	if user := command(t, "systemctl", "show", "--value", "--property=User", service); user != "horizon-agent" {
		t.Errorf("the service runs as %q", user)
	}
	if got := command(t, "stat", "-c", "%U %a", config.DefaultDir()); got != "horizon-agent 700" {
		t.Errorf("the data folder is %s", got)
	}
	as := func(user, script string) bool {
		return quiet("setpriv", "--reuid="+user, "--clear-groups", "sh", "-c", script)
	}
	if !as("horizon-agent", "ls "+config.DefaultDir()) || as("nobody", "ls "+config.DefaultDir()) {
		t.Error("the data folder is not the service's alone")
	}
	real := folder + "/horizon-agent"
	if as("horizon-agent", "test -w "+real) || as("horizon-agent", "touch "+folder+"/x") {
		t.Error("the service may replace the binary that administrators run")
	}
}

// startRevoked starts a service that ends at once.
func startRevoked(t *testing.T) { t.Helper(); start(t) }

func checkReadable(t *testing.T, _ ...string) {
	t.Helper()
	if other := command(t, "find", config.DefaultDir(), "!", "-user", "horizon-agent"); other != "" {
		t.Errorf("not the service's: %s", strings.ReplaceAll(other, "\n", ", "))
	}
}

func checkUninstalled(t *testing.T) {
	t.Helper()
	if exists(binary) || exists(folder) {
		t.Error("the binary stayed")
	}
	for _, unit := range []string{service, timer, "horizon-agent-update.service"} {
		if quiet("systemctl", "cat", unit) || quiet("systemctl", "is-active", "--quiet", unit) {
			t.Errorf("%s stayed", unit)
		}
	}
}
