package agent

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/fakegateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
)

type sending struct {
	*Agent
	t   *testing.T
	g   *fakegateway.Gateway
	now time.Time
	log lines

	dataset string
}

type lines struct {
	sync.Mutex
	bytes.Buffer
}

func (l *lines) Write(p []byte) (int, error) {
	l.Lock()
	defer l.Unlock()
	return l.Buffer.Write(p)
}

func sender(t *testing.T) *sending {
	t.Helper()
	polls, above := gateway.PollEvery, gateway.PartsAbove
	gateway.PollEvery, gateway.PartsAbove = time.Millisecond, 8
	t.Cleanup(func() { gateway.PollEvery, gateway.PartsAbove = polls, above })
	g := fakegateway.Start(t)
	s := &sending{Agent: enrolled(t, g), t: t, g: g, now: time.Now(), dataset: "demand_history"}
	s.reopen()
	return s
}

// reopen starts the agent again from its folder.
func (s *sending) reopen() {
	s.t.Helper()
	a, err := Open(s.Dir, "1.0.0", slog.New(slog.NewTextHandler(&s.log, nil)))
	if err != nil {
		s.t.Fatal(err)
	}
	a.Queue.Now = func() time.Time { return s.now }
	s.Agent = a
}

func (s *sending) upload(content string) (*gateway.Batch, error) {
	s.t.Helper()
	path := filepath.Join(s.t.TempDir(), "sales.csv")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		s.t.Fatal(err)
	}
	return s.Upload(context.Background(), path, "text/csv", s.dataset)
}

func (s *sending) kept(content string) {
	s.t.Helper()
	if batch, err := s.upload(content); batch != nil || err != nil {
		s.t.Fatalf("not kept: %v %v", batch, err)
	}
}

func (s *sending) next() {
	s.t.Helper()
	if _, err := s.sendNext(context.Background()); err != nil {
		s.t.Fatal(err)
	}
}

func (s *sending) waiting() int {
	s.t.Helper()
	waiting, err := s.Queue.List()
	if err != nil {
		s.t.Fatal(err)
	}
	return len(waiting)
}

func (s *sending) taken() string {
	var contents []string
	for _, batch := range s.g.Uploads.Taken() {
		_, content, _ := strings.Cut(batch, ": ")
		contents = append(contents, content)
	}
	return strings.Join(contents, " ")
}

func always(status int, after string) func(string) (int, string) {
	return func(string) (int, string) { return status, after }
}

func TestABusyOrAbsentGatewayKeepsTheExtractAndSendsItLater(t *testing.T) {
	for _, one := range []struct {
		name   string
		status int
		after  string
		wait   time.Duration
	}{
		{"429", 429, "3600", time.Hour},
		{"503", 503, "7", 7 * time.Second},
		{"503 without a wait", 503, "", 5 * time.Second},
		{"no answer", fakegateway.NoAnswer, "", 5 * time.Second},
	} {
		s := sender(t)
		s.g.Uploads.Answer = always(one.status, one.after)
		s.kept("rows")
		s.g.Uploads.Answer = nil
		s.reopen() // the wait outlives a restart
		s.now = s.now.Add(one.wait - time.Second)
		asked := len(s.g.Uploads.Calls())
		s.next()
		if len(s.g.Uploads.Calls()) != asked || s.waiting() != 1 {
			t.Fatalf("%s: tried again before the wait ended", one.name)
		}
		s.now = s.now.Add(time.Second + one.wait/5 + time.Second) // the wait and the most chance adds
		s.next()
		if s.taken() != "rows" || s.waiting() != 0 {
			t.Fatalf("%s: sent %q, %d wait\n%s", one.name, s.taken(), s.waiting(), s.log.String())
		}
	}
}

func TestTheWaitGrowsToItsLimit(t *testing.T) {
	s := sender(t)
	s.g.Uploads.Answer = always(503, "")
	s.kept("rows")
	for _, want := range []time.Duration{10, 20, 40, 80, 160, 320, 640, 900, 900} {
		s.now = s.now.Add(time.Hour)
		s.next()
		waiting, _ := s.Queue.List()
		got := waiting[0].NotBefore.Sub(s.now)
		if low := want * time.Second; got < low || got > low+low/5+time.Second {
			t.Fatalf("waits %v, not about %v", got, low)
		}
	}
}

