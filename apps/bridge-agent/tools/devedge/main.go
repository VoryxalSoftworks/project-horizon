// Command devedge is a local stand-in for the gateway's edge, for development only: it ends TLS, verifies the
// agent's client certificate against a throwaway agent CA, and forwards the request to a local gateway with the
// certificate in the header the real edge sets (03-integrations §3.3, ADR-0022). Every path but the enrolment
// path needs a verified certificate; any header of that name a client sends is replaced.
//
//	go run ./tools/devedge -dir <folder>    makes the throwaway agent CA and the edge's certificate in <folder>,
//	                                        then serves https://127.0.0.1:8443 in front of http://127.0.0.1:8001
//
// The folder gets agent-ca.crt and agent-ca.key (the gateway's HORIZON_GATEWAY_AGENT_CA and _KEY) and edge.crt
// (the agent's --ca-bundle). They are made for this run and are never committed.
package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"flag"
	"log"
	"math/big"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"time"
)

const enrolPath = "/agent/v1/enrol"

func main() {
	dir := flag.String("dir", "", "folder for the throwaway CA and the edge's certificate")
	listen := flag.String("listen", "127.0.0.1:8443", "address to serve TLS on")
	upstream := flag.String("upstream", "http://127.0.0.1:8001", "the local gateway")
	header := flag.String("header", "ssl-client-cert", "the header the gateway reads the certificate from")
	flag.Parse()
	if *dir == "" {
		log.Fatal("devedge needs -dir")
	}
	ca, caKey := mustCA(*dir)
	serverCert := mustServerCert(*dir)
	_ = caKey // written for the gateway; the edge only verifies
	target, err := url.Parse(*upstream)
	if err != nil {
		log.Fatal(err)
	}
	pool := x509.NewCertPool()
	pool.AddCert(ca)
	proxy := &httputil.ReverseProxy{Rewrite: func(r *httputil.ProxyRequest) {
		r.SetURL(target)
		r.Out.Header.Del(*header)
		if r.In.TLS != nil && len(r.In.TLS.VerifiedChains) > 0 {
			var chain []byte
			for _, c := range r.In.TLS.VerifiedChains[0] {
				chain = append(chain, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: c.Raw})...)
			}
			// Spaces as %20, as nginx `$ssl_client_escaped_cert` does; the gateway reads "+" as a plus.
			r.Out.Header.Set(*header, url.PathEscape(string(chain)))
		}
	}}
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != enrolPath && (r.TLS == nil || len(r.TLS.VerifiedChains) == 0) {
			http.Error(w, "a client certificate is required", http.StatusUnauthorized)
			return
		}
		proxy.ServeHTTP(w, r)
	})
	server := &http.Server{
		Addr:              *listen,
		Handler:           handler,
		ReadHeaderTimeout: 10 * time.Second,
		TLSConfig: &tls.Config{
			MinVersion:   tls.VersionTLS12,
			ClientAuth:   tls.VerifyClientCertIfGiven,
			ClientCAs:    pool,
			Certificates: []tls.Certificate{serverCert},
		},
	}
	log.Printf("devedge: https://%s -> %s", *listen, *upstream)
	log.Fatal(server.ListenAndServeTLS("", ""))
}

func write(path string, blockType string, der []byte) {
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: blockType, Bytes: der}), 0o600); err != nil {
		log.Fatal(err)
	}
}

func mustCA(dir string) (*x509.Certificate, *ecdsa.PrivateKey) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		log.Fatal(err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "Horizon local agent CA"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(90 * 24 * time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		log.Fatal(err)
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		log.Fatal(err)
	}
	write(filepath.Join(dir, "agent-ca.crt"), "CERTIFICATE", der)
	write(filepath.Join(dir, "agent-ca.key"), "PRIVATE KEY", keyDER)
	ca, _ := x509.ParseCertificate(der)
	return ca, key
}

func mustServerCert(dir string) tls.Certificate {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		log.Fatal(err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(2), Subject: pkix.Name{CommonName: "localhost"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(90 * 24 * time.Hour),
		DNSNames: []string{"localhost"}, IPAddresses: []net.IP{net.ParseIP("127.0.0.1")},
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}, KeyUsage: x509.KeyUsageDigitalSignature,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		log.Fatal(err)
	}
	write(filepath.Join(dir, "edge.crt"), "CERTIFICATE", der)
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}
}
