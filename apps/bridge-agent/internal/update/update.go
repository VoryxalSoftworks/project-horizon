// Package update replaces the agent with a newer signed release.
//
// A release publishes a manifest (agent-manifest.json: the version, and for each OS and architecture the
// binary's URL and SHA-256) and its signature (agent-manifest.json.sig). The signature is cosign's `sign-blob`
// with a key: ECDSA P-256 over the SHA-256 of the manifest, ASN.1, base64. The agent checks it against the release
// public key built into it, then the binary's SHA-256 against the signed manifest. Anything that fails leaves the
// running binary as it is.
//
// The customer decides when: within a local time window, never past a pinned version, or never (disabled).
package update

import (
	"context"
	"crypto/ecdsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

// DefaultManifest is the release channel when the settings name none.
const DefaultManifest = "https://github.com/VoryxalSoftworks/project-horizon/releases/latest/download/agent-manifest.json"

const (
	maxManifest = 64 << 10
	maxBinary   = 200 << 20
)

// ReleaseKey is the release public key, PEM then base64, set at build time:
// -ldflags "-X github.com/.../internal/update.ReleaseKey=...". A build without it does not update itself.
var ReleaseKey string

// Manifest is a release's signed description.
type Manifest struct {
	Version string          `json:"version"`
	Files   map[string]File `json:"files"` // by "<os>-<arch>"
}

// File is one platform's binary.
type File struct {
	URL    string `json:"url"`
	SHA256 string `json:"sha256"`
}

// Release is an update the agent may apply now.
type Release struct {
	Version string
	File    File
}

// PublicKey reads ReleaseKey.
func PublicKey() (*ecdsa.PublicKey, error) {
	if ReleaseKey == "" {
		return nil, errors.New("this build has no release key: it does not update itself")
	}
	raw, err := base64.StdEncoding.DecodeString(ReleaseKey)
	if err != nil {
		return nil, fmt.Errorf("the built-in release key: %w", err)
	}
	return ParsePublicKey(raw)
}

// ParsePublicKey reads a PEM ECDSA public key (cosign's cosign.pub).
func ParsePublicKey(pemBytes []byte) (*ecdsa.PublicKey, error) {
	block, _ := pem.Decode(pemBytes)
	if block == nil {
		return nil, errors.New("the release key is not PEM")
	}
	parsed, err := x509.ParsePKIXPublicKey(block.Bytes)
	if err != nil {
		return nil, err
	}
	key, ok := parsed.(*ecdsa.PublicKey)
	if !ok {
		return nil, errors.New("the release key is not ECDSA")
	}
	return key, nil
}

// Verify checks a manifest's signature and reads it.
func Verify(key *ecdsa.PublicKey, manifest, signature []byte) (*Manifest, error) {
	sig, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(signature)))
	if err != nil {
		return nil, errors.New("the manifest's signature is not base64")
	}
	digest := sha256.Sum256(manifest)
	if !ecdsa.VerifyASN1(key, digest[:], sig) {
		return nil, errors.New("the manifest's signature is not the release key's")
	}
	var m Manifest
	if err := json.Unmarshal(manifest, &m); err != nil {
		return nil, fmt.Errorf("read the manifest: %w", err)
	}
	if _, err := parseVersion(m.Version); err != nil {
		return nil, err
	}
	return &m, nil
}

// Choose says whether to move from current to the manifest's release now, under the customer's settings.
// Returns nil when there is nothing to do.
func Choose(m *Manifest, current string, settings config.Update, now time.Time, platform string) (*Release, error) {
	if settings.Disabled {
		return nil, nil
	}
	if settings.Pin != "" && m.Version != settings.Pin {
		return nil, nil // pinned to another version
	}
	have, err := parseVersion(current)
	if err != nil {
		return nil, nil // a development build stays as it is
	}
	want, _ := parseVersion(m.Version)
	if settings.Pin == "" && !newer(want, have) || settings.Pin != "" && want == have {
		return nil, nil
	}
	if !inWindow(settings.Window, now) {
		return nil, nil
	}
	file, ok := m.Files[platform]
	if !ok {
		return nil, fmt.Errorf("release %s has no binary for %s", m.Version, platform)
	}
	if !strings.HasPrefix(file.URL, "https://") || len(file.SHA256) != 64 {
		return nil, fmt.Errorf("release %s describes its %s binary badly", m.Version, platform)
	}
	return &Release{Version: m.Version, File: file}, nil
}

// Platform is this binary's "<os>-<arch>".
func Platform() string { return runtime.GOOS + "-" + runtime.GOARCH }

func inWindow(window string, now time.Time) bool {
	if window == "" {
		return true
	}
	start, end, err := config.ParseWindow(window)
	if err != nil {
		return false
	}
	minute := now.Hour()*60 + now.Minute()
	if start <= end {
		return minute >= start && minute < end
	}
	return minute >= start || minute < end // past midnight
}

