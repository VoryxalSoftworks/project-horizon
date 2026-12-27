package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestTheBufferIsBoundedByTheSettings(t *testing.T) {
	for _, one := range []struct {
		buffer string
		bytes  int64
		age    time.Duration
		fails  bool
	}{
		{``, 5 << 30, 7 * 24 * time.Hour, false},
		{`, "buffer": {"max_mb": 100}`, 100 << 20, 7 * 24 * time.Hour, false},
		{`, "buffer": {"max_mb": 1, "max_age_hours": 2}`, 1 << 20, 2 * time.Hour, false},
		{`, "buffer": {"max_mb": -1}`, 0, 0, true},
		{`, "buffer": {"max_age_hours": 100000}`, 0, 0, true},
	} {
		dir := t.TempDir()
		data := `{"gateway": "https://agents.example"` + one.buffer + `}`
		if err := os.WriteFile(filepath.Join(dir, File), []byte(data), 0o600); err != nil {
			t.Fatal(err)
		}
		c, err := Load(dir)
		if one.fails {
			if err == nil || !strings.Contains(err.Error(), "buffer") {
				t.Errorf("%s: %v", one.buffer, err)
			}
			continue
		}
		if err != nil || c.Buffer.Bytes() != one.bytes || c.Buffer.Age() != one.age {
			t.Errorf("%s: %v %d %v", one.buffer, err, c.Buffer.Bytes(), c.Buffer.Age())
		}
	}
}
