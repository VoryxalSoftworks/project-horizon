package source

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"math"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

const (
	connectTimeout = 15 * time.Second
	// QueryLimit is the longest that one query may take on the customer's database.
	QueryLimit = 30 * time.Minute
	lockLimit  = 5 * time.Second
)

// postgres reads one mapping in one read-only transaction of one connection, with one query at a time.
type postgres struct {
	conn    *pgx.Conn
	tx      pgx.Tx
	secret  string
	mapping plan.Mapping
	types   map[string]pgType
	clock   Clock
	columns []Column
}

// pgType is a column's type, without the domain around it.
type pgType struct {
	name  string
	scale int // of a numeric; -1: not declared
}

func connectPostgres(ctx context.Context, s Source, m plan.Mapping) (*postgres, error) {
	password, err := s.password()
	if err != nil {
		return nil, &Failure{Code: "password_unreadable", cause: err}
	}
	p := &postgres{secret: password, mapping: m, columns: Columns(m)}
	settings, err := p.settings(s, password)
	if err != nil {
		return nil, err
	}
	if p.conn, err = pgx.ConnectConfig(ctx, settings); err != nil {
		return nil, p.failed(ctx, "connection_failed", err)
	}
	if err := p.begin(ctx); err != nil {
		p.Close()
		return nil, err
	}
	return p, nil
}

func (p *postgres) settings(s Source, password string) (*pgx.ConnConfig, error) {
	// Only what the source says counts: every field that the environment (PGHOST, PGOPTIONS, …) may have set is replaced.
	settings, err := pgx.ParseConfig("sslmode=disable")
	if err != nil {
		return nil, &Failure{Code: "connection_failed", cause: errors.New("the PG… variables of this machine are not valid")}
	}
	settings.Host, settings.Port = s.Host, uint16(s.Port) // #nosec G115 -- Validate checked the range
	settings.Database, settings.User, settings.Password = s.Database, s.User, password
	settings.Fallbacks, settings.ConnectTimeout = nil, connectTimeout
	settings.RuntimeParams = map[string]string{"application_name": "horizon-agent"}
	settings.DefaultQueryExecMode = pgx.QueryExecModeExec // no prepared statement, which a connection pooler could lose
	if s.TLS != TLSOff {
		settings.TLSConfig = &tls.Config{
			ServerName: s.Host, MinVersion: tls.VersionTLS12,
			InsecureSkipVerify: s.TLS == TLSUnverified, //nolint:gosec // G402: a choice made on the customer's machine
		}
		if s.CAFile != "" {
			data, err := os.ReadFile(s.CAFile)
			roots := x509.NewCertPool()
			if err != nil || !roots.AppendCertsFromPEM(data) {
				return nil, &Failure{Code: "connection_failed", cause: errors.New("the CA file has no certificate that can be read")}
			}
			settings.TLSConfig.RootCAs = roots
		}
	} else {
		settings.TLSConfig = nil
	}
	return settings, nil
}

// begin opens the snapshot, looks everything up in the catalogue, and refuses a user that could write.
func (p *postgres) begin(ctx context.Context) error {
	tx, err := p.conn.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly})
	if err != nil {
		return p.failed(ctx, "connection_failed", err)
	}
	p.tx = tx
	limits := [][2]string{
		{"statement_timeout", fmt.Sprint(QueryLimit.Milliseconds())}, {"lock_timeout", fmt.Sprint(lockLimit.Milliseconds())},
		{"max_parallel_workers_per_gather", "0"}, {"DateStyle", "ISO, YMD"},
	}
	if p.mapping.TimeZone != nil {
		limits = append(limits, [2]string{"TimeZone", *p.mapping.TimeZone})
	}
	for _, one := range limits {
		if _, err := tx.Exec(ctx, "SELECT pg_catalog.set_config($1, $2, true)", one[0], one[1]); err != nil {
			return p.failed(ctx, "query_failed", err)
		}
	}
	if err := p.lookUp(ctx); err != nil {
		return err
	}
	if err := tx.QueryRow(ctx, "SELECT current_date, now()").Scan(&p.clock.Day, &p.clock.Now); err != nil {
		return p.failed(ctx, "query_failed", err)
	}
	return nil
}