func parseVersion(v string) ([3]int, error) {
	var out [3]int
	parts := strings.Split(strings.TrimPrefix(v, "v"), ".")
	if len(parts) != 3 {
		return out, fmt.Errorf("a version is MAJOR.MINOR.PATCH, not %q", v)
	}
	for i, p := range parts {
		n, err := strconv.Atoi(p)
		if err != nil || n < 0 {
			return out, fmt.Errorf("a version is MAJOR.MINOR.PATCH, not %q", v)
		}
		out[i] = n
	}
	return out, nil
}

func newer(a, b [3]int) bool {
	for i := range a {
		if a[i] != b[i] {
			return a[i] > b[i]
		}
	}
	return false
}

// Upgrade moves the binary at exe to the release channel's version when it is newer than current and the customer's
// settings allow it now. It answers the new version, or "" when there was nothing to do. It never goes back, not even to a
// pinned version: it runs with more rights than the account that can write the settings.
func Upgrade(ctx context.Context, client *http.Client, settings config.Update, current, exe string, now time.Time) (string, error) {
	have, err := parseVersion(current)
	if err != nil || settings.Disabled || !inWindow(settings.Window, now) {
		return "", nil // a development build stays as it is
	}
	key, err := PublicKey()
	if err != nil {
		return "", nil // so does a build without a release key
	}
	manifest, err := Fetch(ctx, client, settings.ManifestURL, key)
	if err != nil {
		return "", err
	}
	if want, _ := parseVersion(manifest.Version); !newer(want, have) {
		return "", nil
	}
	release, err := Choose(manifest, current, settings, now, Platform())
	if err != nil || release == nil {
		return "", err
	}
	if err := Apply(ctx, client, release, exe, Runs); err != nil {
		return "", err
	}
	return release.Version, nil
}

// Client reads the release channel and downloads binaries.
func Client() *http.Client {
	return &http.Client{Transport: &http.Transport{Proxy: http.ProxyFromEnvironment}, Timeout: 30 * time.Minute}
}

// Runs checks that a verified binary starts on this machine and is the version it should be.
func Runs(ctx context.Context, path, version string) error {
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	out, err := exec.CommandContext(ctx, path, "version").Output() // #nosec G204 -- its SHA-256 is in the signed manifest
	if err != nil {
		return fmt.Errorf("the new binary does not start: %w", err)
	}
	if got := strings.TrimSpace(string(out)); got != version {
		return fmt.Errorf("the new binary says it is version %q, not %s", got, version)
	}
	return nil
}

// Fetch reads the manifest and its signature and verifies them.
func Fetch(ctx context.Context, client *http.Client, manifestURL string, key *ecdsa.PublicKey) (*Manifest, error) {
	if manifestURL == "" {
		manifestURL = DefaultManifest
	}
	manifest, err := get(ctx, client, manifestURL, maxManifest)
	if err != nil {
		return nil, err
	}
	signature, err := get(ctx, client, manifestURL+".sig", maxManifest)
	if err != nil {
		return nil, err
	}
	return Verify(key, manifest, signature)
}

func get(ctx context.Context, client *http.Client, url string, limit int64) ([]byte, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	res, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("%s answered %d", url, res.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(res.Body, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("%s is larger than expected", url)
	}
	return data, nil
}

// Apply downloads the release's binary, checks its SHA-256 and that it runs, and puts it in place of the binary at exe. The old
// binary is kept as exe.old until the next start (Windows cannot delete a running binary, only rename it).
func Apply(ctx context.Context, client *http.Client, release *Release, exe string,
	runs func(ctx context.Context, path, version string) error) error {
	data, err := get(ctx, client, release.File.URL, maxBinary)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(data)
	if hex.EncodeToString(sum[:]) != strings.ToLower(release.File.SHA256) {
		return errors.New("the downloaded binary is not the one the signed manifest describes")
	}
	next := exe + ".new"
	if err := os.WriteFile(next, data, 0o755); err != nil { // #nosec G306 -- an executable
		return err
	}
	if err := runs(ctx, next, release.Version); err != nil {
		_ = os.Remove(next)
		return err
	}
	old := exe + ".old"
	_ = os.Remove(old)
	if err := os.Rename(exe, old); err != nil {
		_ = os.Remove(next)
		return err
	}
	if err := os.Rename(next, exe); err != nil {
		_ = os.Rename(old, exe) // put the running one back
		return err
	}
	return nil
}

// Clean removes what an earlier update left beside the binary.
func Clean(exe string) {
	for _, suffix := range []string{".old", ".new"} {
		_ = os.Remove(exe + suffix)
	}
}

// Executable is the running binary's path, links resolved.
func Executable() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	return filepath.EvalSymlinks(exe)
}
