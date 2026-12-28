package extract

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"math/rand/v2"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/parquet-go/parquet-go"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/source"
)

const mappingID = "00000000-0000-0000-0000-000000000001"

// line is a row of the customer's table.
type line struct {
	day       time.Time
	item      string
	quantity  float64
	changed   int64 // the watermark, in hours
	cancelled bool
}

// table is a customer's database in memory: it answers what the PostgreSQL reader would.
type fakeTable struct {
	lines  []line
	now    time.Time
	lost   bool // the right to read the rows, as a view that answers nothing
	opened int
	open   int
}

func hour(at time.Time) int64 { return at.Unix() / 3600 }

type fakeReader struct {
	t       *fakeTable
	lines   []line // the snapshot
	mapping plan.Mapping
	clock   source.Clock
}

func (t *fakeTable) connect(_ context.Context, _ source.Source, m plan.Mapping) (source.Reader, error) {
	t.opened++
	t.open++
	day := time.Date(t.now.Year(), t.now.Month(), t.now.Day(), 0, 0, 0, 0, time.UTC)
	r := &fakeReader{t: t, lines: slices.Clone(t.lines), mapping: m, clock: source.Clock{Day: day, Now: t.now}}
	if t.lost {
		r.lines = nil
	}
	return r, nil
}

func (r *fakeReader) Clock() source.Clock { return r.clock }
func (r *fakeReader) Close()              { r.t.open-- }
func (r *fakeReader) Slow(context.Context) ([]string, error) {
	return nil, nil
}
func (r *fakeReader) Totals(context.Context) ([]source.Total, error) { return nil, nil }

func (r *fakeReader) Mark(context.Context) (string, error) {
	mark := int64(-1)
	for _, one := range r.lines {
		if one.changed <= hour(r.clock.Now) {
			mark = max(mark, one.changed)
		}
	}
	if mark < 0 {
		return "", nil
	}
	return strconv.FormatInt(mark, 10), nil
}

func (r *fakeReader) Changed(_ context.Context, mark string, first, last time.Time) ([]time.Time, error) {
	since := int64(-1)
	if mark != "" {
		since, _ = strconv.ParseInt(mark, 10, 64)
		since -= int64(r.mapping.Watermark.Overlap)
	}
	found := map[time.Time]bool{}
	for _, one := range r.lines {
		period := source.Start(r.mapping.Grain.Bucket, one.day)
		if one.changed >= since && !period.Before(first) && !period.After(last) {
			found[period] = true
		}
	}
	return slices.Collect(maps.Keys(found)), nil
}

func (r *fakeReader) Rows(_ context.Context, first, last time.Time, each func([]any) error) error {
	if r.mapping.Grain == nil {
		for _, one := range r.lines {
			if err := each([]any{one.item, "UN"}); err != nil {
				return err
			}
		}
		return nil
	}
	type group struct {
		period time.Time
		item   string
	}
	sums := map[group]float64{}
	for _, one := range r.lines {
		period := source.Start(r.mapping.Grain.Bucket, one.day)
		if source.Today(r.mapping) {
			period = r.clock.Day
		}
		if !one.cancelled && !period.Before(first) && !period.After(last) {
			sums[group{period, one.item}] += one.quantity
		}
	}
	for at, sum := range sums { // in no order, as the reader says
		if err := each([]any{at.item, at.period, sum}); err != nil {
			return err
		}
	}
	return nil
}

// horizon is the other side: it replaces the window of each batch, as the commit of a snapshot does.
type horizon struct {
	t       *testing.T
	table   *fakeTable
	rows    map[string]float64 // "period item"
	batches []gateway.Window
	stop    error  // what the next Send answers
	die     string // the agent dies: "before" or "after" Horizon took the file
	uploads map[string]gateway.File
	held    map[string]map[string]float64 // the content of an upload that was not taken when the agent died
	between func()                        // what happens in the source while a file is on its way
}

type row struct {
	Item   *string  `parquet:"item_code,optional"`
	Period *int32   `parquet:"period_start,optional,date"`
	Sum    *float64 `parquet:"quantity,optional"`
}

