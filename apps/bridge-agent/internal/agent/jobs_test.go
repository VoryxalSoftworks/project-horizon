package agent

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/extract"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/fakegateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/source"
)

const mappingID = "00000000-0000-0000-0000-000000000001"

func jobs(t *testing.T) (*sending, gateway.File) {
	t.Helper()
	settle, wait := settleEvery, jobWait
	settleEvery, jobWait = time.Millisecond, time.Millisecond
	t.Cleanup(func() { settleEvery, jobWait = settle, wait })
	s := sender(t)
	path := filepath.Join(t.TempDir(), "x.parquet")
	if err := os.WriteFile(path, []byte("rows"), 0o600); err != nil {
		t.Fatal(err)
	}
	file, _, err := gateway.Describe(path, "application/vnd.apache.parquet", "demand_history")
	if err != nil {
		t.Fatal(err)
	}
	file.Job = &gateway.Job{MappingID: mappingID, Version: 3, Window: &gateway.Window{First: "2026-01-05", Last: "2026-01-12"}}
	return s, file
}

func stopped(err error) string {
	var stop *extract.Stop
	if errors.As(err, &stop) {
		return fmt.Sprintf("%s %v", stop.Code, stop.Passing)
	}
	return fmt.Sprint(err)
}

func TestAJobWaitsUntilItsBatchHasEnded(t *testing.T) {
	for _, c := range []struct {
		statuses string
		want     string
	}{
		{"staging staged validated committed", "<nil>"},
		{"staging quarantined", "batch_quarantined false"},
		{"failed", "batch_failed false"},
	} {
		s, file := jobs(t)
		s.g.Uploads.Statuses = strings.Fields(c.statuses)
		var began []string
		err := jobSender{s.Agent}.Send(context.Background(), file, func(id string) error {
			if len(s.g.Uploads.Taken()) > 0 {
				t.Error("the upload was ingested before the job knew of it")
			}
			began = append(began, id)
			return nil
		})
		if stopped(err) != c.want || !slices.Equal(began, []string{"1"}) {
			t.Errorf("%s: %v, %v", c.statuses, err, began)
		}
		want := fmt.Sprintf("map[mapping_id:%s version:3 window:map[first:2026-01-05 last:2026-01-12]]", mappingID)
		if got := fmt.Sprint(s.g.Uploads.Jobs...); got != want {
			t.Errorf("the batch names %s", got)
		}
	}
}

func TestAJobIsSentAgainWhileTheGatewayIsBusy(t *testing.T) {
	s, file := jobs(t)
	busy := 3
	s.g.Uploads.Answer = func(string) (int, string) {
		if busy--; busy >= 0 {
			return 503, ""
		}
		return 0, ""
	}
	if err := (jobSender{s.Agent}).Send(context.Background(), file, func(string) error { return nil }); err != nil {
		t.Fatal(err)
	}
	s.g.Uploads.Answer = always(429, "7200") // the quota of the day
	err := jobSender{s.Agent}.Send(context.Background(), file, func(string) error { return nil })
	var stop *extract.Stop
	if stopped(err) != "gateway_unavailable true" || !errors.As(err, &stop) || stop.After != 2*time.Hour {
		t.Fatal(err)
	}
	s.g.Uploads.Answer = always(409, "")
	if err := (jobSender{s.Agent}).Send(context.Background(), file, func(string) error { return nil }); stopped(err) != "test_refusal false" {
		t.Fatal(err)
	}
	if s.waiting() != 0 {
		t.Fatal("a job's file went to the queue")
	}
}

func TestABatchFromBeforeARestartIsWaitedFor(t *testing.T) {
	s, file := jobs(t)
	if err := (jobSender{s.Agent}).Send(context.Background(), file, func(string) error { return nil }); err != nil {
		t.Fatal(err)
	}
	s.g.Uploads.Statuses = []string{"staged", "committed"}
	if there, err := (jobSender{s.Agent}).Resume(context.Background(), "1", file); !there || err != nil {
		t.Fatal(there, err)
	}
	if there, err := (jobSender{s.Agent}).Resume(context.Background(), "unknown", file); there || err != nil {
		t.Fatal(there, err)
	}
	s.g.Uploads.Answer = always(503, "")
	if _, err := (jobSender{s.Agent}).Resume(context.Background(), "1", file); stopped(err) != "gateway_unavailable true" {
		t.Fatal(err)
	}
}

func TestAHeartbeatSaysHowTheJobsWent(t *testing.T) {
	s, _ := jobs(t)
	minutes := 60
	job := plan.Job{MappingID: mappingID, Version: 1, Approval: 1, Mapping: plan.Mapping{Source: "erp", Dataset: "items", Schedule: plan.Schedule{EveryMinutes: &minutes}}}
	runner := &extract.Runner{Dir: s.Dir, Owner: s.owner, Open: source.Connect, Sender: jobSender{s.Agent}, Log: s.Log, Now: time.Now}

	s.g.Uploads.Answer = always(503, "")
	s.dataset = "items"
	s.kept("read before")
	if s.runDue(context.Background(), runner, []plan.Job{job}) {
		t.Fatal("the job overtook a waiting file of its dataset")
	}
	s.g.Uploads.Answer = nil
	s.now = s.now.Add(time.Hour)
	s.next()
	if !s.runDue(context.Background(), runner, []plan.Job{job}) || s.runDue(context.Background(), runner, []plan.Job{job}) {
		t.Fatal("the job did not run once")
	}
	next := time.Now().Add(time.Hour)
	for range 2 {
		if err := s.Tick(context.Background(), &next); err != nil {
			t.Fatal(err)
		}
	}
	if len(s.g.Jobs) != 1 || !strings.Contains(fmt.Sprint(s.g.Jobs[0]), "code:source_unknown") {
		t.Fatal(s.g.Jobs)
	}
	s.reopen()
	s.lastReports([]plan.Job{job}) // the heartbeat after a restart says it again
	if err := s.Tick(context.Background(), &next); err != nil || len(s.g.Jobs) != 2 {
		t.Fatal(err, s.g.Jobs)
	}
}

func TestANewEnrolmentForgetsWhatWasRead(t *testing.T) {
	g := fakegateway.Start(t)
	a := enrolled(t, g)
	for _, folder := range []string{"jobs", extract.WorkFolder} {
		if err := os.MkdirAll(filepath.Join(a.Dir, folder), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	other := fakegateway.Start(t)
	a.Settings.Gateway, a.Settings.CABundle = other.Server.URL, other.CABundle
	if _, err := Enrol(context.Background(), a.Dir, a.Settings, other.Code); err != nil {
		t.Fatal(err)
	}
	for _, folder := range []string{"jobs", extract.WorkFolder} {
		if _, err := os.Stat(filepath.Join(a.Dir, folder)); err == nil {
			t.Errorf("%s was left", folder)
		}
	}
}