func TestExtractsAreSentInTheOrderTheyWereRead(t *testing.T) {
	s := sender(t)
	s.g.Uploads.Answer = always(503, "")
	s.kept("first")
	s.g.Uploads.Answer = nil
	s.kept("second") // the gateway answers again, and an older one waits
	if s.taken() != "" {
		t.Fatal("a later extract overtook an earlier one")
	}
	s.now = s.now.Add(time.Minute)
	s.next()
	s.next()
	if s.taken() != "first second" || s.waiting() != 0 {
		t.Fatalf("sent %q", s.taken())
	}
}

func TestARestartGoesOnFromTheLastPart(t *testing.T) {
	s := sender(t)
	broken := 3
	s.g.Uploads.Store = func(call string) int {
		if call == fmt.Sprintf("part %d", broken) {
			return fakegateway.NoAnswer
		}
		return 0
	}
	s.kept("0123456789abcdefgh") // breaks at part 3 of 5
	broken = 5
	s.reopen()
	s.now = s.now.Add(time.Minute)
	s.next() // breaks at part 5
	broken = 0
	s.reopen()
	s.now = s.now.Add(time.Minute)
	s.next()
	if s.taken() != "0123456789abcdefgh" {
		t.Fatalf("sent %q\n%s", s.taken(), s.log.String())
	}
	var parts []string
	for _, call := range s.g.Uploads.Calls() {
		if strings.HasPrefix(call, "part") || call == "create" {
			parts = append(parts, strings.TrimPrefix(call, "part "))
		}
	}
	if !slices.Equal(parts, []string{"create", "1", "2", "3", "3", "4", "5", "5"}) {
		t.Fatalf("sent the parts %v", parts)
	}
}

func TestAFinalRefusalRemovesTheExtractAndItsParts(t *testing.T) {
	s := sender(t)
	s.g.Uploads.Store = func(call string) int {
		if call == "part 2" {
			return fakegateway.NoAnswer
		}
		return 0
	}
	s.kept("0123456789")
	s.g.Uploads.Answer = func(call string) (int, string) {
		if call == "url 2" {
			return 422, ""
		}
		return 0, ""
	}
	s.now = s.now.Add(time.Minute)
	s.next()
	calls := s.g.Uploads.Calls()
	if s.waiting() != 0 || calls[len(calls)-1] != "abort" || !strings.Contains(s.log.String(), "level=ERROR") {
		t.Fatalf("%d wait, calls %v\n%s", s.waiting(), calls, s.log.String())
	}
	if _, err := s.upload("more rows"); err == nil || s.waiting() != 0 {
		t.Fatalf("a refused file was kept: %v", err)
	}
	if strings.Contains(s.log.String(), "sales.csv") || strings.Contains(s.log.String(), "signature") {
		t.Fatalf("the log holds a file name or an upload URL:\n%s", s.log.String())
	}
}

func TestAnExtractThatKeepsFailingHoldsUpOnlyItsOwnDataset(t *testing.T) {
	for name, fail := range map[string]func(*fakegateway.Uploads, int){
		"the gateway fails": func(u *fakegateway.Uploads, status int) { u.Answer = always(status, "") },
		"the store refuses": func(u *fakegateway.Uploads, status int) { u.Store = func(string) int { return status * 4 / 5 } },
	} {
		s := sender(t)
		s.g.Uploads.Answer = always(503, "")
		s.kept("bad")
		s.kept("newer")
		s.dataset = "items"
		s.kept("others")
		s.g.Uploads.Answer = nil
		fail(&s.g.Uploads, 500)
		for range maxFaults {
			s.now = s.now.Add(time.Hour)
			s.next()
		}
		s.g.Uploads.Answer, s.g.Uploads.Store = nil, nil
		s.next()
		s.next()
		if s.taken() != "others" || s.waiting() != 2 {
			t.Fatalf("%s: sent %q, %d wait\n%s", name, s.taken(), s.waiting(), s.log.String())
		}
		s.now = s.now.Add(time.Hour)
		s.next()
		s.next()
		if s.taken() != "others bad newer" {
			t.Fatalf("%s: sent %q", name, s.taken())
		}
	}
}