func (h *horizon) Send(_ context.Context, file gateway.File, started func(string) error) error {
	if h.table.open != 0 {
		h.t.Error("the customer's database is connected while a file is sent")
	}
	if h.between != nil {
		h.between()
	}
	if h.stop != nil {
		err := h.stop
		h.stop = nil
		return err
	}
	id := fmt.Sprint(len(h.uploads) + 1)
	h.uploads[id] = file
	if err := started(id); err != nil {
		return err
	}
	content := map[string]float64{}
	rows, err := parquet.ReadFile[row](file.Path)
	if err != nil {
		h.t.Fatal(err)
	}
	for _, one := range rows {
		period := time.Unix(int64(*one.Period)*86400, 0).UTC()
		if key(period) < file.Job.Window.First || key(period) > file.Job.Window.Last {
			h.t.Fatalf("a row of %s is outside the window %v", key(period), *file.Job.Window)
		}
		content[key(period)+" "+*one.Item] = *one.Sum
	}
	if len(content) == 0 {
		h.t.Fatal("a batch without a row fails at Horizon")
	}
	switch h.die {
	case "before":
		h.die = ""
		h.held[id] = content
		return context.Canceled
	case "after":
		h.die = ""
		h.commit(file, content)
		return context.Canceled
	}
	h.commit(file, content)
	return nil
}

func (h *horizon) commit(file gateway.File, content map[string]float64) {
	w := *file.Job.Window
	h.batches = append(h.batches, w)
	maps.DeleteFunc(h.rows, func(at string, _ float64) bool { return at[:10] >= w.First && at[:10] <= w.Last })
	maps.Copy(h.rows, content)
}

func (h *horizon) Resume(_ context.Context, id string, file gateway.File) (bool, error) {
	if known, ok := h.uploads[id]; !ok || *known.Job.Window != *file.Job.Window || known.Job.Version != file.Job.Version {
		h.t.Errorf("upload %s was resumed as another batch", id)
	}
	if content, ok := h.held[id]; ok {
		delete(h.held, id)
		h.commit(file, content)
	}
	return true, nil
}

type bench struct {
	t     *testing.T
	table *fakeTable
	other *horizon
	run   *Runner
	job   plan.Job
	log   *bytes.Buffer
}

func ptr[T any](v T) *T { return &v }

func weekly() plan.Mapping {
	return plan.Mapping{
		Source: "erp", Dataset: "demand_history", Relation: plan.Relation{Schema: "public", Name: "orders"},
		Columns: map[string]plan.Column{
			"item_code": {Kind: "column", Value: ptr("item")}, "period_start": {Kind: "column", Value: ptr("day")},
			"quantity": {Kind: "sum", Value: ptr("quantity")}, "observation_state": {Kind: "constant", Value: ptr("observed")},
		},
		Grain:     &plan.Grain{Keys: []string{"item_code"}, Bucket: "week"},
		Watermark: &plan.Watermark{Column: "changed", Kind: "number", Overlap: 24}, HistoryFrom: ptr("2025-01-06"),
		Reread: &plan.Reread{Periods: 2, FullEveryDays: 7}, Schedule: plan.Schedule{EveryMinutes: ptr(60)},
	}
}

var erp = []source.Source{{Name: "erp"}}

func newBench(t *testing.T, m plan.Mapping) *bench {
	b := &bench{t: t, table: &fakeTable{now: time.Date(2026, 3, 4, 12, 0, 0, 0, time.UTC)}, log: &bytes.Buffer{}}
	b.other = &horizon{t: t, table: b.table, rows: map[string]float64{}, uploads: map[string]gateway.File{}, held: map[string]map[string]float64{}}
	b.job = plan.Job{MappingID: mappingID, Version: 1, Approval: 1, Mapping: m}
	b.run = &Runner{
		Dir: t.TempDir(), Owner: "tenant:agent", Open: b.table.connect, Sender: b.other,
		Log: slog.New(slog.NewTextHandler(b.log, nil)), Now: func() time.Time { return b.table.now },
	}
	return b
}

