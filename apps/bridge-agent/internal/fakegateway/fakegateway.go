// Package fakegateway is an in-process stand-in for the ingestion gateway, for tests: TLS, a test agent CA,
// enrolment with one code, rotation, heartbeats and uploads (uploads.go), checked the way the real gateway does. Never in a release.
package fakegateway

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// The tenant and the agent that its certificates name.
const (
	TenantID = "11111111-1111-4111-8111-111111111111"
	AgentID  = "22222222-2222-4222-8222-222222222222"
)

// Gateway is a running fake gateway.
type Gateway struct {
	Server   *httptest.Server
	CABundle string // PEM file of the server's certificate, for the agent's CA bundle
	Code     string // the one code that enrols
	Lifetime time.Duration

	caKey  *ecdsa.PrivateKey
	caCert *x509.Certificate

	mu         sync.Mutex
	current    string // fingerprint the agent may use
	next       string
	Heartbeats []string // fingerprints seen
	Versions   []string
	Revoked    bool
	Names      string // when set, what its certificates name in place of TenantID:AgentID
	Plan       []byte // the answer of GET /agent/v1/plan; nil: nothing was approved
	Known      string // the last `known` that was asked with
	Jobs       []any  // the reports that the heartbeats brought
	Uploads    Uploads
}

// Start runs a fake gateway until the test ends.
func Start(t *testing.T) *Gateway {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "test agent CA"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(365 * 24 * time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	caCert, _ := x509.ParseCertificate(der)
	g := &Gateway{Code: TenantID + "." + strings.Repeat("a", 32), Lifetime: 30 * 24 * time.Hour, caKey: key, caCert: caCert}
	pool := x509.NewCertPool()
	pool.AddCert(caCert)
	g.Server = httptest.NewUnstartedServer(http.HandlerFunc(g.serve))
	g.Server.TLS = &tls.Config{ClientAuth: tls.VerifyClientCertIfGiven, ClientCAs: pool, MinVersion: tls.VersionTLS12}
	g.Server.StartTLS()
	t.Cleanup(g.Server.Close)
	g.Uploads.start(t)
	g.CABundle = filepath.Join(t.TempDir(), "gateway-ca.crt")
	block := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: g.Server.Certificate().Raw})
	if err := os.WriteFile(g.CABundle, block, 0o600); err != nil {
		t.Fatal(err)
	}
	return g
}

// Current is the fingerprint the fake accepts as the agent's.
func (g *Gateway) Current() string {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.current
}

// Said counts the heartbeats that named this version.
func (g *Gateway) Said(version string) int {
	g.mu.Lock()
	defer g.mu.Unlock()
	count := 0
	for _, v := range g.Versions {
		if v == version {
			count++
		}
	}
	return count
}

// Revoke makes the gateway refuse the agent from now on.
func (g *Gateway) Revoke() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.Revoked = true
}

func (g *Gateway) serve(w http.ResponseWriter, r *http.Request) {
	var fields map[string]any
	_ = json.NewDecoder(r.Body).Decode(&fields)
	body := map[string]string{}
	for name, value := range fields {
		if s, ok := value.(string); ok {
			body[name] = s
		}
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if r.URL.Path == "/agent/v1/enrol" {
		if body["code"] != g.Code || g.current != "" {
			refuse(w)
			return
		}
		g.current = g.sign(w, body["csr"])
		return
	}
	if r.TLS == nil || len(r.TLS.PeerCertificates) == 0 || g.Revoked {
		refuse(w)
		return
	}
	sum := sha256.Sum256(r.TLS.PeerCertificates[0].Raw)
	seen := hex.EncodeToString(sum[:])
	switch {
	case seen == g.current:
	case seen == g.next && g.next != "":
		g.current, g.next = g.next, ""
	default:
		refuse(w)
		return
	}
	switch r.URL.Path {
	case "/agent/v1/certificate":
		g.next = g.sign(w, body["csr"])
	case "/agent/v1/plan":
		g.Known = r.URL.Query().Get("known")
		w.Header().Set("Content-Type", "application/json")
		if g.Plan == nil {
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"code":"agent_plan_not_found"}`))
			return
		}
		_, _ = w.Write(g.Plan)
	case "/agent/v1/heartbeat":
		g.Heartbeats = append(g.Heartbeats, seen)
		g.Versions = append(g.Versions, body["version"])
		if jobs, ok := fields["jobs"].([]any); ok {
			g.Jobs = append(g.Jobs, jobs...)
		}
		w.WriteHeader(http.StatusNoContent)
	default:
		g.Uploads.serve(w, r, fields)
	}
}

func (g *Gateway) sign(w http.ResponseWriter, csrPEM string) string {
	block, _ := pem.Decode([]byte(csrPEM))
	if block == nil {
		http.Error(w, `{"code":"invalid_csr"}`, http.StatusUnprocessableEntity)
		return ""
	}
	csr, err := x509.ParseCertificateRequest(block.Bytes)
	if err != nil || csr.CheckSignature() != nil {
		http.Error(w, `{"code":"invalid_csr"}`, http.StatusUnprocessableEntity)
		return ""
	}
	names := TenantID + ":" + AgentID
	if g.Names != "" {
		names = g.Names
	}
	serial, _ := rand.Int(rand.Reader, big.NewInt(1<<62))
	template := &x509.Certificate{
		SerialNumber: serial, Subject: pkix.Name{CommonName: "agent"},
		NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(g.Lifetime),
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}, KeyUsage: x509.KeyUsageDigitalSignature,
		URIs: []*url.URL{{Scheme: "urn", Opaque: "horizon:agent:" + names}},
	}
	der, err := x509.CreateCertificate(rand.Reader, template, g.caCert, csr.PublicKey, g.caKey)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return ""
	}
	chain := string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})) +
		string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: g.caCert.Raw}))
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusCreated)
	_ = json.NewEncoder(w).Encode(map[string]any{"certificate": chain, "expires_at": template.NotAfter})
	sum := sha256.Sum256(der)
	return hex.EncodeToString(sum[:])
}

func refuse(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/problem+json")
	w.WriteHeader(http.StatusUnauthorized)
	_, _ = w.Write([]byte(`{"code":"agent_refused","detail":"not recognised"}`))
}