// The user can write if any role that it is a member of can: SET ROLE reaches the ones it does not inherit from too.
const relationQuery = `
SELECT c.oid::int8,
       EXISTS (SELECT 1 FROM pg_catalog.pg_roles r
               WHERE pg_catalog.pg_has_role(r.oid, 'MEMBER')
                 AND (r.rolsuper OR r.oid = c.relowner
                      OR r.rolname IN ('pg_execute_server_program', 'pg_write_server_files')
                      OR pg_catalog.has_table_privilege(r.oid, c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
                      OR pg_catalog.has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE')))
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = $1::text AND c.relname = $2::text AND c.relkind IN ('r', 'p', 'v', 'm', 'f')`

// A domain is read as the type below it. One over another domain is not looked through, and is refused as unknown.
const columnsQuery = `
SELECT a.attname::text, COALESCE(b.typname, t.typname)::text, CASE WHEN b.oid IS NULL THEN a.atttypmod ELSE t.typtypmod END
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_catalog.pg_type b ON t.typtype = 'd' AND b.oid = t.typbasetype
JOIN pg_catalog.pg_namespace n ON n.oid = COALESCE(b.typnamespace, t.typnamespace) AND n.nspname = 'pg_catalog'
WHERE a.attrelid = $1::int8::oid AND a.attnum > 0 AND NOT a.attisdropped`

func (p *postgres) lookUp(ctx context.Context) error {
	m := p.mapping
	var oid int64
	var writes bool
	err := p.tx.QueryRow(ctx, relationQuery, m.Relation.Schema, m.Relation.Name).Scan(&oid, &writes)
	if errors.Is(err, pgx.ErrNoRows) {
		return &Failure{Code: "table_not_found", Name: m.Relation.Schema + "." + m.Relation.Name}
	}
	if err != nil {
		return p.failed(ctx, "query_failed", err)
	}
	if writes {
		return &Failure{Code: "source_can_write"}
	}
	rows, err := p.tx.Query(ctx, columnsQuery, oid)
	if err != nil {
		return p.failed(ctx, "query_failed", err)
	}
	p.types = map[string]pgType{}
	var column, kind string
	var modifier int32
	_, err = pgx.ForEachRow(rows, []any{&column, &kind, &modifier}, func() error {
		scale := -1
		if modifier >= 4 {
			scale = int((modifier - 4) & 0x7ff)
			if scale >= 1024 { // PostgreSQL 15: a scale may be below zero
				scale = 0
			}
		}
		p.types[column] = pgType{name: kind, scale: scale}
		return nil
	})
	if err != nil {
		return p.failed(ctx, "query_failed", err)
	}
	return p.checkTypes()
}

// checkTypes refuses a column that is not there, or whose type cannot give what the mapping wants, before any row is read.
func (p *postgres) checkTypes() error {
	m := p.mapping
	for _, column := range m.Reads() {
		if _, ok := p.types[column]; !ok {
			return &Failure{Code: "column_not_found", Name: column} // or of a type that an extension brings
		}
	}
	for _, column := range p.columns {
		from := m.Columns[column.Name]
		if from.Kind == "today" {
			continue
		}
		if _, err := p.value(column.Kind, *from.Value); err != nil {
			return err
		}
	}
	for _, filter := range m.Filters {
		if _, err := p.filter(filter, &arguments{}); err != nil {
			return err
		}
	}
	if m.Watermark != nil {
		if _, _, err := p.watermark(); err != nil {
			return err
		}
	}
	return nil
}

var (
	pgText  = []string{"text", "varchar", "bpchar"}
	pgWhole = []string{"int2", "int4", "int8"}
	pgReal  = []string{"float4", "float8"}
)

func column(name string) string { return "t." + pgx.Identifier{name}.Sanitize() }

func (p *postgres) relation() string {
	return pgx.Identifier{p.mapping.Relation.Schema, p.mapping.Relation.Name}.Sanitize() + " AS t"
}

