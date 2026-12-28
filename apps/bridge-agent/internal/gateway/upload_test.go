package gateway_test

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/agent"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/fakegateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
)

const content = "0123456789abcdefgh" // 5 parts of 4 bytes, the last one of 2

func client(t *testing.T) (*fakegateway.Gateway, *gateway.Client, gateway.File) {
	t.Helper()
	polls, above := gateway.PollEvery, gateway.PartsAbove
	gateway.PollEvery, gateway.PartsAbove = time.Millisecond, 8
	t.Cleanup(func() { gateway.PollEvery, gateway.PartsAbove = polls, above })
	g := fakegateway.Start(t)
	dir := t.TempDir()
	if _, err := agent.Enrol(context.Background(), dir, config.Config{Gateway: g.Server.URL, CABundle: g.CABundle}, g.Code); err != nil {
		t.Fatal(err)
	}
	a, err := agent.Open(dir, "1.0.0", slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	return g, a.Client, file(t, content)
}

func file(t *testing.T, content string) gateway.File {
	t.Helper()
	path := filepath.Join(t.TempDir(), "sales.csv")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	f, _, err := gateway.Describe(path, "text/csv", "demand_history")
	if err != nil {
		t.Fatal(err)
	}
	return f
}

func nothing() error { return nil }

func TestALargeFileGoesInPartsAndASmallOneWhole(t *testing.T) {
	g, c, large := client(t)
	small := file(t, "small")
	for _, f := range []gateway.File{large, small} {
		if _, err := c.Send(context.Background(), f, &gateway.Progress{}, nothing); err != nil {
			t.Fatal(err)
		}
	}
	want := []string{"create", "url 1", "part 1", "url 2", "part 2", "url 3", "part 3", "url 4", "part 4", "url 5", "part 5",
		"complete", "ingest", "create", "whole", "complete", "ingest"}
	if got := g.Uploads.Calls(); !slices.Equal(got, want) {
		t.Fatalf("calls %v", got)
	}
	if got := g.Uploads.Taken(); !slices.Equal(got, []string{"demand_history: " + content, "demand_history: small"}) {
		t.Fatalf("ingested %v", got)
	}
}

func TestABrokenTransferGoesOnFromTheLastPart(t *testing.T) {
	g, c, f := client(t)
	g.Uploads.Store = func(call string) int {
		if call == "part 3" {
			return fakegateway.NoAnswer
		}
		return 0
	}
	var progress gateway.Progress
	saves := 0
	_, err := c.Send(context.Background(), f, &progress, func() error { saves++; return nil })
	if _, later := gateway.Later(err); !later || len(progress.ETags) != 2 || saves != 3 {
		t.Fatalf("%v, %d parts, saved %d times", err, len(progress.ETags), saves)
	}
	if strings.Contains(err.Error(), "signature") {
		t.Fatalf("the error holds the URL, which is a credential: %v", err)
	}
	g.Uploads.Store = nil
	before := len(g.Uploads.Calls())
	if _, err := c.Send(context.Background(), f, &progress, nothing); err != nil {
		t.Fatal(err)
	}
	want := []string{"url 3", "part 3", "url 4", "part 4", "url 5", "part 5", "complete", "ingest"}
	if got := g.Uploads.Calls()[before:]; !slices.Equal(got, want) {
		t.Fatalf("after the break: %v", got)
	}
	if got := g.Uploads.Taken(); len(got) != 1 || got[0] != "demand_history: "+content {
		t.Fatalf("ingested %v", got)
	}
}

func TestAnUploadThatCannotBeResumedStartsOverOnce(t *testing.T) {
	for name, end := range map[string]func(*fakegateway.Gateway, *gateway.Progress){
		"the store lost the parts": func(g *fakegateway.Gateway, _ *gateway.Progress) { g.Uploads.Lose() },
		"the gateway forgot it":    func(_ *fakegateway.Gateway, p *gateway.Progress) { p.UploadID = "99" },
		"it is not the same parts": func(_ *fakegateway.Gateway, p *gateway.Progress) { p.ETags[0] = `"other"` },
		"it is too old":            func(g *fakegateway.Gateway, _ *gateway.Progress) { g.Uploads.Expire() },
	} {
		g, c, f := client(t)
		g.Uploads.Store = func(call string) int {
			if call == "part 3" {
				return http.StatusInternalServerError
			}
			return 0
		}
		var progress gateway.Progress
		if _, err := c.Send(context.Background(), f, &progress, nothing); err == nil {
			t.Fatalf("%s: sent", name)
		}
		g.Uploads.Store = nil
		end(g, &progress)
		if _, err := c.Send(context.Background(), f, &progress, nothing); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if got := g.Uploads.Taken(); len(got) != 1 || got[0] != "demand_history: "+content {
			t.Fatalf("%s: ingested %v", name, got)
		}
	}
}

func TestAWholeFileKeepsItsURLWhileItWorks(t *testing.T) {
	g, c, _ := client(t)
	f := file(t, "small")
	for _, one := range []struct {
		name     string
		status   int
		lifetime time.Duration
		creates  int
	}{
		{"the link broke", fakegateway.NoAnswer, time.Hour, 1},
		{"it arrived and the answer did not", fakegateway.Lost, time.Hour, 1},
		{"the URL ended", fakegateway.NoAnswer, 0, 2},
	} {
		before := len(g.Uploads.Calls())
		g.Uploads.Lifetime = one.lifetime
		if one.lifetime == 0 {
			g.Uploads.Lifetime = 200 * time.Millisecond
		}
		g.Uploads.Store = func(string) int { return one.status }
		var progress gateway.Progress
		if _, err := c.Send(context.Background(), f, &progress, nothing); err == nil {
			t.Fatalf("%s: sent", one.name)
		}
		if one.lifetime == 0 {
			time.Sleep(250 * time.Millisecond)
			g.Uploads.Lifetime = time.Hour
		}
		g.Uploads.Store = nil
		if _, err := c.Send(context.Background(), f, &progress, nothing); err != nil {
			t.Fatalf("%s: %v", one.name, err)
		}
		creates := 0
		for _, call := range g.Uploads.Calls()[before:] {
			if call == "create" {
				creates++
			}
		}
		if creates != one.creates {
			t.Fatalf("%s: asked for %d uploads", one.name, creates)
		}
	}
}

func TestLaterTellsWhatSendingAgainCanChange(t *testing.T) {
	problem := func(status int, code string) error {
		return fmt.Errorf("ask: %w", &gateway.Problem{Status: status, Code: code, RetryAfter: time.Minute})
	}
	for _, one := range []struct {
		err   error
		later bool
	}{
		{problem(429, "quota_exceeded"), true},
		{problem(503, "gateway_overloaded"), true},
		{problem(500, "internal_error"), true},
		{problem(502, ""), true},
		{problem(403, ""), true}, // a proxy's answer, not the gateway's
		{problem(401, "agent_refused"), true},
		{&gateway.LakeProblem{Status: 403}, true},
		{errors.New("connection reset"), true},
		{problem(404, "mapping_not_found"), false},
		{problem(422, "unsupported_file"), false},
		{&gateway.Rejection{Code: "empty"}, false},
		{fs.ErrNotExist, false},
		{nil, false},
	} {
		if _, later := gateway.Later(one.err); later != one.later {
			t.Errorf("%v: %v", one.err, later)
		}
	}
	if asked, _ := gateway.Later(problem(429, "quota_exceeded")); asked != time.Minute {
		t.Errorf("the wait asked for is %v", asked)
	}
}

// A store that refuses closes the connection without reading the file. The agent has to see the answer, and not only a
// broken connection, or it would try the same dead URL again and again.
func TestARefusalIsSeenWhileALargeFileIsSent(t *testing.T) {
	g, c, _ := client(t)
	gateway.PartsAbove = 32 << 20
	large := file(t, strings.Repeat("0123456789abcdef", 1<<20))
	for range 3 {
		g.Uploads.Lifetime = 0
		progress := gateway.Progress{}
		_, err := c.Send(context.Background(), large, &progress, nothing)
		var refused *gateway.LakeProblem
		if !errors.As(err, &refused) || refused.Status != http.StatusForbidden {
			t.Fatalf("the refusal was not seen: %v", err)
		}
		g.Uploads.Lifetime = time.Hour
		if _, err := c.Send(context.Background(), large, &progress, nothing); err != nil {
			t.Fatal(err)
		}
	}
}
