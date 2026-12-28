package packaging

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/sys/windows"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

const (
	folder = `C:\Program Files\Horizon Agent`
	binary = folder + `\horizon-agent.exe`
)

func powershell(script string) (string, error) {
	out, err := exec.Command("powershell", "-NoProfile", "-NonInteractive", "-Command", //nolint:gosec // G204: the test's own scripts
		"$ErrorActionPreference = 'Stop'; "+script).CombinedOutput()
	return strings.TrimSpace(string(out)), err
}

func state(service string) string {
	out, err := powershell("(Get-Service " + service + ").Status")
	if err != nil {
		return "none"
	}
	return out
}

func logs() string {
	out, _ := powershell("Get-WinEvent -LogName Application -MaxEvents 200 | Where-Object ProviderName -in 'HorizonAgent','MsiInstaller' | " +
		"Select-Object -First 40 | ForEach-Object { $_.TimeCreated.ToString('s') + ' ' + $_.ProviderName + ': ' + " +
		// A rollback takes the event source away, and with it the message: the text is still in the event.
		"$(if ($_.Message) { $_.Message } else { $_.Properties.Value -join ' ' }) }")
	return out
}

// trust adds the certificate of the test's servers to the machine's roots: the updater reads those.
func trust(t *testing.T, certificate []byte) string {
	t.Helper()
	bundle := filepath.Join(os.Getenv("PUBLIC"), "horizon-agent-test-ca.crt")
	if err := os.WriteFile(bundle, certificate, 0o644); err != nil { //nolint:gosec // G306: the service reads it
		t.Fatal(err)
	}
	command(t, "certutil", "-addstore", "Root", bundle)
	return bundle
}

func msiexec(t *testing.T, args ...string) {
	t.Helper()
	log := filepath.Join(t.TempDir(), "msi.log")
	out, err := exec.Command("msiexec", append(args, "/qn", "/norestart", "/l*v", log)...).CombinedOutput() //nolint:gosec // G204: as above
	if err != nil {
		// What was done before the step that failed, and the reasons that the agent and Windows gave.
		text, _ := powershell("Select-String -Path '" + log + "' -Pattern 'Return value 3|actual error|Error [0-9]{4}\\.' -Context 6,2 | " +
			"Select-Object -First 1 | Out-String -Width 300")
		t.Fatalf("msiexec %v: %v %s\n%s\n%s", args, err, out, text, logs())
	}
}

func msi(release string) string {
	return filepath.Join(release, fmt.Sprintf("horizon-agent-%s-x64.msi", filepath.Base(release)))
}

func install(t *testing.T, release string) { t.Helper(); msiexec(t, "/i", msi(release)) }

func uninstall(t *testing.T, release string, data bool) {
	t.Helper()
	args := []string{"/x", msi(release)}
	if data {
		args = append(args, "DELETEDATA=1")
	}
	msiexec(t, args...)
}

func running() bool      { return state(config.ServiceName) == "Running" }
func updaterReady() bool { return state(config.UpdaterName) == "Running" }

func stop(t *testing.T) {
	t.Helper()
	do(t, "Stop-Service "+config.ServiceName+" -WarningAction SilentlyContinue")
}

func start(t *testing.T) { t.Helper(); do(t, "Start-Service "+config.ServiceName) }

// lookForUpdate starts the updater again: it looks when it starts, and then every 15 minutes.
func lookForUpdate(t *testing.T) { t.Helper(); do(t, "Restart-Service "+config.UpdaterName) }

func do(t *testing.T, script string) string {
	t.Helper()
	out, err := powershell(script)
	if err != nil {
		t.Fatalf("%s: %v\n%s\n%s", script, err, out, logs())
	}
	return out
}

func checkInstalled(t *testing.T) {
	t.Helper()
	for service, account := range map[string]string{config.ServiceName: `NT SERVICE\HorizonAgent`, config.UpdaterName: "LocalSystem"} {
		got := do(t, "$s = Get-CimInstance Win32_Service -Filter \"Name='"+service+"'\"; $s.StartMode + ' ' + $s.StartName + ' ' + $s.PathName")
		if !strings.HasPrefix(got, "Auto "+account+` "`+binary+`" `) {
			t.Errorf("%s: %s", service, got)
		}
	}
	sid, _, _, err := windows.LookupSID("", `NT SERVICE\`+config.ServiceName)
	if err != nil {
		t.Fatal(err)
	}
	data, err := windows.GetNamedSecurityInfo(config.DefaultDir(), windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	// Administrators own it; they, SYSTEM and the service have it, and nobody else.
	want := "O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;" + sid.String() + ")"
	if got := strings.Replace(data.String(), "D:PAI(", "D:P(", 1); got != want { // AI: Windows computed the inheritance
		t.Errorf("the data folder's access list is %s, not %s", got, want)
	}
	// Users, whom the service's account belongs to, may read and run the binary: 0x1200a9. No other entry names it.
	program, err := windows.GetNamedSecurityInfo(binary, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	if list := program.String(); !strings.Contains(list, ";0x1200a9;;;BU)") || strings.Contains(list, sid.String()) {
		t.Errorf("the service may replace the binary that administrators run: %s", list)
	}
}

// startRevoked starts a service that ends at once: Start-Service would call that a failure.
func startRevoked(t *testing.T) { t.Helper(); command(t, "sc.exe", "start", config.ServiceName) }

func checkReadable(t *testing.T, names ...string) {
	t.Helper()
	sid, _, _, err := windows.LookupSID("", `NT SERVICE\`+config.ServiceName)
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range names {
		descriptor, err := windows.GetNamedSecurityInfo(filepath.Join(config.DefaultDir(), name), windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
		if err != nil {
			t.Fatal(err)
		}
		if list := descriptor.String(); !strings.Contains(list, sid.String()) || strings.Contains(list, ";;;BU)") {
			t.Errorf("%s: %s", name, list)
		}
	}
}

func checkUninstalled(t *testing.T) {
	t.Helper()
	if exists(folder) {
		t.Error("the program's folder stayed")
	}
	for _, service := range []string{config.ServiceName, config.UpdaterName} {
		if state(service) != "none" {
			t.Errorf("the service %s stayed", service)
		}
	}
}
