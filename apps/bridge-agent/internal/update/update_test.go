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
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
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

func TestABinaryIsReplacedOnlyWhenItsChecksumMatches(t *testing.T) {
	good := []byte("new agent")
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write(good) }))
	defer server.Close()
	exe := filepath.Join(t.TempDir(), "horizon-agent")
	if err := os.WriteFile(exe, []byte("old agent"), 0o700); err != nil { // #nosec G306 -- a binary, which must be executable
		t.Fatal(err)
	}
	sum := sha256.Sum256(good)
	bad := &Release{Version: "1.3.0", File: File{URL: server.URL, SHA256: hex.EncodeToString(make([]byte, 32))}}
	if err := Apply(context.Background(), server.Client(), bad, exe); err == nil {
		t.Fatal("a binary with the wrong checksum was applied")
	}
	if data, _ := os.ReadFile(exe); string(data) != "old agent" { // #nosec G304 -- the test's own file
		t.Fatal("a failed update changed the running binary")
	}
	ok := &Release{Version: "1.3.0", File: File{URL: server.URL, SHA256: hex.EncodeToString(sum[:])}}
	if err := Apply(context.Background(), server.Client(), ok, exe); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(exe); string(data) != "new agent" { // #nosec G304 -- the test's own file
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
