// The agent connects outbound only (ADR-0012): nothing it ships may open a listening socket.
package bridgeagent

import (
	"io/fs"
	"os"
	"strings"
	"testing"
)

var listening = []string{"net.Listen", "ListenAndServe", "ListenPacket", "ListenTCP", "ListenUDP", "net/http/httptest", "internal/fakegateway"}

func TestTheShippedCodeNeverListens(t *testing.T) {
	module, err := os.OpenRoot(".")
	if err != nil {
		t.Fatal(err)
	}
	defer module.Close()
	sources := module.FS() // slashes on every platform, and no link leads out of it
	for _, dir := range []string{"cmd", "internal"} {
		err := fs.WalkDir(sources, dir, func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
				return err
			}
			if strings.HasPrefix(path, "internal/fakegateway/") {
				return nil // a test stand-in for the gateway, imported by tests only
			}
			source, err := fs.ReadFile(sources, path)
			if err != nil {
				return err
			}
			for _, call := range listening {
				if strings.Contains(string(source), call) {
					t.Errorf("%s uses %s: the agent never listens", path, call)
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
}
