// Package agent is the enrolled agent's life: enrolment, then a heartbeat every minute, a new certificate well
// before the current one ends, and updates within the customer's window.
package agent

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/update"
)

const (
	// HeartbeatEvery is how often the agent says it is alive (03-integrations §3.1).
	HeartbeatEvery = time.Minute
	// RotateBefore is how long before its end a certificate is replaced: a third of its 30 days, so an agent
	// that was off for days still rotates in time.
	RotateBefore = 10 * 24 * time.Hour
	// UpdateEvery is how often the release channel is read.
	UpdateEvery = 6 * time.Hour
)

// Enrol makes the agent's key, spends the one-time code for its certificate, and saves the identity and the
// settings in dir.
func Enrol(ctx context.Context, dir string, settings config.Config, code string) (*identity.Identity, error) {
	if err := settings.Validate(); err != nil {
		return nil, err
	}
	if err := identity.PrepareDir(dir); err != nil {
		return nil, fmt.Errorf("prepare the data folder: %w", err)
	}
	client, err := gateway.New(settings.Gateway, settings.CABundle, nil)
	if err != nil {
		return nil, err
	}
	key, err := identity.NewKey()
	if err != nil {
		return nil, err
	}
	csr, err := identity.Request(key)
	if err != nil {
		return nil, err
	}
	chain, err := client.Enrol(ctx, code, csr)
	if err != nil {
		return nil, err
	}
	id, err := identity.New(key, chain)
	if err != nil {
		return nil, err
	}
	if err := id.Save(dir); err != nil {
		return nil, fmt.Errorf("save the identity: %w", err)
	}
	return id, config.Save(dir, settings)
}

// Agent is an enrolled agent at work.
type Agent struct {
	Dir      string
	Settings config.Config
	Version  string
	Client   *gateway.Client
	Identity *identity.Identity
	Log      *slog.Logger
	Now      func() time.Time
	// Updated is called after a new binary is in place; the caller restarts into it.
	Updated func(version string)
	// Releases reads the release channel and downloads binaries.
	Releases *http.Client
}

// Open loads an enrolled agent from dir.
func Open(dir, version string, log *slog.Logger) (*Agent, error) {
	settings, err := config.Load(dir)
	if err != nil {
		return nil, err
	}
	id, err := identity.Load(dir)
	if err != nil {
		return nil, err
	}
	client, err := gateway.New(settings.Gateway, settings.CABundle, id)
	if err != nil {
		return nil, err
	}
	return &Agent{
		Dir: dir, Settings: settings, Version: version, Client: client, Identity: id, Log: log, Now: time.Now,
		Releases: &http.Client{Transport: &http.Transport{Proxy: http.ProxyFromEnvironment}, Timeout: 30 * time.Minute},
	}, nil
}

// Run works until ctx ends: heartbeat, rotation and updates. A failed step is logged and tried again later; a
// refused certificate (a revoked agent) ends the run.
func (a *Agent) Run(ctx context.Context) error {
	heartbeat := time.NewTicker(HeartbeatEvery)
	defer heartbeat.Stop()
	nextUpdate := a.Now()
	for {
		if err := a.Tick(ctx, &nextUpdate); err != nil {
			return err
		}
		select {
		case <-ctx.Done():
			return nil
		case <-heartbeat.C:
		}
	}
}

// Tick is one round: rotate when due, heartbeat, and look for an update when due.
func (a *Agent) Tick(ctx context.Context, nextUpdate *time.Time) error {
	if a.Identity.Remaining(a.Now()) < RotateBefore {
		if err := a.Rotate(ctx); err != nil {
			if gateway.Refused(err) {
				return fmt.Errorf("the gateway refuses this agent (revoked?): %w", err)
			}
			a.Log.Warn("certificate rotation failed; trying again next round", "error", err)
		}
	}
	if err := a.Client.Heartbeat(ctx, a.Version); err != nil {
		if gateway.Refused(err) {
			return fmt.Errorf("the gateway refuses this agent (revoked?): %w", err)
		}
		a.Log.Warn("heartbeat failed", "error", err)
	}
	if !a.Settings.Update.Disabled && !a.Now().Before(*nextUpdate) {
		*nextUpdate = a.Now().Add(UpdateEvery)
		if err := a.CheckUpdate(ctx); err != nil {
			a.Log.Warn("update check failed", "error", err)
		}
	}
	return nil
}

// Rotate makes a new key, gets a certificate for it, saves the pair, and uses it from now on. The gateway keeps
// the old certificate working until the new one is used, so a failure anywhere leaves the agent as it was.
func (a *Agent) Rotate(ctx context.Context) error {
	key, err := identity.NewKey()
	if err != nil {
		return err
	}
	csr, err := identity.Request(key)
	if err != nil {
		return err
	}
	chain, err := a.Client.Rotate(ctx, csr)
	if err != nil {
		return err
	}
	id, err := identity.New(key, chain)
	if err != nil {
		return err
	}
	if err := id.Save(a.Dir); err != nil {
		return fmt.Errorf("save the new identity: %w", err)
	}
	a.Identity = id
	a.Client.SetIdentity(id)
	a.Log.Info("certificate rotated", "expires", id.Leaf.NotAfter.UTC().Format(time.RFC3339))
	return nil
}

// CheckUpdate applies a newer signed release when the customer's settings allow it now.
func (a *Agent) CheckUpdate(ctx context.Context) error {
	key, err := update.PublicKey()
	if err != nil {
		return nil // a build without a release key does not update itself
	}
	manifest, err := update.Fetch(ctx, a.Releases, a.Settings.Update.ManifestURL, key)
	if err != nil {
		return err
	}
	release, err := update.Choose(manifest, a.Version, a.Settings.Update, a.Now(), update.Platform())
	if err != nil || release == nil {
		return err
	}
	exe, err := update.Executable()
	if err != nil {
		return err
	}
	if err := update.Apply(ctx, a.Releases, release, exe); err != nil {
		return err
	}
	a.Log.Info("updated", "from", a.Version, "to", release.Version)
	if a.Updated == nil {
		return errors.New("updated, but nothing restarts the agent")
	}
	a.Updated(release.Version)
	return nil
}
