package source

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

// These tests need a PostgreSQL that may be written to, as its superuser: HORIZON_AGENT_TEST_POSTGRES is a URL such as
// postgres://postgres:test@127.0.0.1:55432/postgres?sslmode=disable. `ci` gives one (the job agent-databases).
const schema = "agent_test"

const setUp = `
DROP SCHEMA IF EXISTS agent_test CASCADE;
DROP ROLE IF EXISTS agent_reader; DROP ROLE IF EXISTS agent_writer; DROP ROLE IF EXISTS agent_blind;
DROP ROLE IF EXISTS agent_switcher; DROP ROLE IF EXISTS agent_clerk;
CREATE ROLE agent_reader LOGIN PASSWORD 'reader-secret'; CREATE ROLE agent_writer LOGIN PASSWORD 'reader-secret';
CREATE ROLE agent_blind LOGIN PASSWORD 'reader-secret';
CREATE ROLE agent_clerk; CREATE ROLE agent_switcher LOGIN NOINHERIT PASSWORD 'reader-secret' IN ROLE agent_clerk;
CREATE SCHEMA agent_test;
CREATE DOMAIN agent_test.code AS char(8);
CREATE TABLE agent_test."Orders" (
	"Item" agent_test.code, branch int, day date, day_text char(8), at timestamp, at_zone timestamptz,
	quantity numeric(14, 4), price float8, total numeric, whole_code numeric(9, 0), any_code numeric, flag char(1), done bool,
	changed timestamptz, serial bigint, picture bytea);
CREATE INDEX ON agent_test."Orders" (day);
INSERT INTO agent_test."Orders" VALUES
	('ab', 1, '2026-01-05', '20260105', '2026-01-05 10:00', '2026-01-05 10:00-03', 0.1, 0.5, 1, 7, 7, ' ', true, '2026-01-06 10:00Z', 1, 'x'),
	('ab', 1, '2026-01-11', '20260111', '2026-01-11 23:59:59', '2026-01-11 23:30-03', 0.2, 0.5, 2, 7, 7.0, ' ', true, '2026-01-12 10:00Z', 2, 'x'),
	('AB', 1, '2026-01-06', '20260106', '2026-01-06 10:00', '2026-01-06 10:00-03', 1, 1, 3, 7, 7, ' ', false, '2026-01-07 10:00Z', 3, 'x'),
	('ab', 2, '2026-01-12', '20260112', '2026-01-12 00:00', '2026-01-12 00:00-03', 4, 1, 4, 8, 8, NULL, NULL, '2026-01-13 10:00Z', 4, 'x'),
	('ab', 1, '2026-01-07', '20260107', '2026-01-07 10:00', '2026-01-07 10:00-03', 100, 1, 5, 7, 7, '*', true, '2026-01-20 10:00Z', 5, 'x'),
	('no day', 1, NULL, '        ', NULL, NULL, 9, 1, 6, 7, 7, ' ', true, NULL, 6, 'x'),
	('future', 1, '2026-01-08', '20260108', '2026-01-08 10:00', '2026-01-08 10:00-03', 5, 1, 7, 7, 7, ' ', true, now() + interval '1 year', 7, 'x');
CREATE VIEW agent_test.done_orders AS SELECT * FROM agent_test."Orders" WHERE done;
CREATE TABLE agent_test.odd (code numeric, amount float8, day text);
INSERT INTO agent_test.odd VALUES (1.5, 'NaN', '20260199');
GRANT USAGE ON SCHEMA agent_test TO agent_reader, agent_writer, agent_blind, agent_switcher;
GRANT SELECT ON ALL TABLES IN SCHEMA agent_test TO agent_reader, agent_writer, agent_switcher;
GRANT INSERT ON agent_test."Orders" TO agent_clerk;
CREATE INDEX ON agent_test."Orders" (day_text);
GRANT UPDATE (flag) ON agent_test."Orders" TO agent_writer;`