// add puts a row in the table, changed now.
func (b *bench) add(day, item string, quantity float64) {
	at, err := time.Parse(time.DateOnly, day)
	if err != nil {
		b.t.Fatal(err)
	}
	b.table.lines = append(b.table.lines, line{day: at, item: item, quantity: quantity, changed: hour(b.table.now)})
}

func (b *bench) history(weeks, items int) {
	first := time.Date(2025, 1, 6, 0, 0, 0, 0, time.UTC)
	for w := range weeks {
		for i := range items {
			b.add(key(first.AddDate(0, 0, 7*w+i%7)), fmt.Sprintf("item-%03d", i), float64(1+i))
			last := &b.table.lines[len(b.table.lines)-1]
			last.changed = hour(last.day) + 10
		}
	}
}

func (b *bench) do(code string) *gateway.JobReport {
	b.t.Helper()
	report, err := b.run.Run(context.Background(), erp, b.job)
	if err != nil {
		b.t.Fatal(err)
	}
	if report.Code != code {
		b.t.Fatalf("the run ended %q, not %q\n%s", report.Code, code, b.log)
	}
	if b.table.open != 0 {
		b.t.Fatal("a connection was left open")
	}
	if left, _ := filepath.Glob(filepath.Join(b.run.Dir, WorkFolder, "*")); len(left) > 0 {
		b.t.Fatalf("files were left: %v", left)
	}
	return report
}

// died is a run that stops with the agent.
func (b *bench) died() {
	b.t.Helper()
	if _, err := b.run.Run(context.Background(), erp, b.job); err == nil {
		b.t.Fatal("the run did not stop")
	}
}

func (b *bench) later(hours int) { b.table.now = b.table.now.Add(time.Duration(hours) * time.Hour) }

// same compares Horizon with the periods of the source that have ended.
func (b *bench) same() {
	b.t.Helper()
	want := map[string]float64{}
	open := source.Start("week", time.Date(b.table.now.Year(), b.table.now.Month(), b.table.now.Day(), 0, 0, 0, 0, time.UTC))
	for _, one := range b.table.lines {
		if period := source.Start("week", one.day); !one.cancelled && period.Before(open) && key(period) >= "2025-01-06" {
			want[key(period)+" "+one.item] += one.quantity
		}
	}
	if !maps.Equal(want, b.other.rows) {
		b.t.Fatalf("Horizon has %d rows, the source %d\n%s", len(b.other.rows), len(want), b.log)
	}
}

func TestTheFirstRunReadsEveryPeriodThatEnded(t *testing.T) {
	b := newBench(t, weekly())
	b.history(61, 3) // up to the week of 2026-03-02, which has not ended
	b.add("2024-12-30", "before", 9)
	report := b.do(OK)
	b.same()
	if want := (gateway.Window{First: "2026-01-12", Last: "2026-02-23"}); len(b.other.batches) != 2 || b.other.batches[1] != want {
		t.Fatalf("a year at a time, not %v", b.other.batches)
	}
	if report.ReadThrough != "2026-02-23" {
		t.Fatalf("read through %s", report.ReadThrough)
	}
}

func TestARunWithoutAChangeSendsNothing(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	sent := len(b.other.batches)
	b.later(1)
	b.do(OK)
	b.later(24 * 8) // a full read, and a new week without a row
	b.do(OK)
	// Only the year that the new week is in: Horizon might hold rows of that week.
	if got := b.other.batches[sent:]; len(got) != 1 || got[0] != (gateway.Window{First: "2026-01-12", Last: "2026-03-02"}) {
		t.Fatalf("sent again: %v", got)
	}
}

func TestOnlyThePeriodsOfAChangeAreSent(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	b.later(48)
	b.add("2025-06-04", "late", 5)
	sent := len(b.other.batches)
	b.do(OK)
	b.same()
	if got := b.other.batches[sent:]; len(got) != 1 || got[0] != (gateway.Window{First: "2025-06-02", Last: "2025-06-02"}) {
		t.Fatalf("sent %v", got)
	}
}

func TestARowAtTheMarkIsReplacedAndNotAdded(t *testing.T) {
	m := weekly()
	m.Watermark.Overlap = 0
	b := newBench(t, m)
	b.history(60, 3)
	b.do(OK)
	b.add("2025-06-04", "tie", 5) // the same hour as the mark
	b.do(OK)
	b.do(OK)
	b.same()
}