// value is the expression that gives a column as a kind, or a refusal of its type. A value that does not fit fails the
// query: it is never cut or rounded, and the database's message about it goes nowhere.
func (p *postgres) value(kind Kind, name string) (string, error) {
	c, t := column(name), p.types[name]
	switch kind {
	case Date:
		switch {
		case p.mapping.TextDates && slices.Contains(pgText, t.name):
			return "NULLIF(rtrim(" + c + "::text), '')::date", nil
		case t.name == "date" || t.name == "timestamp":
			return c + "::date", nil
		case t.name == "timestamptz" && p.mapping.TimeZone == nil:
			return "", &Failure{Code: "time_zone_required", Name: name}
		case t.name == "timestamptz":
			return c + "::date", nil // on the session's calendar, which is the mapping's
		}
	case Number:
		if t.name == "numeric" || slices.Contains(pgWhole, t.name) || slices.Contains(pgReal, t.name) {
			return c + "::numeric", nil
		}
	default:
		switch {
		case slices.Contains(pgText, t.name):
			return "NULLIF(rtrim(" + c + `::text), '') COLLATE "C"`, nil
		case slices.Contains(pgWhole, t.name) || t.name == "numeric" && t.scale == 0:
			return c + "::text", nil
		case t.name == "numeric" && t.scale < 0: // whole values only: the cast of any other one fails
			return "CASE WHEN " + c + " = trunc(" + c + ") THEN trunc(" + c + ")::text ELSE ('not whole ' || " + c + "::text)::int8::text END", nil
		}
	}
	return "", &Failure{Code: "unsupported_type", Name: name}
}

type arguments struct{ values []any }

// add is the placeholder of a value, which the database reads as the type.
func (a *arguments) add(value, as string) string {
	a.values = append(a.values, value)
	return fmt.Sprintf("$%d::text::%s", len(a.values), as)
}

func (p *postgres) filter(f plan.Filter, args *arguments) (string, error) {
	c, t := column(f.Column), p.types[f.Column]
	if f.Op == "is_null" {
		return c + " IS NULL", nil
	}
	isText := slices.Contains(pgText, t.name)
	as := ""
	switch {
	case isText:
		c, as = "rtrim("+c+`::text) COLLATE "C"`, "text"
	case t.name == "numeric" || slices.Contains(pgWhole, t.name):
		as = "numeric"
	case t.name == "bool":
		as = "bool"
	default:
		return "", &Failure{Code: "unsupported_filter", Name: f.Column}
	}
	var values []string
	for _, value := range f.Values {
		text, quoted := value.(string)
		fits := quoted == (as != "numeric")
		if as == "bool" {
			fits = quoted && (text == "true" || text == "false")
		}
		if !fits {
			return "", &Failure{Code: "unsupported_filter", Name: f.Column}
		}
		if isText {
			text = strings.TrimRight(text, " ")
		} else if !quoted {
			text = fmt.Sprint(value)
		}
		values = append(values, args.add(text, as))
	}
	switch f.Op {
	case "ne":
		return c + " IS DISTINCT FROM " + values[0], nil
	case "eq", "in":
		return c + " IN (" + strings.Join(values, ", ") + ")", nil
	}
	return "", &Failure{Code: "unsupported_filter", Name: f.Column}
}

// watermark is the column's type, and the condition that a mark is not in the database's future.
func (p *postgres) watermark() (string, string, error) {
	w := p.mapping.Watermark
	t := p.types[w.Column].name
	if w.Kind == "number" && (t == "numeric" || slices.Contains(pgWhole, t)) {
		return t, column(w.Column) + " IS NOT NULL", nil
	}
	now := map[string]string{"date": "current_date", "timestamp": "localtimestamp", "timestamptz": "now()"}[t]
	if w.Kind != "time" || now == "" {
		return "", "", &Failure{Code: "unsupported_watermark", Name: w.Column}
	}
	return t, column(w.Column) + " <= " + now, nil
}

// readable asks for no row of the columns: the rights are checked all the same.
func (p *postgres) readable(ctx context.Context, columns []string) error {
	chosen := "t.*"
	if len(columns) > 0 {
		names := make([]string, len(columns))
		for i, one := range columns {
			if _, ok := p.types[one]; !ok {
				return &Failure{Code: "column_not_found", Name: one}
			}
			names[i] = column(one)
		}
		chosen = strings.Join(names, ", ")
	}
	if _, err := p.tx.Exec(ctx, "SELECT "+chosen+" FROM "+p.relation()+" LIMIT 0"); err != nil {
		return p.failed(ctx, "query_failed", err)
	}
	return nil
}

func (p *postgres) Clock() Clock { return p.clock }

func (p *postgres) Mark(ctx context.Context) (string, error) {
	_, known, err := p.watermark()
	if err != nil {
		return "", err
	}
	var mark *string
	query := "SELECT max(" + column(p.mapping.Watermark.Column) + ")::text FROM " + p.relation() + " WHERE " + known
	if err := p.tx.QueryRow(ctx, query).Scan(&mark); err != nil {
		return "", p.failed(ctx, "query_failed", err)
	}
	if mark == nil {
		return "", nil
	}
	return *mark, nil
}

