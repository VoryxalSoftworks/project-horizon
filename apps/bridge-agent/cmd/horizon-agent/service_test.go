package main

import (
	"io"
	"os"
	"path/filepath"
	"testing"
)

func TestOnlyWhatTheAgentKeepsIsRemovedAndOnlyWhenAsked(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "agent")
	for _, name := range []string{"agent.json", "identity.pem", "queue/1/file", "other.txt"} {
		path := filepath.Join(dir, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	left := func() int {
		entries, _ := os.ReadDir(dir)
		return len(entries)
	}
	if err := removeData([]string{"--data", dir}, io.Discard); err == nil || left() != 4 {
		t.Fatalf("it deleted without --yes: %v, %d left", err, left())
	}
	if err := removeData([]string{"--data", dir, "--yes"}, io.Discard); err != nil || left() != 1 {
		t.Fatalf("it left more than the file of somebody else, or that is gone: %v, %d left", err, left())
	}
	if err := os.Remove(filepath.Join(dir, "other.txt")); err != nil {
		t.Fatal(err)
	}
	if err := removeData([]string{"--data", dir, "--yes"}, io.Discard); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatal("the empty folder stayed")
	}
}