func TestARowCommittedLateIsFoundThroughTheOverlap(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	b.add("2025-06-04", "late", 5)
	b.table.lines[len(b.table.lines)-1].changed -= 20 // its transaction began before the last run
	b.do(OK)
	b.same()
}

func TestAMarkInTheFutureHidesNoLaterChange(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.add("2025-03-04", "wrong date", 1)
	b.table.lines[len(b.table.lines)-1].changed += 24 * 365
	b.do(OK)
	b.later(72)
	b.add("2025-06-04", "after", 5)
	b.do(OK)
	b.same()
}

func TestACancelledRowLeavesItsPeriod(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	b.later(48)
	b.table.lines[30].cancelled, b.table.lines[30].changed = true, hour(b.table.now)
	b.do(OK)
	b.same()
}

func TestAPeriodThatLostItsLastRowsIsEmptied(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 2)
	b.do(OK)
	b.later(48)
	for i := range b.table.lines {
		if key(source.Start("week", b.table.lines[i].day)) == "2025-06-02" {
			b.table.lines[i].cancelled, b.table.lines[i].changed = true, hour(b.table.now)
		}
	}
	b.do(OK)
	b.same()
}

func TestADeletedRowIsFoundByTheFullRead(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	b.later(24)
	b.table.lines = slices.Delete(b.table.lines, 30, 31) // leaves no mark
	b.do(OK)
	if len(b.other.rows) == 60*3-1 {
		t.Fatal("found already: the case tests nothing")
	}
	b.later(24 * 7)
	b.do(OK)
	b.same()
}

func TestAStopHalfWayIsRepeated(t *testing.T) {
	for _, die := range []string{"before", "after"} {
		t.Run(die, func(t *testing.T) {
			b := newBench(t, weekly())
			b.history(60, 3)
			b.do(OK)
			b.later(48)
			b.add("2025-06-04", "new", 5)
			b.other.die = die
			b.died()
			b.add("2025-06-04", "newer", 7) // the old batch must not come after this one
			b.do(OK)
			b.same()
		})
	}
}

func TestAFullReadGoesOnWhereItStopped(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.other.between = func() {
		b.other.between = nil
		b.add("2025-01-08", "changed after its year was read", 3)
		b.other.stop = nil
	}
	hours := []source.Source{{Name: "erp", Hours: "08:00-13:00"}}
	clock := b.run.Now
	calls := 0
	b.run.Open = func(ctx context.Context, s source.Source, m plan.Mapping) (source.Reader, error) {
		if calls++; calls == 1 { // the hours end during the first year
			b.run.Now = func() time.Time { return clock().Add(2 * time.Hour) }
		}
		return b.table.connect(ctx, s, m)
	}
	report, err := b.run.Run(context.Background(), hours, b.job)
	if err != nil || report.Code != "outside_hours" || len(b.other.batches) != 1 {
		t.Fatalf("%v %v %v", report, err, b.other.batches)
	}
	b.run.Now = clock
	b.later(20)
	if report, err = b.run.Run(context.Background(), hours, b.job); err != nil || report.Code != OK {
		t.Fatalf("%v %v", report, err)
	}
	if len(b.other.batches) != 2 || b.other.batches[1].First != "2026-01-12" {
		t.Fatalf("the first year was sent again: %v", b.other.batches)
	}
	b.do(OK) // the mark is the one from before the first year
	b.same()
}

func TestABatchThatIsRefusedMovesNoMark(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	b.later(48)
	b.add("2025-06-04", "new", 5)
	b.other.stop = &Stop{Code: "batch_quarantined"}
	b.do("batch_quarantined")
	b.later(72)
	b.do(OK)
	b.same()
}

