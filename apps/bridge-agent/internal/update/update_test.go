package update

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

func signed(t *testing.T, key *ecdsa.PrivateKey, m Manifest) ([]byte, []byte) {
	t.Helper()
	data, _ := json.Marshal(m)
	digest := sha256.Sum256(data)
	sig, err := ecdsa.SignASN1(rand.Reader, key, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return data, []byte(base64.StdEncoding.EncodeToString(sig) + "\n")
}

func newKey(t *testing.T) *ecdsa.PrivateKey {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return key
}

var release = Manifest{Version: "1.3.0", Files: map[string]File{
	"linux-amd64": {URL: "https://example.test/agent", SHA256: hex.EncodeToString(make([]byte, 32))},
}}

func TestOnlyTheReleaseKeysSignatureIsAccepted(t *testing.T) {
	key, other := newKey(t), newKey(t)
	data, sig := signed(t, key, release)
	if _, err := Verify(&key.PublicKey, data, sig); err != nil {
		t.Fatal(err)
	}
	if _, err := Verify(&other.PublicKey, data, sig); err == nil {
		t.Fatal("another key's signature was accepted")
	}
	tampered := append([]byte{}, data...)
	tampered[len(tampered)-3] ^= 1
	if _, err := Verify(&key.PublicKey, tampered, sig); err == nil {
		t.Fatal("a changed manifest was accepted")
	}
}

func TestTheBuiltInKeyIsCosignsPEM(t *testing.T) {
	key := newKey(t)
	der, _ := x509.MarshalPKIXPublicKey(&key.PublicKey)
	ReleaseKey = base64.StdEncoding.EncodeToString(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der}))
	defer func() { ReleaseKey = "" }()
	parsed, err := PublicKey()
	if err != nil || !parsed.Equal(&key.PublicKey) {
		t.Fatalf("read the built-in key: %v", err)
	}
	ReleaseKey = ""
	if _, err := PublicKey(); err == nil {
		t.Fatal("a build without a key claims to update itself")
	}
}

func TestTheCustomerDecidesWhenAndToWhat(t *testing.T) {
	night := time.Date(2026, 12, 20, 3, 0, 0, 0, time.Local)
	noon := time.Date(2026, 12, 20, 12, 0, 0, 0, time.Local)
	cases := []struct {
		name     string
		current  string
		settings config.Update
		now      time.Time
		want     bool
	}{
		{"newer, no window", "1.2.9", config.Update{}, noon, true},
		{"same version", "1.3.0", config.Update{}, noon, false},
		{"older release", "1.4.0", config.Update{}, noon, false},
		{"in the window", "1.2.0", config.Update{Window: "02:00-05:00"}, night, true},
		{"outside the window", "1.2.0", config.Update{Window: "02:00-05:00"}, noon, false},
		{"window past midnight", "1.2.0", config.Update{Window: "22:00-04:00"}, night, true},
		{"pinned elsewhere", "1.2.0", config.Update{Pin: "1.2.0"}, noon, false},
		{"pinned to it", "1.4.0", config.Update{Pin: "1.3.0"}, noon, true},
		{"disabled", "1.2.0", config.Update{Disabled: true}, noon, false},
		{"development build", "dev", config.Update{}, noon, false},
	}
	for _, c := range cases {
		got, err := Choose(&release, c.current, c.settings, c.now, "linux-amd64")
		if err != nil || (got != nil) != c.want {
			t.Errorf("%s: got %v, %v", c.name, got, err)
		}
	}
	if _, err := Choose(&release, "1.0.0", config.Update{}, noon, "windows-arm64"); err == nil {
		t.Error("a release without this platform's binary went unnoticed")
	}
}

func starts(context.Context, string, string) error { return nil }

