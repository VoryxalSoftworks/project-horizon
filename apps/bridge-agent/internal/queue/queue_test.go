package queue

import (
	"bytes"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type fixture struct {
	*Queue
	t    *testing.T
	data string
	now  time.Time
	log  bytes.Buffer
}

func open(t *testing.T, maxBytes int64) *fixture {
	t.Helper()
	f := &fixture{t: t, data: t.TempDir(), now: time.Date(2026, 12, 27, 12, 0, 0, 0, time.UTC)}
	f.Queue = New(f.data, maxBytes, 48*time.Hour, slog.New(slog.NewTextHandler(&f.log, nil)))
	f.Now = func() time.Time { return f.now }
	return f
}

func (f *fixture) add(content string) ([]Extract, error) {
	f.t.Helper()
	source := filepath.Join(f.t.TempDir(), "client name.csv")
	if err := os.WriteFile(source, []byte(content), 0o600); err != nil {
		f.t.Fatal(err)
	}
	f.now = f.now.Add(time.Hour)
	return f.Add(source, Extract{Dataset: "demand_history", ContentType: "text/csv", Name: "client name.csv", Size: int64(len(content))})
}

func (f *fixture) contents() string {
	f.t.Helper()
	waiting, err := f.List()
	if err != nil {
		f.t.Fatal(err)
	}
	var found []string
	for _, e := range waiting {
		data, err := os.ReadFile(e.File().Path) // #nosec G304 -- the test's own folder
		if err != nil {
			f.t.Fatal(err)
		}
		found = append(found, string(data))
	}
	return strings.Join(found, " ")
}

func TestExtractsWaitInTheOrderTheyWereReadAcrossARestart(t *testing.T) {
	f := open(t, 100)
	for _, content := range []string{"first", "second", "third"} {
		if _, err := f.add(content); err != nil {
			t.Fatal(err)
		}
		f.now = f.now.Add(-2 * time.Hour) // a clock that is set back changes no order
	}
	waiting, _ := f.List()
	waiting[0].Progress.ETags = []string{"a"}
	if err := f.Save(&waiting[0]); err != nil {
		t.Fatal(err)
	}
	f.Queue = New(f.data, 100, 48*time.Hour, slog.New(slog.DiscardHandler))
	if got := f.contents(); got != "first second third" {
		t.Fatal(got)
	}
	again, _ := f.List()
	if e := again[0]; len(e.Progress.ETags) != 1 || e.Name != "client name.csv" || e.Dataset != "demand_history" {
		t.Fatalf("%+v", e)
	}
	if err := f.Remove(&again[1]); err != nil || f.contents() != "first third" {
		t.Fatal(err, f.contents())
	}
}

func TestAFullQueueDropsTheOldestFirstAndSaysSo(t *testing.T) {
	f := open(t, 12)
	for _, content := range []string{"aaaaa", "bbbbb"} {
		if dropped, err := f.add(content); err != nil || dropped != nil {
			t.Fatal(dropped, err)
		}
	}
	missing := Extract{Dataset: "demand_history", Size: 5}
	if _, err := f.Add(filepath.Join(f.data, "missing"), missing); err == nil || f.contents() != "aaaaa bbbbb" {
		t.Fatal("a copy that failed cost another extract", err, f.contents())
	}
	short := filepath.Join(f.data, "short")
	if err := os.WriteFile(short, []byte("cc"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := f.Add(short, missing); err == nil || f.contents() != "aaaaa bbbbb" {
		t.Fatal("a copy that failed cost another extract", err, f.contents())
	}
	dropped, err := f.add("ccccc")
	if err != nil || len(dropped) != 1 || f.contents() != "bbbbb ccccc" {
		t.Fatal(dropped, err, f.contents())
	}
	line := f.log.String()
	for _, part := range []string{"level=WARN", "extract dropped", "buffer.max_mb", dropped[0].ID, "demand_history", "bytes=5", "age=2h0m0s"} {
		if !strings.Contains(line, part) {
			t.Errorf("the log line has no %q: %s", part, line)
		}
	}
	if strings.Contains(line, "client name") || strings.Contains(line, "aaaaa") {
		t.Errorf("the log line holds customer data: %s", line)
	}
}

func TestAnExtractThatWaitedTooLongIsDropped(t *testing.T) {
	f := open(t, 100)
	for _, content := range []string{"old", "new"} {
		if _, err := f.add(content); err != nil {
			t.Fatal(err)
		}
	}
	f.now = f.now.Add(47*time.Hour + time.Minute)
	dropped, err := f.Trim()
	if err != nil || len(dropped) != 1 || f.contents() != "new" || !strings.Contains(f.log.String(), "buffer.max_age_hours") {
		t.Fatal(dropped, err, f.contents(), f.log.String())
	}
}

func TestAnExtractLargerThanTheQueueDropsNothing(t *testing.T) {
	f := open(t, 8)
	if _, err := f.add("small"); err != nil {
		t.Fatal(err)
	}
	if _, err := f.add("too large"); !errors.Is(err, ErrTooLarge) || f.contents() != "small" {
		t.Fatal(err, f.contents())
	}
}

func TestWhatACrashLeftIsNoExtractAndGoes(t *testing.T) {
	f := open(t, 100)
	if _, err := f.add("whole"); err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(f.data, "queue")
	half := filepath.Join(dir, ".tmp-half")
	broken := filepath.Join(dir, "20260101T000000.000000000-00000000")
	for _, path := range []string{half, broken} {
		if err := os.Mkdir(path, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(path, "extract"), []byte("rows"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	f.now = time.Now()
	if _, err := f.Trim(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(half); err != nil {
		t.Fatal("a copy that may still be made was removed")
	}
	if _, err := os.Stat(broken); err == nil {
		t.Fatal("an extract without its state stays")
	}
	f.now = f.now.Add(25 * time.Hour)
	if _, err := f.Trim(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(half); err == nil {
		t.Fatal("what a crash left stays")
	}
}

func TestADroppedExtractCannotBeSaved(t *testing.T) {
	f := open(t, 100)
	if _, err := f.add("rows"); err != nil {
		t.Fatal(err)
	}
	waiting, _ := f.List()
	if err := f.Remove(&waiting[0]); err != nil {
		t.Fatal(err)
	}
	if err := f.Save(&waiting[0]); !errors.Is(err, os.ErrNotExist) {
		t.Fatal(err)
	}
	if err := f.Remove(&waiting[0]); err != nil {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(filepath.Join(f.data, "queue"))
	if err != nil || len(entries) != 0 {
		t.Fatal(entries, err)
	}
	if err := Forget(f.data); err != nil {
		t.Fatal(err)
	}
}

// The running agent saves how far an extract got while a command lists the queue.
func TestTwoProcessesUseTheQueueAtOnce(t *testing.T) {
	f := open(t, 1000)
	if _, err := f.add("rows"); err != nil {
		t.Fatal(err)
	}
	waiting, _ := f.List()
	stop, done := make(chan struct{}), make(chan error, 1)
	go func() {
		other := New(f.data, 1000, 48*time.Hour, slog.New(slog.DiscardHandler))
		for {
			select {
			case <-stop:
				done <- nil
				return
			default:
			}
			if found, err := other.List(); err != nil || len(found) != 1 {
				done <- fmt.Errorf("%d found: %w", len(found), err)
				return
			}
		}
	}()
	for n := range 200 {
		waiting[0].Failures = n
		if err := f.Save(&waiting[0]); err != nil {
			t.Fatal(err)
		}
	}
	close(stop)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}