func TestAStateThatIsLostReadsEverythingAgain(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	for _, content := range []string{"", "{", `{"owner":"another:agent","version":1,"approval":1,"mark":"9999999"}`} {
		if err := os.WriteFile(statePath(b.run.Dir, mappingID), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		b.other.rows = map[string]float64{}
		b.do(OK)
		b.same()
	}
}

func TestASourceThatLosesItsRowsErasesNothing(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 30)
	b.do(OK)
	before := maps.Clone(b.other.rows)
	b.later(24 * 7)
	b.table.lost = true
	b.do("rows_dropped")
	b.table.lost = false
	b.table.lines = slices.DeleteFunc(b.table.lines, func(one line) bool { return one.item > "item-010" }) // half a restore
	b.do("rows_dropped")
	if !maps.Equal(before, b.other.rows) {
		t.Fatal("Horizon's rows changed")
	}
	b.job.Approval++ // a person looked at it
	b.do(OK)
	b.same()
}

func TestAnApprovalAlsoEmptiesPeriods(t *testing.T) {
	for _, lost := range []bool{false, true} { // an approval, or a state that was lost
		b := newBench(t, weekly())
		b.history(60, 30)
		b.do(OK)
		b.table.lines = slices.DeleteFunc(b.table.lines, func(one line) bool {
			return key(one.day) < "2026-01-19" || key(one.day) >= "2026-02-16" // the whole first year, and the end
		})
		b.later(24 * 7)
		b.do("rows_dropped")
		if lost {
			if err := os.Remove(statePath(b.run.Dir, mappingID)); err != nil {
				t.Fatal(err)
			}
		}
		b.job.Approval++
		b.do(OK)
		b.same()
	}
}

func TestATableWithoutARowSaysSo(t *testing.T) {
	newBench(t, weekly()).do("no_rows")
}

func TestANewVersionReadsEverythingAgain(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	b.other.rows = map[string]float64{}
	b.job.Version++
	b.do(OK)
	b.same()
}

func TestAFileThatIsTooLargeIsHalved(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 200)
	b.run.Limit = 6_000
	b.do(OK)
	b.same()
	if len(b.other.batches) < 4 {
		t.Fatalf("one of the files was over the limit: %v", b.other.batches)
	}
	b.job.Version++
	b.run.Limit = 500
	b.do("extract_too_large")
}

func TestAnUnknownSourceIsReportedByItsCode(t *testing.T) {
	b := newBench(t, weekly())
	b.job.Mapping.Source = "other"
	b.do("source_unknown")
}

// TestHorizonEndsLikeTheSource makes random changes and stops, and then lets the runs that find each of them happen.
func TestHorizonEndsLikeTheSource(t *testing.T) {
	seeds := uint64(12)
	if more, err := strconv.ParseUint(os.Getenv("HORIZON_AGENT_TEST_SEEDS"), 10, 32); err == nil {
		seeds = more
	}
	for seed := range seeds {
		t.Run(fmt.Sprint(seed), func(t *testing.T) {
			t.Parallel()
			endsLikeTheSource(t, rand.New(rand.NewPCG(seed, 104))) // #nosec G404 -- a test
		})
	}
}

func endsLikeTheSource(t *testing.T, random *rand.Rand) {
	b := newBench(t, weekly())
	b.history(60, 4)
	for range 25 {
		for range random.IntN(4) {
			i := random.IntN(len(b.table.lines))
			one := &b.table.lines[i]
			switch random.IntN(5) {
			case 0:
				b.add(key(time.Date(2025, 1, 6+random.IntN(420), 0, 0, 0, 0, time.UTC)), fmt.Sprint("new-", random.IntN(5)), 2)
			case 1:
				one.quantity, one.changed = float64(random.IntN(50)), hour(b.table.now)
			case 2:
				one.cancelled, one.changed = !one.cancelled, hour(b.table.now)-int64(random.IntN(20))
			case 3: // to another period
				one.day, one.changed = one.day.AddDate(0, 0, random.IntN(30)-15), hour(b.table.now)
			case 4:
				b.table.lines = slices.Delete(b.table.lines, i, i+1)
			}
		}
		switch random.IntN(8) {
		case 0:
			b.other.die = "before"
		case 1:
			b.other.die = "after"
		case 2:
			b.other.stop = &Stop{Code: "gateway_unavailable", Passing: true}
		}
		_, _ = b.run.Run(context.Background(), erp, b.job)
		b.later(random.IntN(20))
	}
	b.other.die, b.other.stop = "", nil
	b.later(24 * 8)
	b.do(OK)
	b.same()
}