// within is the condition that a row is of the periods first to last. It compares the column itself, so that an index on it
// is used.
func (p *postgres) within(first, last time.Time, args *arguments) string {
	name := *p.mapping.Columns[Period(p.mapping)].Value
	end, form, as := Next(p.mapping.Grain.Bucket, last, 1), time.DateOnly, "date"
	if t := p.types[name].name; slices.Contains(pgText, t) {
		form, as = "20060102", t // its own type: next to a text, a char(8) would be converted row by row
	}
	from := args.add(first.Format(form), as)
	return column(name) + " >= " + from + " AND " + column(name) + " < " + args.add(end.Format(form), as)
}

func (p *postgres) bucket() (string, error) {
	day, err := p.value(Date, *p.mapping.Columns[Period(p.mapping)].Value)
	return "date_trunc('" + p.mapping.Grain.Bucket + "', (" + day + ")::timestamp)::date", err
}

func (p *postgres) Changed(ctx context.Context, mark string, first, last time.Time) ([]time.Time, error) {
	as, _, err := p.watermark()
	if err != nil {
		return nil, err
	}
	bucket, err := p.bucket()
	if err != nil {
		return nil, err
	}
	args, w := arguments{}, p.mapping.Watermark
	since := column(w.Column) + " IS NOT NULL"
	switch {
	case mark == "":
	case w.Kind == "number": // cast back to the column's type, or no index on it would be used
		since = fmt.Sprintf("%s >= (%s - %d)::%s", column(w.Column), args.add(mark, "numeric"), w.Overlap, as)
	default:
		since = fmt.Sprintf("%s >= %s - make_interval(hours => %d)", column(w.Column), args.add(mark, as), w.Overlap)
	}
	query := "SELECT DISTINCT " + bucket + " FROM " + p.relation() + " WHERE " + since + " AND " + p.within(first, last, &args)
	rows, err := p.tx.Query(ctx, query, args.values...)
	if err != nil {
		return nil, p.failed(ctx, "query_failed", err)
	}
	periods, err := pgx.CollectRows(rows, pgx.RowTo[time.Time])
	if err != nil {
		return nil, p.failed(ctx, "query_failed", err)
	}
	return periods, nil
}

func (p *postgres) filters(args *arguments) ([]string, error) {
	var all []string
	for _, one := range p.mapping.Filters {
		condition, err := p.filter(one, args)
		if err != nil {
			return nil, err
		}
		all = append(all, condition)
	}
	return all, nil
}

func where(conditions []string) string {
	if len(conditions) == 0 {
		return ""
	}
	return " WHERE " + strings.Join(conditions, " AND ")
}

// rowsQuery is the one kind of SELECT there is. A fact is grouped by its period and its other columns; master data is
// read as it is.
func (p *postgres) rowsQuery(first, last time.Time) (string, []any, error) {
	m, args := p.mapping, arguments{}
	var chosen, groups []string
	for i, one := range p.columns {
		from, position := m.Columns[one.Name], fmt.Sprint(i+1)
		var expression string
		var err error
		switch {
		case from.Kind == "today":
			chosen = append(chosen, "current_date")
			continue // it groups nothing
		case one.Name == Period(m):
			expression, err = p.bucket()
		default:
			expression, err = p.value(one.Kind, *from.Value)
		}
		if err != nil {
			return "", nil, err
		}
		if from.Kind == "sum" {
			expression = "sum(" + expression + ")"
		} else {
			groups = append(groups, position)
		}
		if one.Kind == Number { // exact until here, then the nearest double
			expression = "(" + expression + ")::float8"
		}
		chosen = append(chosen, expression)
	}
	conditions, err := p.filters(&args)
	if err != nil {
		return "", nil, err
	}
	if m.Grain != nil && !Today(m) {
		conditions = append([]string{p.within(first, last, &args)}, conditions...)
	}
	query := "SELECT " + strings.Join(chosen, ", ") + " FROM " + p.relation() + where(conditions)
	if m.Grain != nil {
		query += " GROUP BY " + strings.Join(groups, ", ")
	}
	return query, args.values, nil
}

