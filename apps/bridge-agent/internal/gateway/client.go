// Package gateway talks to Horizon's ingestion gateway: outbound HTTPS only, with the agent's client certificate.
//
// The agent never listens on a port. Every request it makes goes to the gateway, or, for a file's bytes, to the
// write-once upload URL the gateway answered. Both honour HTTPS_PROXY / NO_PROXY, and the gateway's server
// certificate is checked against the system's roots or the configured CA bundle.
package gateway

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

const (
	maxAnswer = 1 << 20 // an answer of the gateway is small JSON
	maxPlan   = 4 << 20 // but for a plan, of up to 50 mappings
)

// Problem is an error the gateway answered (RFC 9457): its status, code and detail.
type Problem struct {
	Status     int
	Code       string `json:"code"`
	Detail     string `json:"detail"`
	RetryAfter time.Duration
}

func (p *Problem) Error() string {
	return fmt.Sprintf("gateway answered %d %s: %s", p.Status, p.Code, p.Detail)
}

// Refused says whether the gateway does not recognise the agent (a wrong code, or a revoked certificate).
func Refused(err error) bool {
	var p *Problem
	return errors.As(err, &p) && p.Code == "agent_refused"
}

// Client is a connection to one gateway. Its identity can be replaced while it is used (rotation).
type Client struct {
	base *url.URL
	http *http.Client
	lake *http.Client

	mu       sync.RWMutex
	identity *identity.Identity
}

// New makes a client for the gateway at base. caBundle, when not empty, is a PEM file of the CAs that sign the
// gateway's certificate. id may be nil before enrolment.
func New(base, caBundle string, id *identity.Identity) (*Client, error) {
	u, err := url.Parse(strings.TrimRight(base, "/"))
	if err != nil || u.Scheme != "https" || u.Host == "" {
		return nil, fmt.Errorf("the gateway is an https:// URL, not %q", base)
	}
	roots, err := rootsFrom(caBundle)
	if err != nil {
		return nil, err
	}
	c := &Client{base: u, identity: id}
	transport := &http.Transport{
		Proxy:               http.ProxyFromEnvironment,
		TLSHandshakeTimeout: 15 * time.Second,
		TLSClientConfig: &tls.Config{
			MinVersion:           tls.VersionTLS12,
			RootCAs:              roots,
			GetClientCertificate: c.clientCertificate,
		},
	}
	c.http = &http.Client{Transport: transport, Timeout: 60 * time.Second}
	c.lake = &http.Client{
		Transport: &http.Transport{Proxy: http.ProxyFromEnvironment, TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12}},
		Timeout:   30 * time.Minute, // a large file on a slow link
	}
	return c, nil
}

func rootsFrom(bundle string) (*x509.CertPool, error) {
	if bundle == "" {
		return nil, nil // the system's roots
	}
	data, err := os.ReadFile(bundle) // #nosec G304 -- a path the operator configured
	if err != nil {
		return nil, fmt.Errorf("read the CA bundle: %w", err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(data) {
		return nil, errors.New("the CA bundle holds no certificate")
	}
	return pool, nil
}

// SetIdentity makes the client use another certificate from its next connection on.
func (c *Client) SetIdentity(id *identity.Identity) {
	c.mu.Lock()
	c.identity = id
	c.mu.Unlock()
	if t, ok := c.http.Transport.(*http.Transport); ok {
		t.CloseIdleConnections() // a kept-alive connection would go on with the old certificate
	}
}

func (c *Client) clientCertificate(*tls.CertificateRequestInfo) (*tls.Certificate, error) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if c.identity == nil {
		return &tls.Certificate{}, nil // enrolment: no certificate yet
	}
	cert := c.identity.TLS()
	return &cert, nil
}

type certificateOut struct {
	Certificate string    `json:"certificate"`
	ExpiresAt   time.Time `json:"expires_at"`
}

// Enrol spends a one-time code for the first certificate of the key the CSR is for. Returns the PEM chain.
func (c *Client) Enrol(ctx context.Context, code, csr string) (string, error) {
	var out certificateOut
	err := c.call(ctx, http.MethodPost, "/agent/v1/enrol", map[string]string{"code": code, "csr": csr}, &out)
	return out.Certificate, err
}

// Rotate asks for the next certificate, for the key the CSR is for. The current one works until the next is used.
func (c *Client) Rotate(ctx context.Context, csr string) (string, error) {
	var out certificateOut
	err := c.call(ctx, http.MethodPost, "/agent/v1/certificate", map[string]string{"csr": csr}, &out)
	return out.Certificate, err
}

// JobReport is how the last run of a job went: a code and dates, never a value or a message of the database.
type JobReport struct {
	MappingID    string    `json:"mapping_id"`
	Version      int       `json:"version"`
	Code         string    `json:"code"`
	DatabaseCode string    `json:"database_code,omitempty"`
	At           time.Time `json:"at"`
	ReadThrough  string    `json:"read_through,omitempty"`
}

// Heartbeat says the agent is alive, at this version, and how the last runs of its jobs went, when there is news of them.
func (c *Client) Heartbeat(ctx context.Context, version string, jobs []JobReport) error {
	body := map[string]any{"version": version}
	if len(jobs) > 0 {
		body["jobs"] = jobs
	}
	return c.call(ctx, http.MethodPost, "/agent/v1/heartbeat", body, nil)
}

// Plan is the agent's job plan as Horizon signed it, not checked yet. Nil when it is the version the agent has (0: none),
// or when nothing was approved for this agent.
func (c *Client) Plan(ctx context.Context, known int64) (*plan.Signed, error) {
	path := "/agent/v1/plan"
	if known > 0 {
		path += "?known=" + strconv.FormatInt(known, 10)
	}
	var signed plan.Signed
	err := c.callUpTo(ctx, maxPlan, http.MethodGet, path, nil, &signed)
	var problem *Problem
	if errors.As(err, &problem) && problem.Code == "agent_plan_not_found" {
		return nil, nil
	}
	if err != nil || signed.Document == "" {
		return nil, err
	}
	return &signed, nil
}

// retryAfter is the wait that an answer asks for, in seconds or until a date; 0 when it asks for none.
func retryAfter(header http.Header) time.Duration {
	value := header.Get("Retry-After")
	if seconds, err := strconv.Atoi(value); err == nil {
		return time.Duration(min(max(seconds, 0), 365*24*3600)) * time.Second
	}
	if at, err := http.ParseTime(value); err == nil {
		return max(time.Until(at), 0)
	}
	return 0
}

func (c *Client) call(ctx context.Context, method, path string, in, out any) error {
	return c.callUpTo(ctx, maxAnswer, method, path, in, out)
}

func (c *Client) callUpTo(ctx context.Context, limit int64, method, path string, in, out any) error {
	var body io.Reader
	if in != nil {
		data, err := json.Marshal(in)
		if err != nil {
			return err
		}
		body = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.base.String()+path, body)
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	res, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	data, err := io.ReadAll(io.LimitReader(res.Body, limit))
	if err != nil {
		return err
	}
	if res.StatusCode >= 300 {
		problem := &Problem{Status: res.StatusCode}
		_ = json.Unmarshal(data, problem)
		problem.RetryAfter = retryAfter(res.Header)
		return problem
	}
	if out == nil || len(data) == 0 {
		return nil
	}
	return json.Unmarshal(data, out)
}