func TestPeriodsFarApartMakeFewBatches(t *testing.T) {
	var far []time.Time
	for i := range 20 {
		far = append(far, time.Date(2025, 1, 6+21*i, 0, 0, 0, 0, time.UTC))
	}
	got := windows("week", far)
	if len(got) != maxWindows || !got[0].first.Equal(far[0]) || !got[3].last.Equal(far[19]) {
		t.Fatalf("%v", got)
	}
	years := windows("day", []time.Time{far[0], far[0].AddDate(3, 0, 0)})
	if len(years) != 2 {
		t.Fatalf("two days are two batches: %v", years)
	}
	if long := split("month", window{time.Date(2020, 1, 1, 0, 0, 0, 0, time.UTC), time.Date(2022, 2, 1, 0, 0, 0, 0, time.UTC)}); len(long) != 3 || key(long[1].last) != "2021-12-01" {
		t.Fatalf("%v", long)
	}
}

func TestDue(t *testing.T) {
	at := func(text string) time.Time {
		one, err := time.ParseInLocation("2006-01-02 15:04", text, time.Local)
		if err != nil {
			t.Fatal(err)
		}
		return one
	}
	minutes, daily := plan.Schedule{EveryMinutes: ptr(60)}, plan.Schedule{DailyAt: ptr("02:00")}
	for _, c := range []struct {
		name           string
		schedule       plan.Schedule
		started, retry string
		now            string
		due            bool
	}{
		{"never ran", daily, "", "", "2026-03-04 12:00", true},
		{"within the hour", minutes, "2026-03-04 11:30", "", "2026-03-04 12:00", false},
		{"an hour later", minutes, "2026-03-04 11:00", "", "2026-03-04 12:00", true},
		{"ran today", daily, "2026-03-04 02:00", "", "2026-03-04 23:00", false},
		{"before the time", daily, "2026-03-04 02:00", "", "2026-03-05 01:59", false},
		{"at the time", daily, "2026-03-04 02:00", "", "2026-03-05 02:00", true},
		{"was off at the time", daily, "2026-03-04 02:00", "", "2026-03-06 01:00", true},
		{"tries again", daily, "2026-03-04 02:00", "2026-03-04 02:15", "2026-03-04 02:15", true},
		{"the clock was set back", daily, "2027-03-04 02:00", "", "2026-03-04 12:00", true},
	} {
		s := &State{}
		if c.started != "" {
			s.Started = at(c.started)
		}
		if c.retry != "" {
			s.Retry = at(c.retry)
		}
		if Due(s, c.schedule, at(c.now)) != c.due {
			t.Errorf("%s: due is not %v", c.name, c.due)
		}
	}
}

// lister takes what is no period of demand: a list, or the balance of a day.
type lister struct{ files []gateway.File }

func (l *lister) Send(_ context.Context, file gateway.File, started func(string) error) error {
	l.files = append(l.files, file)
	return started(fmt.Sprint(len(l.files)))
}

func (l *lister) Resume(context.Context, string, gateway.File) (bool, error) { return true, nil }

func TestAListIsSentWhenItChanged(t *testing.T) {
	m := plan.Mapping{
		Source: "erp", Dataset: "items",
		Columns:  map[string]plan.Column{"item_code": {Kind: "column", Value: ptr("item")}, "uom": {Kind: "column", Value: ptr("unit")}},
		Schedule: plan.Schedule{EveryMinutes: ptr(60)},
	}
	b, l := newBench(t, m), &lister{}
	b.run.Sender = l
	b.do("no_rows")
	b.history(1, 30)
	b.do(OK)
	b.do(OK)
	if len(l.files) != 1 || l.files[0].Job.Window != nil {
		t.Fatalf("sent %v", l.files)
	}
	b.table.lost = true
	b.do("rows_dropped")
	b.table.lost = false
	b.history(1, 1)
	b.do(OK)
	if len(l.files) != 2 {
		t.Fatalf("sent %v", l.files)
	}
}