func (p *postgres) Rows(ctx context.Context, first, last time.Time, each func(row []any) error) error {
	query, args, err := p.rowsQuery(first, last)
	if err != nil {
		return err
	}
	rows, err := p.tx.Query(ctx, query, args...)
	if err != nil {
		return p.failed(ctx, "query_failed", err)
	}
	texts, reals := make([]*string, len(p.columns)), make([]*float64, len(p.columns))
	days, into, row := make([]*time.Time, len(p.columns)), make([]any, len(p.columns)), make([]any, len(p.columns))
	for i, one := range p.columns {
		into[i] = map[Kind]any{Text: &texts[i], Number: &reals[i], Date: &days[i]}[one.Kind]
	}
	for rows.Next() {
		if err := rows.Scan(into...); err != nil { // an infinite date is one
			p.Close()
			return &Failure{Code: "invalid_value", cause: err, secret: p.secret}
		}
		for i, one := range p.columns {
			row[i] = nil
			switch {
			case one.Kind == Text && texts[i] != nil:
				row[i] = *texts[i]
			case one.Kind == Date && days[i] != nil:
				row[i] = *days[i]
			case one.Kind == Number && reals[i] != nil:
				if math.IsNaN(*reals[i]) || math.IsInf(*reals[i], 0) {
					p.Close()
					return &Failure{Code: "invalid_value", Name: one.Name}
				}
				row[i] = *reals[i]
			}
		}
		if err := each(row); err != nil {
			p.Close() // closing the rows would read all that is left
			return err
		}
	}
	if err := rows.Err(); err != nil {
		return p.failed(ctx, "query_failed", err)
	}
	return nil
}

func (p *postgres) Totals(ctx context.Context) ([]Total, error) {
	m, args := p.mapping, arguments{}
	month := "NULL::date"
	if m.Grain != nil && !Today(m) {
		day, err := p.value(Date, *m.Columns[Period(m)].Value)
		if err != nil {
			return nil, err
		}
		month = "date_trunc('month', (" + day + ")::timestamp)::date"
	}
	chosen, names := []string{month, "count(*)"}, []string{}
	for _, one := range p.columns {
		if from := m.Columns[one.Name]; from.Kind == "sum" {
			expression, err := p.value(Number, *from.Value)
			if err != nil {
				return nil, err
			}
			chosen, names = append(chosen, "COALESCE(sum("+expression+"), 0)::float8"), append(names, one.Name)
		}
	}
	conditions, err := p.filters(&args)
	if err != nil {
		return nil, err
	}
	query := "SELECT " + strings.Join(chosen, ", ") + " FROM " + p.relation() + where(conditions) + " GROUP BY 1 ORDER BY 1 NULLS LAST"
	rows, err := p.tx.Query(ctx, query, args.values...)
	if err != nil {
		return nil, p.failed(ctx, "query_failed", err)
	}
	var totals []Total
	var at *time.Time
	var count int64
	sums := make([]float64, len(names))
	into := []any{&at, &count}
	for i := range sums {
		into = append(into, &sums[i])
	}
	_, err = pgx.ForEachRow(rows, into, func() error {
		total := Total{Rows: count, Sums: map[string]float64{}}
		if at != nil {
			total.Month = *at
		}
		for i, name := range names {
			total.Sums[name] = sums[i]
		}
		totals = append(totals, total)
		return nil
	})
	if err != nil {
		return nil, p.failed(ctx, "query_failed", err)
	}
	return totals, nil
}

const indexQuery = `
SELECT c.relkind IN ('r', 'p') AND NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_index i JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
    WHERE i.indrelid = c.oid AND i.indisvalid AND i.indpred IS NULL AND a.attname = $3::text)
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = $1::text AND c.relname = $2::text AND c.relkind IN ('r', 'p', 'v', 'm', 'f')`

func (p *postgres) Slow(ctx context.Context) ([]string, error) {
	m := p.mapping
	if m.Grain == nil || Today(m) {
		return nil, nil
	}
	wanted := []string{*m.Columns[Period(m)].Value}
	if m.Watermark != nil {
		wanted = append(wanted, m.Watermark.Column)
	}
	var slow []string
	for _, name := range wanted {
		var none bool
		if err := p.tx.QueryRow(ctx, indexQuery, m.Relation.Schema, m.Relation.Name, name).Scan(&none); err != nil {
			return nil, p.failed(ctx, "query_failed", err)
		}
		if none {
			slow = append(slow, name)
		}
	}
	return slow, nil
}

func (p *postgres) Close() {
	// Closing the connection ends the transaction and a query that still runs.
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_ = p.conn.Close(ctx)
}

func (p *postgres) failed(ctx context.Context, code string, err error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	f := &Failure{Code: code, cause: err, secret: p.secret}
	var answered *pgconn.PgError
	if errors.As(err, &answered) {
		f.Database = answered.Code
	}
	return f
}