func database(t *testing.T) Source {
	t.Helper()
	url := os.Getenv("HORIZON_AGENT_TEST_POSTGRES")
	if url == "" {
		t.Skip("HORIZON_AGENT_TEST_POSTGRES is not set")
	}
	settings, err := pgx.ParseConfig(url)
	if err != nil {
		t.Fatal(err)
	}
	conn, err := pgx.ConnectConfig(context.Background(), settings)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(context.Background())
	if _, err := conn.Exec(context.Background(), setUp); err != nil {
		t.Fatal(err)
	}
	password, err := Protect("reader-secret")
	if err != nil {
		t.Fatal(err)
	}
	return Source{
		Name: "erp", Driver: PostgreSQL, Host: settings.Host, Port: int(settings.Port), Database: settings.Database,
		User: "agent_reader", Password: password, TLS: TLSOff,
		Tables: []Table{{Schema: schema, Name: "Orders"}, {Schema: schema, Name: "done_orders"}, {Schema: schema, Name: "odd"}, {Schema: schema, Name: "none"}},
	}
}

func ptr[T any](v T) *T { return &v }

func from(column string) plan.Column { return plan.Column{Kind: "column", Value: &column} }
func sum(column string) plan.Column  { return plan.Column{Kind: "sum", Value: &column} }

func sales() plan.Mapping {
	return plan.Mapping{
		Source: "erp", Dataset: "demand_history", Relation: plan.Relation{Schema: schema, Name: "Orders"},
		Columns: map[string]plan.Column{
			"item_code": from("Item"), "period_start": from("day"), "quantity": sum("quantity"),
			"observation_state": {Kind: "constant", Value: ptr("observed")},
		},
		Filters:   []plan.Filter{{Column: "flag", Op: "ne", Values: []any{"*"}}},
		Grain:     &plan.Grain{Keys: []string{"item_code"}, Bucket: "week"},
		Watermark: &plan.Watermark{Column: "changed", Kind: "time", Overlap: 24},
	}
}

func monday(day int) time.Time { return time.Date(2026, 1, day, 0, 0, 0, 0, time.UTC) }

func open(t *testing.T, s Source, m plan.Mapping) Reader {
	t.Helper()
	r, err := Connect(context.Background(), s, m)
	if err != nil {
		var failure *Failure
		if errors.As(err, &failure) {
			t.Fatal(err, failure.Detail())
		}
		t.Fatal(err)
	}
	t.Cleanup(r.Close)
	return r
}

