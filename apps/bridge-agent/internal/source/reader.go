package source

import (
	"context"
	"slices"
	"strings"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

// Kind is what a canonical column holds.
type Kind int

// The kinds. A code is text.
const (
	Text Kind = iota
	Number
	Date
)

// The canonical columns that are not text. testdata/columns.json has the same lists, and the backend's tests compare it with
// the contracts of the datasets.
var (
	dates   = []string{"end_date", "launch_date", "period_start", "snapshot_date"}
	numbers = []string{
		"allocated", "blocked", "factor", "in_transit", "lead_time_days", "lead_time_deviation_days", "level", "lot_multiple",
		"minimum_order_quantity", "on_hand", "on_order", "quantity", "review_days", "unit_cost", "unit_price", "value",
	}
)

// Column is a canonical column of what is read.
type Column struct {
	Name string
	Kind Kind
}

// Columns is what a mapping gives, in the order of a row's values: the canonical columns by name, without the constants,
// which Horizon adds itself.
func Columns(m plan.Mapping) []Column {
	var columns []Column
	for target, from := range m.Columns {
		if from.Kind == "constant" {
			continue
		}
		kind := Text
		if slices.Contains(dates, target) {
			kind = Date
		} else if slices.Contains(numbers, target) {
			kind = Number
		}
		columns = append(columns, Column{Name: target, Kind: kind})
	}
	slices.SortFunc(columns, func(a, b Column) int { return strings.Compare(a.Name, b.Name) })
	return columns
}

// Period is the canonical column that says which period a row is of. Empty for master data.
func Period(m plan.Mapping) string {
	switch {
	case m.Grain == nil:
		return ""
	case m.Dataset == "inventory_snapshot":
		return "snapshot_date"
	default:
		return "period_start"
	}
}

// Today says whether a mapping reads a balance that has no history: its day is the database's current one.
func Today(m plan.Mapping) bool { return m.Columns[Period(m)].Kind == "today" }

// Clock is the database's time. Its day is on the mapping's calendar.
type Clock struct {
	Day time.Time
	Now time.Time
}

// Total is what a month of a mapping adds up to. Rows without a day have a zero Month.
type Total struct {
	Month time.Time
	Rows  int64
	Sums  map[string]float64
}

// Reader reads one mapping's table in one snapshot of the database: what it answers is of one moment. A day is a time.Time
// at midnight UTC. Its errors are a *Failure or the context's.
type Reader interface {
	// Clock is the moment of the snapshot.
	Clock() Clock
	// Mark is the largest watermark that is not in the database's future. Empty when no row has one.
	Mark(ctx context.Context) (string, error)
	// Changed is the periods, of first to last, with a row whose watermark is at or above the mark less the overlap. The
	// filters do not apply: a row that was just cancelled has to mark its period. An empty mark is below every other.
	Changed(ctx context.Context, mark string, first, last time.Time) ([]time.Time, error)
	// Rows gives each row of the periods first to last, or every row of master data and of a balance of today, in no order.
	// A row has a value for each of Columns: string, float64, time.Time or nil. The slice is used again for the next row.
	Rows(ctx context.Context, first, last time.Time, each func(row []any) error) error
	// Totals adds up each month of the table, also what is before history_from or without a date.
	Totals(ctx context.Context) ([]Total, error)
	// Slow is the columns that would need an index for the runs between two full reads to be quick, and have none.
	Slow(ctx context.Context) ([]string, error)
	// Close ends the connection, also in the middle of a query.
	Close()
}

// Database opens a reader. It refuses a user that can do more than read.
type Database func(ctx context.Context, s Source, m plan.Mapping) (Reader, error)

// Connect opens a reader with the source's driver.
func Connect(ctx context.Context, s Source, m plan.Mapping) (Reader, error) {
	if err := s.Allows(m); err != nil {
		return nil, err
	}
	reader, err := connectPostgres(ctx, s, m) // the one driver so far, as Validate says
	if err != nil {
		return nil, err // and not a nil *postgres in the interface
	}
	return reader, nil
}

// Next is the first day of the period after the one that starts on day.
func Next(bucket string, day time.Time, periods int) time.Time {
	switch bucket {
	case "month":
		return day.AddDate(0, periods, 0)
	case "week":
		return day.AddDate(0, 0, 7*periods)
	default:
		return day.AddDate(0, 0, periods)
	}
}

// Start is the first day of the period that a day is in. Weeks start on Monday.
func Start(bucket string, day time.Time) time.Time {
	switch bucket {
	case "month":
		return time.Date(day.Year(), day.Month(), 1, 0, 0, 0, 0, time.UTC)
	case "week":
		return day.AddDate(0, 0, -(int(day.Weekday())+6)%7)
	default:
		return day
	}
}

// Check connects and looks at one table of a source, without a mapping: is it there, can it be read, and can the user do no
// more than that.
func Check(ctx context.Context, s Source, t Table) error {
	reader, err := connectPostgres(ctx, s, plan.Mapping{Relation: plan.Relation{Schema: t.Schema, Name: t.Name}})
	if err != nil {
		return err
	}
	defer reader.Close()
	return reader.readable(ctx, t.Columns)
}
