// Package agent is the enrolled agent's life: enrolment, then a heartbeat every minute, a new certificate well
// before the current one ends, and updates within the customer's window.
package agent

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"sync"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/extract"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/queue"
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
	parsed := plan.ParseCode(code)
	if parsed.Key != "" { // for this machine only: whoever runs the gateway must not choose them
		if settings.PlanKeys, err = plan.Trust(nil, parsed.Key, ""); err != nil {
			return nil, err
		}
		settings.TenantID, settings.AgentID = parsed.TenantID, parsed.AgentID
	}
	chain, err := client.Enrol(ctx, parsed.Gateway, csr)
	if err != nil {
		return nil, err
	}
	id, err := identity.New(key, chain)
	if err != nil {
		return nil, err
	}
	if err := named(id, parsed.TenantID, parsed.AgentID); err != nil {
		return nil, err
	}
	if err := queue.Forget(dir); err != nil { // read for the agent before, maybe of another tenant
		return nil, fmt.Errorf("remove the waiting extracts of the agent before: %w", err)
	}
	if err := extract.Forget(dir); err != nil {
		return nil, fmt.Errorf("remove what the agent before had read: %w", err)
	}
	if err := id.Save(dir); err != nil {
		return nil, fmt.Errorf("save the identity: %w", err)
	}
	if err := plan.Forget(dir); err != nil {
		return nil, fmt.Errorf("remove the plan of the agent before: %w", err)
	}
	return id, config.Save(dir, settings)
}

// named checks who a certificate that the gateway signed is for. An empty id is one that this machine was not told.
func named(id *identity.Identity, tenant, agent string) error {
	t, a, err := id.Subject()
	if err != nil {
		return err
	}
	if tenant != "" && t != tenant || agent != "" && a != agent {
		return errors.New("the gateway answered a certificate for another agent")
	}
	return nil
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
	// Queue holds the extracts that could not be sent yet.
	Queue *queue.Queue
	// owner is the tenant and the agent of the certificate: what waits for another one is not this agent's to send.
	owner string
	// Reports are how the last runs of the jobs went, until a heartbeat says it.
	Reports Reports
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
	tenant, agent, err := id.Subject()
	if err != nil {
		return nil, err
	}
	client, err := gateway.New(settings.Gateway, settings.CABundle, id)
	if err != nil {
		return nil, err
	}
	return &Agent{
		owner: tenant + ":" + agent,
		Dir:   dir, Settings: settings, Version: version, Client: client, Identity: id, Log: log, Now: time.Now,
		Queue:    queue.New(dir, settings.Buffer.Bytes(), settings.Buffer.Age(), log),
		Releases: &http.Client{Transport: &http.Transport{Proxy: http.ProxyFromEnvironment}, Timeout: 30 * time.Minute},
	}, nil
}

// Run works until ctx ends: heartbeat, rotation and updates, and beside them the extracts that wait to be sent and the jobs
// of the plan, so that a large one holds up no heartbeat. A failed step is logged and tried again later; a refused certificate (a revoked
// agent) ends the run.
func (a *Agent) Run(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	var beside sync.WaitGroup
	beside.Go(func() { a.sendQueued(ctx) })
	beside.Go(func() { a.runJobs(ctx) })
	defer func() {
		cancel()
		beside.Wait()
	}()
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
	reports := a.Reports.take()
	if err := a.Client.Heartbeat(ctx, a.Version, reports); err != nil {
		a.Reports.back(reports)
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
	tenant, agent, err := a.Identity.Subject()
	if err != nil {
		return err
	}
	if err := named(id, tenant, agent); err != nil {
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

// Plan gets the agent's job plan, checks it, and keeps it. When the gateway has nothing newer, cannot be reached, or
// answers a plan that this agent does not take, the answer is the last one taken. Nil when nothing was approved yet.
func (a *Agent) Plan(ctx context.Context) (*plan.Plan, error) {
	if a.Settings.TenantID == "" || a.Settings.AgentID == "" || len(a.Settings.PlanKeys) == 0 {
		return nil, errors.New("this agent was enrolled before job plans: run `horizon-agent trust` once")
	}
	holder := plan.Holder{TenantID: a.Settings.TenantID, AgentID: a.Settings.AgentID, Keys: a.Settings.PlanKeys}
	last, _, err := plan.Load(a.Dir, holder)
	if err != nil {
		return nil, err
	}
	var known int64
	if last != nil {
		known = last.Version
	}
	signed, err := a.Client.Plan(ctx, known)
	if err == nil && signed == nil {
		return last, nil
	}
	var taken *plan.Plan
	if err == nil {
		taken, err = plan.Take(a.Dir, *signed, holder)
	}
	if err == nil {
		return taken, nil
	}
	if last == nil || gateway.Refused(err) {
		return nil, err
	}
	a.Log.Warn("no newer job plan could be taken; going on with the last one", "error", err, "version", last.Version)
	return last, nil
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
