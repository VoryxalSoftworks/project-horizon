// Package identity is the agent's key and certificate: made at enrolment, replaced at rotation.
//
// The private key is ECDSA P-256 and is made on the machine the agent runs on; it never leaves it. The gateway
// sees only a certificate signing request (CSR) and answers a certificate for that key. Key and chain live
// together in one file, replaced whole, so a key never pairs with another key's certificate.
package identity

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/pem"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// File is the identity's name in the data folder.
const File = "identity.pem"

// Identity is the agent's key and the chain the gateway signed for it (leaf first).
type Identity struct {
	Key   *ecdsa.PrivateKey
	Chain [][]byte // DER
	Leaf  *x509.Certificate
}

// NewKey makes a fresh ECDSA P-256 key.
func NewKey() (*ecdsa.PrivateKey, error) {
	return ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
}

// Request is a PEM CSR for the key. Its subject means nothing: the gateway sets the certificate's names.
func Request(key *ecdsa.PrivateKey) (string, error) {
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{
		Subject: pkix.Name{CommonName: "horizon-agent"},
	}, key)
	if err != nil {
		return "", err
	}
	return string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE REQUEST", Bytes: der})), nil
}

// New pairs a key with the PEM chain the gateway answered, and checks that the leaf is for this key.
func New(key *ecdsa.PrivateKey, chainPEM string) (*Identity, error) {
	var chain [][]byte
	rest := []byte(chainPEM)
	for {
		var block *pem.Block
		block, rest = pem.Decode(rest)
		if block == nil {
			break
		}
		if block.Type == "CERTIFICATE" {
			chain = append(chain, block.Bytes)
		}
	}
	if len(chain) == 0 {
		return nil, errors.New("the gateway answered no certificate")
	}
	leaf, err := x509.ParseCertificate(chain[0])
	if err != nil {
		return nil, fmt.Errorf("read the certificate: %w", err)
	}
	public, ok := leaf.PublicKey.(*ecdsa.PublicKey)
	if !ok || !public.Equal(&key.PublicKey) {
		return nil, errors.New("the certificate is not for this agent's key")
	}
	return &Identity{Key: key, Chain: chain, Leaf: leaf}, nil
}

// Subject is the tenant and the agent that the certificate names, in its one urn:horizon:agent:<tenant>:<agent> URI.
func (i *Identity) Subject() (tenant, agent string, err error) {
	for _, uri := range i.Leaf.URIs {
		names, ok := strings.CutPrefix(uri.String(), "urn:horizon:agent:")
		if !ok {
			continue
		}
		if tenant != "" {
			return "", "", errors.New("the certificate names more than one agent")
		}
		if tenant, agent, ok = strings.Cut(names, ":"); !ok || tenant == "" || agent == "" {
			return "", "", errors.New("the certificate names no agent")
		}
	}
	if tenant == "" {
		return "", "", errors.New("the certificate names no agent")
	}
	return tenant, agent, nil
}

// TLS is the identity as a client certificate.
func (i *Identity) TLS() tls.Certificate {
	return tls.Certificate{Certificate: i.Chain, PrivateKey: i.Key, Leaf: i.Leaf}
}

// Fingerprint is the leaf's SHA-256, as the gateway records it.
func (i *Identity) Fingerprint() string {
	sum := sha256.Sum256(i.Chain[0])
	return hex.EncodeToString(sum[:])
}

// Remaining is how long the certificate still works.
func (i *Identity) Remaining(now time.Time) time.Duration {
	return i.Leaf.NotAfter.Sub(now)
}

// Save writes key and chain to the data folder, readable by the agent's account and administrators only.
func (i *Identity) Save(dir string) error {
	der, err := x509.MarshalPKCS8PrivateKey(i.Key)
	if err != nil {
		return err
	}
	data := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der})
	for _, cert := range i.Chain {
		data = append(data, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert})...)
	}
	return WritePrivate(filepath.Join(dir, File), data)
}

// Load reads the identity from the data folder.
func Load(dir string) (*Identity, error) {
	data, err := os.ReadFile(filepath.Join(dir, File)) // #nosec G304 -- the agent's own data folder
	if err != nil {
		return nil, fmt.Errorf("read the identity (enrol first?): %w", err)
	}
	var key *ecdsa.PrivateKey
	var chain []byte
	for {
		var block *pem.Block
		block, data = pem.Decode(data)
		if block == nil {
			break
		}
		switch block.Type {
		case "PRIVATE KEY":
			parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
			if err != nil {
				return nil, fmt.Errorf("read the key: %w", err)
			}
			k, ok := parsed.(*ecdsa.PrivateKey)
			if !ok {
				return nil, errors.New("the agent's key is not ECDSA")
			}
			key = k
		case "CERTIFICATE":
			chain = append(chain, pem.EncodeToMemory(block)...)
		}
	}
	if key == nil {
		return nil, errors.New("the identity file holds no key")
	}
	return New(key, string(chain))
}