func TestAHierarchyFileIsSentEachTime(t *testing.T) {
	m := plan.Mapping{
		Source: "erp", Dataset: "hierarchy_leaves",
		Columns:  map[string]plan.Column{"member_code": {Kind: "column", Value: ptr("item")}, "node_code": {Kind: "column", Value: ptr("unit")}},
		Schedule: plan.Schedule{EveryMinutes: ptr(60)},
	}
	b, l := newBench(t, m), &lister{}
	b.run.Sender = l
	b.history(1, 3)
	b.do(OK)
	b.do(OK) // unchanged, but another file of the hierarchy may wait for it
	if len(l.files) != 2 {
		t.Fatalf("sent %v", l.files)
	}
}

func TestABalanceIsSentForTheDayOfTheDatabase(t *testing.T) {
	m := plan.Mapping{
		Source: "erp", Dataset: "inventory_snapshot",
		Columns: map[string]plan.Column{
			"item_code": {Kind: "column", Value: ptr("item")}, "on_hand": {Kind: "sum", Value: ptr("quantity")}, "snapshot_date": {Kind: "today"},
		},
		Grain: &plan.Grain{Keys: []string{"item_code"}, Bucket: "day"}, Schedule: plan.Schedule{EveryMinutes: ptr(60)},
	}
	b, l := newBench(t, m), &lister{}
	b.run.Sender = l
	b.run.Open = func(ctx context.Context, s source.Source, m plan.Mapping) (source.Reader, error) {
		r, err := b.table.connect(ctx, s, m)
		return balance{r.(*fakeReader)}, err
	}
	b.history(1, 30)
	b.do(OK)
	b.do(OK)
	b.later(24)
	report := b.do(OK)
	if len(l.files) != 2 || *l.files[1].Job.Window != (gateway.Window{First: "2026-03-05", Last: "2026-03-05"}) || report.ReadThrough != "2026-03-05" {
		t.Fatalf("sent %v", l.files)
	}
	b.later(24)
	b.table.lost = true
	b.do("rows_dropped")
}

// balance has the columns in the order of their names: item_code, on_hand, snapshot_date.
type balance struct{ *fakeReader }

func (b balance) Rows(ctx context.Context, first, last time.Time, each func([]any) error) error {
	return b.fakeReader.Rows(ctx, first, last, func(row []any) error { return each([]any{row[0], row[2], row[1]}) })
}

func TestNoLogLineHoldsAValue(t *testing.T) {
	b := newBench(t, weekly())
	b.history(60, 3)
	b.do(OK)
	if strings.Contains(b.log.String(), "item-0") {
		t.Fatal(b.log)
	}
	state, err := os.ReadFile(statePath(b.run.Dir, mappingID))
	if err != nil || strings.Contains(string(state), "item-0") {
		t.Fatalf("%v: the state holds a value", err)
	}
}

func TestTheFileHoldsMissingValuesAndDates(t *testing.T) {
	file, err := os.Create(filepath.Join(t.TempDir(), "x.parquet"))
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	out := newTable(file, []source.Column{{Name: "item_code"}, {Name: "period_start", Kind: source.Date}, {Name: "quantity", Kind: source.Number}}, maxBytes)
	day := time.Date(2026, 3, 2, 0, 0, 0, 0, time.UTC)
	for i := range 3000 {
		values := []any{"ação", day, float64(i)}
		if i == 2999 {
			values = []any{nil, time.Date(1969, 12, 31, 0, 0, 0, 0, time.UTC), nil}
		}
		if err := out.add(values); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := out.close(); err != nil {
		t.Fatal(err)
	}
	if _, err := file.Seek(0, io.SeekStart); err != nil {
		t.Fatal(err)
	}
	rows, err := parquet.ReadFile[row](file.Name())
	if err != nil || len(rows) != 3000 {
		t.Fatalf("%d rows, %v", len(rows), err)
	}
	if *rows[0].Item != "ação" || int64(*rows[0].Period) != day.Unix()/86400 || *rows[2998].Sum != 2998 {
		t.Fatalf("%v", rows[0])
	}
	if rows[2999].Item != nil || rows[2999].Sum != nil || *rows[2999].Period != -1 {
		t.Fatalf("%v", rows[2999])
	}
}
