package agent

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/fakegateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
)

func enrolled(t *testing.T, g *fakegateway.Gateway) *Agent {
	t.Helper()
	dir := t.TempDir()
	settings := config.Config{Gateway: g.Server.URL, CABundle: g.CABundle, Update: config.Update{Disabled: true}}
	if _, err := Enrol(context.Background(), dir, settings, g.Code); err != nil {
		t.Fatal(err)
	}
	a, err := Open(dir, "1.0.0", slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	return a
}

func TestEnrolmentSavesAnIdentityTheGatewayAccepts(t *testing.T) {
	g := fakegateway.Start(t)
	a := enrolled(t, g)
	if a.Identity.Fingerprint() != g.Current() {
		t.Fatal("the saved certificate is not the one the gateway signed")
	}
	next := time.Now()
	if err := a.Tick(context.Background(), &next); err != nil {
		t.Fatal(err)
	}
	if len(g.Heartbeats) != 1 || g.Heartbeats[0] != g.Current() || g.Versions[0] != "1.0.0" {
		t.Fatalf("heartbeats %v versions %v", g.Heartbeats, g.Versions)
	}
}

func TestACodeEnrolsOnce(t *testing.T) {
	g := fakegateway.Start(t)
	enrolled(t, g)
	settings := config.Config{Gateway: g.Server.URL, CABundle: g.CABundle}
	_, err := Enrol(context.Background(), t.TempDir(), settings, g.Code)
	if !gateway.Refused(err) {
		t.Fatalf("a second enrolment with the code: %v", err)
	}
}

func TestACertificateNearItsEndIsRotatedAndUsed(t *testing.T) {
	g := fakegateway.Start(t)
	g.Lifetime = 5 * 24 * time.Hour // less than RotateBefore
	a := enrolled(t, g)
	first := a.Identity.Fingerprint()
	g.Lifetime = 30 * 24 * time.Hour
	next := time.Now().Add(time.Hour)
	if err := a.Tick(context.Background(), &next); err != nil {
		t.Fatal(err)
	}
	if a.Identity.Fingerprint() == first || g.Current() != a.Identity.Fingerprint() {
		t.Fatal("the agent did not switch to its new certificate")
	}
	if g.Heartbeats[0] != a.Identity.Fingerprint() {
		t.Fatal("the heartbeat after the rotation used the old certificate")
	}
	reopened, err := Open(a.Dir, "1.0.0", a.Log)
	if err != nil || reopened.Identity.Fingerprint() != a.Identity.Fingerprint() {
		t.Fatalf("the new identity was not saved: %v", err)
	}
}

func TestARevokedAgentStops(t *testing.T) {
	g := fakegateway.Start(t)
	a := enrolled(t, g)
	g.Revoked = true
	next := time.Now().Add(time.Hour)
	if err := a.Tick(context.Background(), &next); err == nil {
		t.Fatal("a refused heartbeat goes unnoticed")
	}
}

func TestAnUnreachableGatewayIsRetriedNotFatal(t *testing.T) {
	g := fakegateway.Start(t)
	a := enrolled(t, g)
	g.Server.Close()
	next := time.Now().Add(time.Hour)
	if err := a.Tick(context.Background(), &next); err != nil {
		t.Fatalf("an unreachable gateway ended the agent: %v", err)
	}
}

func TestThePlanIsCheckedKeptAndUsedWhileTheGatewayHasNoOther(t *testing.T) {
	data, err := os.ReadFile("../plan/testdata/plan.json")
	if err != nil {
		t.Fatal(err)
	}
	var example struct {
		Fingerprint string          `json:"fingerprint"`
		Plan        json.RawMessage `json:"plan"`
	}
	if err := json.Unmarshal(data, &example); err != nil {
		t.Fatal(err)
	}
	g := fakegateway.Start(t)
	dir := t.TempDir()
	settings := config.Config{Gateway: g.Server.URL, CABundle: g.CABundle, Update: config.Update{Disabled: true}}
	// The fake takes only the code itself, so this fails if the fingerprint is sent too.
	if _, err := Enrol(context.Background(), dir, settings, whole(g, example.Fingerprint)); err != nil {
		t.Fatal(err)
	}
	a, err := Open(dir, "1.0.0", slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil {
		t.Fatal(err)
	}
	if p, err := a.Plan(context.Background()); p != nil || err != nil {
		t.Fatalf("before an approval: %v %v", p, err)
	}
	g.Plan = example.Plan
	for _, known := range []string{"", "1798286400"} {
		p, err := a.Plan(context.Background())
		if err != nil || len(p.Jobs) != 3 || g.Known != known {
			t.Fatalf("%v %v, asked with %q", p, err, g.Known)
		}
	}
	for name, answer := range map[string]string{
		"forged": strings.Replace(string(example.Plan), "SD2010", "SA1010", 1), "nothing": "{}", "not JSON": "<html>",
	} {
		g.Plan = []byte(answer)
		if p, err := a.Plan(context.Background()); err != nil || p.Jobs[0].Mapping.Relation.Name != "SD2010" {
			t.Fatalf("%s: %v %v", name, p, err)
		}
	}
	g.Server.Close()
	if p, err := a.Plan(context.Background()); err != nil || len(p.Jobs) != 3 {
		t.Fatalf("with the gateway away: %v %v", p, err)
	}

	a.Settings.PlanKeys = nil
	if _, err := a.Plan(context.Background()); err == nil {
		t.Fatal("a plan was read with no key to check it")
	}
}

func whole(g *fakegateway.Gateway, fingerprint string) string {
	return g.Code + "." + strings.ReplaceAll(fakegateway.AgentID, "-", "") + "." + fingerprint
}

// The gateway signs the certificates: with a name of its choice it could make an agent take another one's plan.
func TestACertificateForAnotherAgentIsRefused(t *testing.T) {
	const other = "33333333-3333-4333-8333-333333333333"
	key := strings.Repeat("a", 52)
	for name, one := range map[string]struct {
		names string
		code  func(*fakegateway.Gateway) string
	}{
		"another tenant":           {other + ":" + fakegateway.AgentID, func(g *fakegateway.Gateway) string { return whole(g, key) }},
		"another tenant, old code": {other + ":" + fakegateway.AgentID, func(g *fakegateway.Gateway) string { return g.Code }},
		"another agent":            {fakegateway.TenantID + ":" + other, func(g *fakegateway.Gateway) string { return whole(g, key) }},
		"no agent":                 {fakegateway.TenantID, func(g *fakegateway.Gateway) string { return whole(g, key) }},
	} {
		g := fakegateway.Start(t)
		g.Names = one.names
		dir := t.TempDir()
		settings := config.Config{Gateway: g.Server.URL, CABundle: g.CABundle}
		if _, err := Enrol(context.Background(), dir, settings, one.code(g)); err == nil {
			t.Errorf("%s: enrolled", name)
		}
		if _, err := Open(dir, "1.0.0", slog.New(slog.DiscardHandler)); err == nil {
			t.Errorf("%s: an identity was saved", name)
		}
	}

	g := fakegateway.Start(t)
	a := enrolled(t, g)
	before := a.Identity.Fingerprint()
	g.Names = fakegateway.TenantID + ":" + other
	if err := a.Rotate(context.Background()); err == nil || a.Identity.Fingerprint() != before {
		t.Fatalf("rotated into another agent: %v", err)
	}
	g.Names = ""
	if err := a.Rotate(context.Background()); err != nil {
		t.Fatal(err)
	}
}
