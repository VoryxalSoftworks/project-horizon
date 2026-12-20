package identity

import (
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

func selfSigned(t *testing.T) (*Identity, string) {
	t.Helper()
	key, err := NewKey()
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{SerialNumber: big.NewInt(7), Subject: pkix.Name{CommonName: "a"},
		NotBefore: time.Now(), NotAfter: time.Now().Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	chain := string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}))
	id, err := New(key, chain)
	if err != nil {
		t.Fatal(err)
	}
	return id, chain
}

func TestACertificateForAnotherKeyIsRefused(t *testing.T) {
	_, chain := selfSigned(t)
	other, _ := NewKey()
	if _, err := New(other, chain); err == nil {
		t.Fatal("a certificate for another key was paired with this one")
	}
}

func TestTheIdentityRoundTripsAndOnlyItsOwnerReadsIt(t *testing.T) {
	id, _ := selfSigned(t)
	dir := filepath.Join(t.TempDir(), "agent")
	if err := PrepareDir(dir); err != nil {
		t.Fatal(err)
	}
	if err := id.Save(dir); err != nil {
		t.Fatal(err)
	}
	loaded, err := Load(dir)
	if err != nil || loaded.Fingerprint() != id.Fingerprint() || !loaded.Key.Equal(id.Key) {
		t.Fatalf("load: %v", err)
	}
	if runtime.GOOS != "windows" {
		for path, want := range map[string]os.FileMode{dir: 0o700, filepath.Join(dir, File): 0o600} {
			info, err := os.Stat(path)
			if err != nil || info.Mode().Perm() != want {
				t.Errorf("%s: mode %v, want %v", path, info.Mode().Perm(), want)
			}
		}
	}
}

func TestTheRequestIsSignedByItsKey(t *testing.T) {
	key, _ := NewKey()
	csrPEM, err := Request(key)
	if err != nil {
		t.Fatal(err)
	}
	block, _ := pem.Decode([]byte(csrPEM))
	csr, err := x509.ParseCertificateRequest(block.Bytes)
	if err != nil || csr.CheckSignature() != nil {
		t.Fatalf("csr: %v", err)
	}
}
