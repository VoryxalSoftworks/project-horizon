// The agent connects outbound only (ADR-0012): nothing it ships may open a listening socket.
package bridgeagent

import (
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

var listening = []string{"net.Listen", "ListenAndServe", "ListenPacket", "ListenTCP", "ListenUDP", "net/http/httptest", "internal/fakegateway"}

func TestTheShippedCodeNeverListens(t *testing.T) {
	for _, root := range []string{"cmd", "internal"} {
		err := filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
				return err
			}
			if strings.Contains(filepath.ToSlash(path), "internal/fakegateway/") {
				return nil // a test stand-in for the gateway, imported by tests only
			}
			source, err := os.ReadFile(path) // #nosec G304 G122 -- the repository's own sources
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