func TestAProcessWithTheCertificateBeforeSendsNothingOfTheNewAgent(t *testing.T) {
	s := sender(t)
	old := s.Agent
	other := fakegateway.Start(t)
	const tenant = "33333333-3333-4333-8333-333333333333"
	other.Names = tenant + ":" + fakegateway.AgentID
	other.Code = strings.Replace(other.Code, fakegateway.TenantID, tenant, 1)
	settings := config.Config{Gateway: other.Server.URL, CABundle: other.CABundle}
	if _, err := Enrol(context.Background(), s.Dir, settings, other.Code); err != nil {
		t.Fatal(err)
	}
	s.reopen()
	other.Uploads.Answer = always(503, "")
	s.kept("rows of the new tenant")
	s.now = s.now.Add(time.Minute)
	if _, err := old.sendNext(context.Background()); err != nil {
		t.Fatal(err)
	}
	if s.taken() != "" || s.waiting() != 1 {
		t.Fatalf("the process before sent %q, %d wait", s.taken(), s.waiting())
	}
	other.Uploads.Answer = nil
	s.next()
	if len(other.Uploads.Taken()) != 1 || s.waiting() != 0 {
		t.Fatalf("the new agent sent %v", other.Uploads.Taken())
	}
}

func TestAFileThatCannotBeReadIsNotKeptAndNotNamed(t *testing.T) {
	s := sender(t)
	path := filepath.Join(t.TempDir(), "client name.csv")
	if err := os.WriteFile(path, []byte("rows"), 0o600); err != nil {
		t.Fatal(err)
	}
	s.g.Uploads.Answer = func(call string) (int, string) {
		if call == "create" {
			_ = os.Truncate(path, 1)
		}
		return 0, ""
	}
	if _, err := s.Upload(context.Background(), path, "text/csv", "items"); err == nil || strings.Contains(err.Error(), "client") {
		t.Fatal(err)
	}
	if s.waiting() != 0 || strings.Contains(s.log.String(), "client") {
		t.Fatalf("%d wait\n%s", s.waiting(), s.log.String())
	}
}

func TestADroppedExtractLetsItsPartsGo(t *testing.T) {
	s := sender(t)
	s.g.Uploads.Store = func(call string) int {
		if call == "part 2" {
			return fakegateway.NoAnswer
		}
		return 0
	}
	s.kept("0123456789")
	s.now = s.now.Add(8 * 24 * time.Hour)
	s.next()
	calls := s.g.Uploads.Calls()
	if s.waiting() != 0 || calls[len(calls)-1] != "abort" || !strings.Contains(s.log.String(), "buffer.max_age_hours") {
		t.Fatalf("%d wait, calls %v\n%s", s.waiting(), calls, s.log.String())
	}
}

func TestARevokedAgentKeepsItsQueueAndANewOneStartsEmpty(t *testing.T) {
	s := sender(t)
	s.g.Uploads.Answer = always(503, "")
	s.kept("rows of the tenant before")
	s.g.Revoked = true
	s.now = s.now.Add(time.Minute)
	s.next()
	if s.waiting() != 1 {
		t.Fatal("a refused agent lost its queue")
	}
	other := fakegateway.Start(t)
	settings := config.Config{Gateway: other.Server.URL, CABundle: other.CABundle}
	if _, err := Enrol(context.Background(), s.Dir, settings, other.Code); err != nil {
		t.Fatal(err)
	}
	if s.waiting() != 0 {
		t.Fatal("extracts of the agent before would go to another tenant")
	}
}

func TestTheRunningAgentSendsWhatWaitsBesideItsHeartbeats(t *testing.T) {
	for range 50 {
		t.Run("again", sendsWhatWaitsBesideItsHeartbeats)
	}
}

func sendsWhatWaitsBesideItsHeartbeats(t *testing.T) {
	s := sender(t)
	s.g.Uploads.Answer = always(503, "")
	s.kept("rows")
	s.g.Uploads.Answer = nil
	s.now = s.now.Add(time.Minute)
	ctx, stop := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- s.Run(ctx) }()
	// Not until the gateway took it: an agent that stops before it read the answer keeps the extract, for its next run.
	for limit := time.Now().Add(30 * time.Second); s.waiting() != 0 && time.Now().Before(limit); {
		time.Sleep(10 * time.Millisecond)
	}
	stop()
	if err := <-done; err != nil || s.taken() != "rows" || s.waiting() != 0 {
		t.Fatalf("%v, sent %q, %d wait", err, s.taken(), s.waiting())
	}
}