func rows(t *testing.T, s Source, m plan.Mapping) []string {
	t.Helper()
	var all []string
	err := open(t, s, m).Rows(context.Background(), monday(5), monday(12), func(row []any) error {
		var parts []string
		for _, one := range row {
			if at, ok := one.(time.Time); ok {
				one = at.Format(time.DateOnly)
			}
			parts = append(parts, fmt.Sprint(one))
		}
		all = append(all, strings.Join(parts, " "))
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	slices.Sort(all)
	return all
}

func failure(t *testing.T, err error, code string) *Failure {
	t.Helper()
	var f *Failure
	if !errors.As(err, &f) || f.Code != code {
		t.Fatalf("the error is %v, not %s", err, code)
	}
	return f
}

func TestDatabaseGroupsWholePeriods(t *testing.T) {
	s := database(t)
	// Codes keep their case, lose the blanks at their end, and 0.1 + 0.2 is 0.3. The cancelled row is left out, and a null
	// flag is not one.
	want := []string{"AB 2026-01-05 1", "ab 2026-01-05 0.3", "ab 2026-01-12 4", "future 2026-01-05 5"}
	for name, change := range map[string]func(*plan.Mapping){
		"date":      func(*plan.Mapping) {},
		"timestamp": func(m *plan.Mapping) { m.Columns["period_start"] = from("at") },
		"with a zone": func(m *plan.Mapping) {
			m.Columns["period_start"], m.TimeZone = from("at_zone"), ptr("America/Sao_Paulo")
		},
		"text": func(m *plan.Mapping) { m.Columns["period_start"], m.TextDates = from("day_text"), true },
	} {
		m := sales()
		change(&m)
		if got := rows(t, s, m); !slices.Equal(got, want) {
			t.Errorf("%s: %v", name, got)
		}
	}
}

func TestDatabaseTypesOfCodesAndNumbers(t *testing.T) {
	s := database(t)
	for _, c := range []struct{ item, quantity, want string }{
		{"branch", "price", "1 2026-01-05 3"}, {"whole_code", "total", "7 2026-01-05 13"}, {"any_code", "branch", "7 2026-01-05 4"},
	} {
		m := sales()
		m.Columns["item_code"], m.Columns["quantity"] = from(c.item), sum(c.quantity)
		if got := rows(t, s, m); got[0] != c.want {
			t.Errorf("%v: %v", c, got)
		}
	}
	for name, change := range map[string]func(*plan.Mapping){
		"unsupported_type":      func(m *plan.Mapping) { m.Columns["item_code"] = from("price") },
		"unsupported_type ":     func(m *plan.Mapping) { m.Columns["item_code"] = from("picture") },
		"unsupported_type  ":    func(m *plan.Mapping) { m.Columns["quantity"] = sum("Item") },
		"unsupported_type   ":   func(m *plan.Mapping) { m.Columns["period_start"] = from("day_text") },
		"time_zone_required":    func(m *plan.Mapping) { m.Columns["period_start"] = from("at_zone") },
		"column_not_found":      func(m *plan.Mapping) { m.Columns["item_code"] = from("item") },
		"table_not_found":       func(m *plan.Mapping) { m.Relation.Name = "none" },
		"unsupported_watermark": func(m *plan.Mapping) { m.Watermark.Column = "Item" },
		"unsupported_filter":    func(m *plan.Mapping) { m.Filters[0].Values[0] = json.Number("1") },
	} {
		m := sales()
		change(&m)
		_, err := Connect(context.Background(), s, m)
		_ = failure(t, err, strings.TrimSpace(name))
	}
}

func TestDatabaseFilters(t *testing.T) {
	s := database(t)
	for _, c := range []struct {
		filter plan.Filter
		want   int
	}{
		{plan.Filter{Column: "flag", Op: "eq", Values: []any{""}}, 3}, // a blank char(1) is an empty text
		{plan.Filter{Column: "flag", Op: "is_null"}, 1},
		{plan.Filter{Column: "Item", Op: "in", Values: []any{"ab", "x' OR true --"}}, 2},
		{plan.Filter{Column: "branch", Op: "eq", Values: []any{json.Number("2")}}, 1},
		{plan.Filter{Column: "done", Op: "ne", Values: []any{"true"}}, 2},
	} {
		m := sales()
		m.Filters = []plan.Filter{c.filter}
		if got := rows(t, s, m); len(got) != c.want {
			t.Errorf("%v: %v", c.filter, got)
		}
	}
}

func TestDatabaseWatermark(t *testing.T) {
	s, ctx := database(t), context.Background()
	for _, c := range []struct {
		column, kind, mark string
		overlap            int
		since              string
		want               []time.Time
	}{
		{"changed", "time", "2026-01-20 10:00:00+00", 24, "2026-01-20 10:00:00+00", []time.Time{monday(5)}},
		{"changed", "time", "2026-01-20 10:00:00+00", 24 * 7, "2026-01-20 10:00:00+00", []time.Time{monday(5), monday(12)}},
		{"serial", "number", "7", 1, "5", []time.Time{monday(5), monday(12)}},
		{"serial", "number", "7", 0, "8", nil},
		{"day", "time", "2026-01-12", 0, "2026-01-12", []time.Time{monday(12)}},
		{"at", "time", "2026-01-12 00:00:00", 1, "", []time.Time{monday(5), monday(12)}},
	} {
		m := sales()
		m.TimeZone = ptr("UTC")
		m.Watermark = &plan.Watermark{Column: c.column, Kind: c.kind, Overlap: c.overlap}
		r := open(t, s, m)
		mark, err := r.Mark(ctx) // the row of next year is no mark
		if err != nil || mark != c.mark {
			t.Errorf("%s: the mark is %q, %v", c.column, mark, err)
		}
		got, err := r.Changed(ctx, c.since, monday(5), monday(12))
		slices.SortFunc(got, time.Time.Compare)
		future := c.kind == "time" && c.column == "changed" // it is above every mark, so its period is read each time
		want := c.want
		if future && !slices.ContainsFunc(want, monday(5).Equal) {
			want = append([]time.Time{monday(5)}, want...)
		}
		if err != nil || !slices.EqualFunc(got, want, time.Time.Equal) {
			t.Errorf("%s since %q: %v, %v", c.column, c.since, got, err)
		}
	}
}

func TestDatabaseUserMayOnlyRead(t *testing.T) {
	s := database(t)
	r := open(t, s, sales()).(*postgres)
	if _, err := r.tx.Exec(context.Background(), "CREATE TEMP TABLE x (y int)"); err == nil {
		t.Fatal("the transaction is not read-only")
	}
	var err error
	for _, user := range []string{"agent_writer", "agent_switcher"} { // the second one after a SET ROLE
		writer := s
		writer.User = user
		_, err = Connect(context.Background(), writer, sales())
		_ = failure(t, err, "source_can_write")
	}
	admin, _ := pgx.ParseConfig(os.Getenv("HORIZON_AGENT_TEST_POSTGRES"))
	super := s
	super.User = admin.User
	if super.Password, err = Protect(admin.Password); err != nil {
		t.Fatal(err)
	}
	_, err = Connect(context.Background(), super, sales())
	_ = failure(t, err, "source_can_write")
	blind := s
	blind.User = "agent_blind"
	if f := failure(t, Check(context.Background(), blind, s.Tables[0]), "query_failed"); f.Database != "42501" {
		t.Fatal(f)
	}
	if err := Check(context.Background(), s, Table{Schema: schema, Name: "Orders", Columns: []string{"Item"}}); err != nil {
		t.Fatal(err)
	}
}

func TestDatabaseListsBalancesAndViews(t *testing.T) {
	s := database(t)
	items := plan.Mapping{
		Dataset: "items", Relation: plan.Relation{Schema: schema, Name: "done_orders"},
		Columns: map[string]plan.Column{"item_code": from("Item"), "launch_date": from("day"), "unit_cost": from("price")},
		Filters: []plan.Filter{{Column: "serial", Op: "eq", Values: []any{json.Number("1")}}},
	}
	if got := rows(t, s, items); !slices.Equal(got, []string{"ab 2026-01-05 0.5"}) {
		t.Error(got)
	}
	balance := plan.Mapping{
		Dataset: "inventory_snapshot", Relation: plan.Relation{Schema: schema, Name: "Orders"},
		Columns: map[string]plan.Column{"item_code": from("Item"), "location_code": from("branch"), "on_hand": sum("quantity"), "snapshot_date": {Kind: "today"}},
		Grain:   &plan.Grain{Keys: []string{"item_code", "location_code"}, Bucket: "day"},
	}
	today := open(t, s, balance).Clock().Day.Format(time.DateOnly)
	if got := rows(t, s, balance); len(got) != 5 || got[1] != "ab 1 100.3 "+today {
		t.Error(got)
	}
}

func TestDatabaseTotalsAndIndexes(t *testing.T) {
	r := open(t, database(t), sales())
	totals, err := r.Totals(context.Background())
	if err != nil || len(totals) != 2 || totals[0].Rows != 5 || fmt.Sprint(totals[0].Sums["quantity"]) != "10.3" || !totals[1].Month.IsZero() {
		t.Fatalf("%v %v", totals, err)
	}
	slow, err := r.Slow(context.Background())
	if err != nil || !slices.Equal(slow, []string{"changed"}) {
		t.Fatalf("%v %v", slow, err)
	}
}

// TestDatabaseFailuresHoldNoSecret makes the driver fail in each way there is, and looks for the password, the address, the
// user, the query and the values in what may be logged.
func TestDatabaseFailuresHoldNoSecret(t *testing.T) {
	s := database(t)
	port, err := net.Listen("tcp", "127.0.0.1:0") // nothing answers there once it is closed
	if err != nil {
		t.Fatal(err)
	}
	free, _ := strconv.Atoi(port.Addr().String()[len("127.0.0.1:"):])
	_ = port.Close()
	odd := func(column string, target string) plan.Mapping {
		m := plan.Mapping{Dataset: "items", Relation: plan.Relation{Schema: schema, Name: "odd"}, Columns: map[string]plan.Column{target: from(column)}}
		m.TextDates = true
		return m
	}
	wrong := func(change func(*Source)) Source { one := s; change(&one); return one }
	secret, _ := Protect("wrong-secret")
	for name, c := range map[string]struct {
		source Source
		m      plan.Mapping
		code   string
	}{
		"password": {wrong(func(s *Source) { s.Password = secret }), sales(), "connection_failed"},
		"database": {wrong(func(s *Source) { s.Database = "secret_db" }), sales(), "connection_failed"},
		"port":     {wrong(func(s *Source) { s.Port = free }), sales(), "connection_failed"},
		"tls":      {wrong(func(s *Source) { s.TLS = TLSVerify }), sales(), "connection_failed"},
		"fraction": {s, odd("code", "item_code"), "query_failed"},
		"nan":      {s, odd("amount", "unit_cost"), "invalid_value"},
		"date":     {s, odd("day", "launch_date"), "query_failed"},
	} {
		r, err := Connect(context.Background(), c.source, c.m)
		if err == nil {
			err = r.Rows(context.Background(), monday(5), monday(12), func([]any) error { return nil })
			r.Close()
		}
		f := failure(t, err, c.code)
		for _, secret := range []string{"secret", "127.0.0.1", "agent_reader", "SELECT", "1.5", "20260199"} {
			if strings.Contains(f.Error(), secret) {
				t.Errorf("%s: %q holds %q", name, f.Error(), secret)
			}
		}
		if strings.Contains(f.Detail(), "reader-secret") || strings.Contains(f.Detail(), "wrong-secret") {
			t.Errorf("%s: the detail holds the password", name)
		}
	}
}

func TestDatabasePeriodsUseTheIndex(t *testing.T) {
	s, ctx := database(t), context.Background()
	for _, column := range []string{"day", "day_text"} {
		m := sales()
		m.Columns["period_start"], m.TextDates = from(column), column == "day_text"
		r := open(t, s, m).(*postgres)
		if _, err := r.tx.Exec(ctx, "SET LOCAL enable_seqscan = off"); err != nil { // the table is small
			t.Fatal(err)
		}
		query, args, err := r.rowsQuery(monday(5), monday(12))
		if err != nil {
			t.Fatal(err)
		}
		lines, err := r.tx.Query(ctx, "EXPLAIN "+query, args...)
		if err != nil {
			t.Fatal(err)
		}
		steps, err := pgx.CollectRows(lines, pgx.RowTo[string])
		if text := strings.Join(steps, "\n"); err != nil || !strings.Contains(text, "Index Cond") {
			t.Errorf("%s: %v\n%s", column, err, text)
		}
	}
}

func TestDatabaseStopsWithTheContext(t *testing.T) {
	r := open(t, database(t), sales()).(*postgres)
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	began := time.Now()
	_, err := r.tx.Exec(ctx, "SELECT pg_sleep(20)")
	if err = r.failed(ctx, "query_failed", err); !errors.Is(err, context.DeadlineExceeded) || time.Since(began) > 5*time.Second {
		t.Fatal(err, time.Since(began))
	}
}
