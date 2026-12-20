package agent

import (
	"context"
	"io"
	"log/slog"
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