func TestABinaryIsReplacedOnlyWhenItsChecksumMatches(t *testing.T) {
	good := []byte("new agent")
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write(good) }))
	defer server.Close()
	exe := filepath.Join(t.TempDir(), "horizon-agent")
	if err := os.WriteFile(exe, []byte("old agent"), 0o600); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(good)
	bad := &Release{Version: "1.3.0", File: File{URL: server.URL, SHA256: hex.EncodeToString(make([]byte, 32))}}
	if err := Apply(context.Background(), server.Client(), bad, exe, starts); err == nil {
		t.Fatal("a binary with the wrong checksum was applied")
	}
	if data, _ := os.ReadFile(exe); string(data) != "old agent" { //nolint:gosec // G304: in the test's own folder
		t.Fatal("a failed update changed the running binary")
	}
	broken := func(context.Context, string, string) error { return errors.New("it does not start") }
	ok := &Release{Version: "1.3.0", File: File{URL: server.URL, SHA256: hex.EncodeToString(sum[:])}}
	if err := Apply(context.Background(), server.Client(), ok, exe, broken); err == nil {
		t.Fatal("a binary that does not start was applied")
	}
	if data, _ := os.ReadFile(exe); string(data) != "old agent" { //nolint:gosec // G304: in the test's own folder
		t.Fatal("a binary that does not start replaced the running one")
	}
	if err := Apply(context.Background(), server.Client(), ok, exe, starts); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(exe); string(data) != "new agent" { //nolint:gosec // G304: in the test's own folder
		t.Fatal("the new binary is not in place")
	}
	Clean(exe)
	if _, err := os.Stat(exe + ".old"); !os.IsNotExist(err) {
		t.Fatal("the old binary was not cleaned up")
	}
}

func TestFetchVerifiesWhatItReads(t *testing.T) {
	key := newKey(t)
	data, sig := signed(t, key, release)
	mux := http.NewServeMux()
	mux.HandleFunc("/m.json", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write(data) })
	mux.HandleFunc("/m.json.sig", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write(sig) })
	server := httptest.NewServer(mux)
	defer server.Close()
	m, err := Fetch(context.Background(), server.Client(), server.URL+"/m.json", &key.PublicKey)
	if err != nil || m.Version != "1.3.0" {
		t.Fatalf("fetch: %v", err)
	}
	if _, err := Fetch(context.Background(), server.Client(), server.URL+"/m.json", &newKey(t).PublicKey); err == nil {
		t.Fatal("fetch accepted another key's manifest")
	}
}

func TestTheUpdaterNeverGoesBack(t *testing.T) {
	key := newKey(t)
	der, err := x509.MarshalPKIXPublicKey(&key.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	built := ReleaseKey
	t.Cleanup(func() { ReleaseKey = built })
	ReleaseKey = base64.StdEncoding.EncodeToString(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der}))
	data, sig := signed(t, key, Manifest{Version: "1.3.0", Files: map[string]File{
		Platform(): {URL: "https://127.0.0.1:1/agent", SHA256: strings.Repeat("0", 64)},
	}})
	asked := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked++
		if strings.HasSuffix(r.URL.Path, ".sig") {
			data := sig
			_, _ = w.Write(data)
			return
		}
		_, _ = w.Write(data)
	}))
	defer server.Close()
	noon := time.Date(2026, 1, 1, 12, 0, 0, 0, time.Local)
	upgrade := func(current string, settings config.Update) (string, error) {
		settings.ManifestURL = server.URL + "/m.json"
		return Upgrade(context.Background(), server.Client(), settings, current, filepath.Join(t.TempDir(), "agent"), noon)
	}
	for name, settings := range map[string]config.Update{"by itself": {}, "for a pin": {Pin: "1.3.0"}} {
		if next, err := upgrade("1.4.0", settings); next != "" || err != nil {
			t.Errorf("it went back %s: %q, %v", name, next, err)
		}
	}
	if _, err := upgrade("1.2.0", config.Update{}); err == nil {
		t.Error("a newer release was not tried") // its address answers nothing
	}
	asked = 0
	for _, settings := range []config.Update{{Disabled: true}, {Window: "02:00-05:00"}} {
		if next, err := upgrade("1.2.0", settings); next != "" || err != nil || asked != 0 {
			t.Errorf("%+v: %q, %v, asked %d times", settings, next, err, asked)
		}
	}
}
