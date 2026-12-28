// Package config holds the agent's settings and where it keeps its state.
//
// The data folder holds agent.json (these settings, no secret), identity.pem (the agent's private key and its
// certificate chain, readable by the service account and administrators only) plan.json (the last job plan the agent
// took, as it was signed) and queue (the extracts that wait to be sent, internal/queue).
package config

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

// File is the settings file's name in the data folder.
const File = "agent.json"

// The Windows services that the MSI installs: the agent, and the one that updates it. Linux has units in packaging/linux.
const (
	ServiceName = "HorizonAgent"
	UpdaterName = "HorizonAgentUpdater"
)

// Config is what agent.json holds.
type Config struct {
	// Gateway is the ingestion gateway's base URL, https://agents.<region>.…
	Gateway string `json:"gateway"`
	// CABundle is an optional PEM file of CAs that sign the gateway's server certificate, for networks that
	// inspect TLS with their own CA. Empty: the system's roots.
	CABundle string `json:"ca_bundle,omitempty"`
	Update   Update `json:"update"`
	// Buffer bounds the extracts that wait on this machine while they cannot be sent.
	Buffer Buffer `json:"buffer,omitzero"`
	// PlanKeys are the fingerprints of the keys that may sign this agent's job plan. They come from the enrolment code or
	// from `horizon-agent trust`, never from the gateway.
	PlanKeys []string `json:"plan_keys,omitempty"`
	// TenantID and AgentID are who this agent is, from the same code. The gateway signs the certificate, so what the
	// certificate says is compared with these: the gateway cannot make this agent take another one's plan.
	TenantID string `json:"tenant_id,omitempty"`
	AgentID  string `json:"agent_id,omitempty"`
}

// Update says when and to what the agent updates itself.
type Update struct {
	// ManifestURL is where the signed release manifest is read. Empty: the default release channel.
	ManifestURL string `json:"manifest_url,omitempty"`
	// Window is the local time range updates may be applied in, "02:00-05:00". Empty: any time.
	Window string `json:"window,omitempty"`
	// Pin keeps the agent on one version: only a release of exactly this version is applied.
	Pin string `json:"pin,omitempty"`
	// Disabled turns self-update off.
	Disabled bool `json:"disabled,omitempty"`
}

// Buffer says how much may wait on disk, and for how long. When a bound is hit, the oldest extract is dropped.
type Buffer struct {
	// MaxMB is the most disk space the waiting extracts take, in MiB. 0: DefaultBufferMB.
	MaxMB int64 `json:"max_mb,omitempty"`
	// MaxAgeHours is how long an extract waits before it is dropped. 0: DefaultBufferHours.
	MaxAgeHours int64 `json:"max_age_hours,omitempty"`
}

// The bounds when agent.json has none.
const (
	DefaultBufferMB    = 5 * 1024
	DefaultBufferHours = 7 * 24
)

// Bytes is the size bound.
func (b Buffer) Bytes() int64 {
	if b.MaxMB == 0 {
		return DefaultBufferMB << 20
	}
	return b.MaxMB << 20
}

// Age is the age bound.
func (b Buffer) Age() time.Duration {
	if b.MaxAgeHours == 0 {
		return DefaultBufferHours * time.Hour
	}
	return time.Duration(b.MaxAgeHours) * time.Hour
}

func (b Buffer) validate() error {
	if b.MaxMB < 0 || b.MaxMB > 1<<24 || b.MaxAgeHours < 0 || b.MaxAgeHours > 365*24 {
		return errors.New("buffer: max_mb is at most 16777216 and max_age_hours at most 8760; leave one out for its default")
	}
	return nil
}

// DefaultDir is the data folder when none is given.
func DefaultDir() string {
	if runtime.GOOS == "windows" {
		base := os.Getenv("ProgramData")
		if base == "" {
			base = `C:\ProgramData`
		}
		return filepath.Join(base, "Horizon Agent")
	}
	return "/var/lib/horizon-agent"
}

// Validate checks what the agent relies on.
func (c Config) Validate() error {
	u, err := url.Parse(c.Gateway)
	if err != nil || u.Scheme != "https" || u.Host == "" {
		return fmt.Errorf("the gateway is an https:// URL, not %q", c.Gateway)
	}
	if c.Update.ManifestURL != "" && !strings.HasPrefix(c.Update.ManifestURL, "https://") {
		return errors.New("the update manifest URL is https://")
	}
	if err := c.Buffer.validate(); err != nil {
		return err
	}
	if c.Update.Window != "" {
		if _, _, err := ParseWindow(c.Update.Window); err != nil {
			return err
		}
	}
	return nil
}

// Load reads agent.json from the data folder.
func Load(dir string) (Config, error) {
	var c Config
	data, err := os.ReadFile(filepath.Join(dir, File)) // #nosec G304 -- the agent's own data folder
	if err != nil {
		return c, fmt.Errorf("read the settings (enrol first?): %w", err)
	}
	if err := json.Unmarshal(data, &c); err != nil {
		return c, fmt.Errorf("read %s: %w", File, err)
	}
	return c, c.Validate()
}

// Save writes agent.json to the data folder, replacing it whole.
func Save(dir string, c Config) error {
	if err := c.Validate(); err != nil {
		return err
	}
	data, err := json.MarshalIndent(c, "", "  ")
	if err != nil {
		return err
	}
	return WriteAtomic(filepath.Join(dir, File), append(data, '\n'), 0o644)
}

// WriteAtomic writes a file through a temporary one in the same folder and renames it over the target, so a
// reader never sees half a file.
func WriteAtomic(path string, data []byte, mode os.FileMode) error {
	tmp, err := os.CreateTemp(filepath.Dir(path), ".tmp-*")
	if err != nil {
		return err
	}
	name := tmp.Name()
	defer os.Remove(name) // gone already after a successful rename
	if err := tmp.Chmod(mode); err != nil && runtime.GOOS != "windows" {
		return errors.Join(err, tmp.Close())
	}
	if _, err := tmp.Write(data); err != nil {
		return errors.Join(err, tmp.Close())
	}
	if err := tmp.Sync(); err != nil {
		return errors.Join(err, tmp.Close())
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(name, path)
}

// ParseWindow reads "HH:MM-HH:MM" as minutes after midnight. The end may be before the start: the window
// then runs past midnight.
func ParseWindow(window string) (start, end int, err error) {
	var h1, m1, h2, m2 int
	if _, err := fmt.Sscanf(window, "%d:%d-%d:%d", &h1, &m1, &h2, &m2); err != nil {
		return 0, 0, fmt.Errorf("an update window is HH:MM-HH:MM, not %q", window)
	}
	for _, v := range [][2]int{{h1, m1}, {h2, m2}} {
		if v[0] < 0 || v[0] > 23 || v[1] < 0 || v[1] > 59 {
			return 0, 0, fmt.Errorf("an update window is HH:MM-HH:MM, not %q", window)
		}
	}
	return h1*60 + m1, h2*60 + m2, nil
}
