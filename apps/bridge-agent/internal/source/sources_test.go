package source

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

func valid(t *testing.T) Source {
	password, err := Protect("a secret")
	if err != nil {
		t.Fatal(err)
	}
	return Source{
		Name: "erp", Driver: PostgreSQL, Host: "db", Port: 5432, Database: "erp", User: "reader", Password: password, TLS: TLSVerify,
		Tables: []Table{{Schema: "public", Name: "orders", Columns: []string{"item", "day"}}, {Schema: "public", Name: "stock"}},
	}
}

func TestSourcesAreKeptOnThisMachine(t *testing.T) {
	dir := t.TempDir()
	if none, err := Load(dir); err != nil || none != nil {
		t.Fatal(none, err)
	}
	if err := Save(dir, []Source{valid(t)}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(dir, File)) // #nosec G304 -- a test
	if err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS == "windows" && strings.Contains(string(data), "a secret") {
		t.Fatal("the password is in the file")
	}
	if info, _ := os.Stat(filepath.Join(dir, File)); runtime.GOOS != "windows" && info.Mode().Perm() != 0o600 {
		t.Fatal(info.Mode())
	}
	sources, err := Load(dir)
	if err != nil {
		t.Fatal(err)
	}
	if password, err := sources[0].password(); err != nil || password != "a secret" {
		t.Fatal(password, err)
	}
	if err := os.WriteFile(filepath.Join(dir, File), []byte(`[{"password": secret-text}]`), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := Load(dir); err == nil || strings.Contains(err.Error(), "secret-text") {
		t.Fatal(err)
	}
}

func TestThePasswordMayBeAFile(t *testing.T) {
	s := valid(t)
	s.Password, s.PasswordFile = "", filepath.Join(t.TempDir(), "password")
	if err := os.WriteFile(s.PasswordFile, []byte("from a file\r\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if password, err := s.password(); err != nil || password != "from a file" {
		t.Fatal(password, err)
	}
}

func TestOnlyWhatTheMachineListsIsRead(t *testing.T) {
	s := valid(t)
	read := func(table string, columns ...string) error {
		m := plan.Mapping{Relation: plan.Relation{Schema: "public", Name: table}, Columns: map[string]plan.Column{}}
		for _, one := range columns {
			m.Filters = append(m.Filters, plan.Filter{Column: one, Op: "is_null"})
		}
		return s.Allows(m)
	}
	for _, c := range []struct {
		err  error
		code string
	}{
		{read("orders", "item", "day"), ""}, {read("stock", "anything"), ""},
		{read("orders", "salary"), "column_not_allowed"}, {read("payroll", "item"), "table_not_allowed"}, {read("Orders", "item"), "table_not_allowed"},
	} {
		var f *Failure
		if code := ""; errors.As(c.err, &f) {
			if code = f.Code; code != c.code {
				t.Error(code, c.code)
			}
		} else if c.code != "" || c.err != nil {
			t.Error(c.err, c.code)
		}
	}
}

func TestHours(t *testing.T) {
	at := func(hour int) time.Time { return time.Date(2026, 3, 4, hour, 30, 0, 0, time.Local) }
	day, night := Source{Hours: "08:00-18:00"}, Source{Hours: "22:00-05:00"}
	if !day.Open(at(8)) || day.Open(at(18)) || !night.Open(at(23)) || !night.Open(at(4)) || night.Open(at(5)) || !(Source{}).Open(at(1)) {
		t.Fatal("the hours are not kept")
	}
}

func TestASourceIsChecked(t *testing.T) {
	for name, change := range map[string]func(*Source){
		"name": func(s *Source) { s.Name = "ERP 1" }, "driver": func(s *Source) { s.Driver = "mysql" }, "port": func(s *Source) { s.Port = 0 },
		"tls": func(s *Source) { s.TLS = "" }, "no table": func(s *Source) { s.Tables = nil }, "hours": func(s *Source) { s.Hours = "night" },
		"table": func(s *Source) { s.Tables[0].Name = `x"; DROP` }, "two passwords": func(s *Source) { s.PasswordFile = "x" },
	} {
		s := valid(t)
		if change(&s); s.Validate() == nil {
			t.Errorf("%s was taken", name)
		}
	}
	if _, err := ParseTable("public.orders:item,day"); err != nil {
		t.Error(err)
	}
	for _, text := range []string{"orders", "public.orders:", "public.or ders", "a.b.c"} {
		if _, err := ParseTable(text); err == nil {
			t.Errorf("%q was taken", text)
		}
	}
}

// The backend's tests compare the same file with the datasets' contracts.
func TestTheKindsAreTheOnesOfTheContracts(t *testing.T) {
	data, err := os.ReadFile("testdata/columns.json")
	if err != nil {
		t.Fatal(err)
	}
	var known struct{ Date, Number []string }
	if err := json.Unmarshal(data, &known); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(known.Date, dates) || !slices.Equal(known.Number, numbers) {
		t.Fatal("testdata/columns.json and reader.go differ")
	}
}

func TestOnlyAPassingFailureIsTriedAgainSoon(t *testing.T) {
	for _, c := range []struct {
		code, database string
		soon           bool
	}{
		{"connection_failed", "", true}, {"connection_failed", "57P03", true}, {"connection_failed", "28P01", false},
		{"query_failed", "", true}, {"query_failed", "55P03", true}, {"query_failed", "57P01", true},
		{"query_failed", "57014", false}, {"query_failed", "42501", false}, {"query_failed", "22P02", false}, {"source_can_write", "", false},
	} {
		if f := (&Failure{Code: c.code, Database: c.database}); f.Passing() != c.soon {
			t.Errorf("%v: %v", f, f.Passing())
		}
	}
}
