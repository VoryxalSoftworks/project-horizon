// The packages on a real machine: install, enrol, update, upgrade, revoke and uninstall. It changes the machine that it runs
// on, so it runs only where HORIZON_AGENT_TEST_PACKAGES names a folder with two releases, 1.0.0 and 1.1.0: in the jobs
// `agent-linux` and `agent-windows` of `ci`, and with packaging/test-linux.sh in throwaway containers.
package packaging

import (
	"encoding/json"
	"encoding/pem"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/fakegateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
)

// channel is where the test's releases say their files are.
const channel = "127.0.0.1:18443"

func command(t *testing.T, name string, args ...string) string {
	t.Helper()
	out, err := exec.Command(name, args...).CombinedOutput() //nolint:gosec // G204: the test's own commands
	if err != nil {
		t.Fatalf("%s %s: %v\n%s", name, strings.Join(args, " "), err, out)
	}
	return strings.TrimSpace(string(out))
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(90 * time.Second); !ok(); time.Sleep(250 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("not within 90 seconds: %s\n%s", what, logs())
		}
	}
}

func exists(path string) bool {
	_, err := os.Lstat(path)
	return err == nil
}

func TestTheInstalledAgent(t *testing.T) {
	releases := os.Getenv("HORIZON_AGENT_TEST_PACKAGES")
	if releases == "" {
		t.Skip("HORIZON_AGENT_TEST_PACKAGES is not set: this test installs the packages")
	}
	first, second := filepath.Join(releases, "1.0.0"), filepath.Join(releases, "1.1.0")
	gateway := fakegateway.Start(t)
	listener, err := net.Listen("tcp", channel)
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewUnstartedServer(http.FileServer(http.Dir(second)))
	_ = server.Listener.Close()
	server.Listener = listener
	server.StartTLS()
	defer server.Close()
	bundle := trust(t, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}))

	// What an administrator wrote with the plain binary, before the installation, becomes the service's.
	const early = "sources.json"
	if err := identity.PrepareDir(config.DefaultDir()); err != nil {
		t.Fatal(err)
	}
	if err := identity.WritePrivate(filepath.Join(config.DefaultDir(), early), []byte("{}")); err != nil {
		t.Fatal(err)
	}
	install(t, first)
	checkReadable(t, early)
	if err := os.Remove(filepath.Join(config.DefaultDir(), early)); err != nil {
		t.Fatal(err)
	}
	eventually(t, "the service waits for the enrolment", running)
	checkInstalled(t)

	t.Setenv("HORIZON_AGENT_CODE", gateway.Code)
	command(t, binary, "enrol", "--gateway", gateway.Server.URL, "--ca-bundle", bundle)
	eventually(t, "a heartbeat after the enrolment", func() bool { return gateway.Said("1.0.0") > 0 })
	checkReadable(t, config.File, "identity.pem")

	stop(t)
	if running() {
		t.Fatal("the service still runs after a stop")
	}
	before := gateway.Said("1.0.0")
	start(t)
	eventually(t, "a heartbeat after a new start", func() bool { return gateway.Said("1.0.0") > before })

	// An update: the updater takes the signed release, and the service goes on with it.
	setManifest(t, "https://"+channel+"/agent-manifest.json")
	lookForUpdate(t)
	eventually(t, "a heartbeat of the new version", func() bool { return gateway.Said("1.1.0") > 0 })
	if got := command(t, binary, "version"); got != "1.1.0" {
		t.Fatalf("the binary is version %s", got)
	}
	eventually(t, "the updater is ready for the next one", updaterReady)

	// The package of a newer version, over the installed one: the enrolment stays.
	before = gateway.Said("1.1.0")
	install(t, second)
	eventually(t, "a heartbeat after the upgrade", func() bool { return gateway.Said("1.1.0") > before })
	checkInstalled(t)
	checkReadable(t, config.File, "identity.pem")

	if out, err := exec.Command(binary, "remove-data", "--yes").CombinedOutput(); err == nil { //nolint:gosec // G204: the installed agent
		t.Fatalf("the data went while the service runs: %s", out)
	}

	// A revoked agent stops, and nothing starts it again.
	gateway.Revoke()
	stop(t)
	startRevoked(t)
	eventually(t, "a revoked agent stops", func() bool { return !running() })
	time.Sleep(15 * time.Second) // longer than the wait before a new start
	if running() {
		t.Fatal("a revoked agent was started again")
	}

	uninstall(t, second, false)
	checkUninstalled(t)
	if !exists(filepath.Join(config.DefaultDir(), "identity.pem")) {
		t.Fatal("the data went with the package, and nobody asked for it")
	}
	install(t, second)
	checkInstalled(t)
	uninstall(t, second, true)
	checkUninstalled(t)
	if exists(config.DefaultDir()) {
		t.Fatal("the data stayed, and its removal was asked for")
	}
}

// setManifest points the installed agent at the test's release channel, as an administrator would.
func setManifest(t *testing.T, url string) {
	t.Helper()
	path := filepath.Join(config.DefaultDir(), config.File)
	data, err := os.ReadFile(path) //nolint:gosec // G304: the agent's settings
	if err != nil {
		t.Fatal(err)
	}
	var settings config.Config
	if err := json.Unmarshal(data, &settings); err != nil {
		t.Fatal(err)
	}
	settings.Update.ManifestURL = url
	if data, err = json.Marshal(settings); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0o600); err != nil { // in place: its owner and its access list stay
		t.Fatal(err)
	}
}
