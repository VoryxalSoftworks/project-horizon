// Package extract runs the jobs of the agent's plan: it finds the periods of a table that changed, reads them whole, and has
// them sent.
//
// A batch replaces everything of its grain between its first and its last period, so what is sent is always whole periods,
// never only the rows that changed. That also makes sending something twice harmless. What is remembered (State) moves only
// after Horizon committed what was read; a run that stops anywhere is repeated from there.
package extract

import (
	"context"
	"errors"
	"log/slog"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/source"
)

const (
	// maxBytes is the largest file sent, a little under what an upload may be (500 MB).
	maxBytes = 480 << 20
	// maxMaster is how many rows Horizon takes of master data in one file.
	maxMaster = 2_000_000
	// retryAfter is when a run is tried again that failed because something was away or busy.
	retryAfter = 15 * time.Minute
	// lostRows is how many rows a period may lose without a doubt about the source, however few it has left.
	lostRows = 10
	// whole is the key of the digest of master data.
	whole = "all"
)

// OK is the code of a run that ended well, whether or not there was something to send.
const OK = "ok"

// Stop is why a run ended early: a code for the log and for Horizon, never a value or a message of another program.
type Stop struct {
	Code string
	// Passing says that trying again soon may work, with nothing changed; After is the wait that was asked for.
	Passing bool
	After   time.Duration
}

func (s *Stop) Error() string { return s.Code }

// Sender sends a file to Horizon and waits until its batch is committed. Its errors are a *Stop or the context's.
type Sender interface {
	// Send calls started once the upload has an id, before Horizon can take the file as a batch.
	Send(ctx context.Context, file gateway.File, started func(uploadID string) error) error
	// Resume waits for the batch of an upload that Send had started. A false answer: there is none, and there will be none.
	Resume(ctx context.Context, uploadID string, file gateway.File) (bool, error)
}

// Runner runs jobs, one at a time.
type Runner struct {
	Dir    string
	Owner  string
	Open   source.Database
	Sender Sender
	Log    *slog.Logger
	Now    func() time.Time // the agent's clock: it says when to run, and nothing about the data
	// Limit is the largest file, for tests.
	Limit int64
}

// run is one run of one job.
type run struct {
	*Runner
	job    plan.Job
	source source.Source
	state  *State
	reader source.Reader
	sent   int
}

// Run runs a job and says how it went. The error is the context's, or one of this machine's disk.
func (r *Runner) Run(ctx context.Context, sources []source.Source, job plan.Job) (*gateway.JobReport, error) {
	state, err := LoadState(r.Dir, r.Owner, job)
	if err != nil {
		return nil, err
	}
	state.Started, state.Retry = r.Now(), time.Time{}
	if err := state.save(r.Dir, job.MappingID); err != nil {
		return nil, err
	}
	one := &run{Runner: r, job: job, state: state}
	err = one.do(ctx, sources)
	one.close()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	report := &gateway.JobReport{MappingID: job.MappingID, Version: job.Version, Code: OK, At: r.Now().UTC(), ReadThrough: state.Through}
	var failure *source.Failure
	var stop *Stop
	switch {
	case err == nil:
		r.Log.Info("job done", "mapping", job.MappingID, "batches", one.sent, "read_through", state.Through)
	case errors.As(err, &failure):
		report.Code, report.DatabaseCode = failure.Code, failure.Database
		if failure.Passing() {
			state.Retry = r.Now().Add(retryAfter)
		}
	case errors.As(err, &stop):
		report.Code = stop.Code
		if stop.Passing {
			state.Retry = r.Now().Add(max(retryAfter, stop.After))
		}
	default:
		return nil, err
	}
	if err != nil {
		r.Log.Warn("job stopped", "mapping", job.MappingID, "version", job.Version, "reason", err.Error())
	}
	state.Last = report
	return report, state.save(r.Dir, job.MappingID)
}

func (r *run) do(ctx context.Context, sources []source.Source) error {
	if err := r.settle(ctx); err != nil {
		return err
	}
	var err error
	if r.source, err = source.Find(sources, r.job.Mapping.Source); err != nil {
		return err
	}
	if err := r.open(ctx); err != nil {
		return err
	}
	if r.job.Mapping.Grain == nil || source.Today(r.job.Mapping) {
		return r.list(ctx)
	}
	return r.periods(ctx)
}

// settle waits for a file that was sent before the agent stopped: an old one must not be committed over a new one.
func (r *run) settle(ctx context.Context) error {
	s := r.state.Sending
	if s == nil {
		return nil
	}
	file := gateway.File{Dataset: s.Dataset, Job: &gateway.Job{MappingID: r.job.MappingID, Version: s.Version}}
	if s.First != "" {
		file.Job.Window = &gateway.Window{First: s.First, Last: s.Last}
	}
	committed, err := r.Sender.Resume(ctx, s.UploadID, file)
	var stop *Stop
	if errors.As(err, &stop) && !stop.Passing { // it ended, and was not taken: the run reads it again
		committed, err = false, nil
	}
	if err != nil {
		return err
	}
	if committed && s.Version == r.job.Version && s.Approval == r.job.Approval {
		r.keep(*s)
	}
	r.state.Sending = nil
	return r.save()
}

func (r *run) save() error { return r.state.save(r.Dir, r.job.MappingID) }

// keep remembers what was committed.
func (r *run) keep(s Sending) {
	maps.Copy(r.state.Digests, s.Digests)
}

func (r *run) open(ctx context.Context) (err error) {
	if r.reader != nil {
		return nil
	}
	if !r.source.Open(r.Now()) {
		return &Stop{Code: "outside_hours", Passing: true}
	}
	r.reader, err = r.Open(ctx, r.source, r.job.Mapping)
	return err
}

// close ends the connection. The customer's database never has one of ours open while a file is on its way.
func (r *run) close() {
	if r.reader != nil {
		r.reader.Close()
		r.reader = nil
	}
}

// list reads what is always read whole: master data, or the stock balance of the database's current day.
func (r *run) list(ctx context.Context) error {
	w, name := window{}, whole
	if today := r.reader.Clock().Day; source.Today(r.job.Mapping) {
		w, name = window{today, today}, key(today)
	}
	path, digests, err := r.read(ctx, w)
	defer remove(path)
	if errors.Is(err, errTooLarge) {
		return &Stop{Code: "extract_too_large"}
	}
	if err != nil {
		return err
	}
	now := digests[name]
	if r.job.Mapping.Grain == nil && now.Rows > maxMaster {
		return &Stop{Code: "too_many_rows"}
	}
	var before Digest // of the last list, or the last day, that was sent
	for _, before = range r.state.Digests {
	}
	if now.Rows == 0 && before.Rows == 0 {
		return &Stop{Code: "no_rows"}
	}
	if now.Rows == 0 || dropped(before, now) {
		return &Stop{Code: "rows_dropped"}
	}
	// Horizon loads the three hierarchy files together, once a new one of each is there. So each is sent every time, or a
	// change of one would wait for the other two for ever.
	if r.state.Digests[name] != now || strings.HasPrefix(r.job.Mapping.Dataset, "hierarchy_") {
		if err := r.send(ctx, path, w, digests); err != nil {
			return err
		}
	}
	r.state.Digests = map[string]Digest{name: now}
	if name != whole {
		r.state.Through = name
	}
	return r.save()
}

// errEmpty says that a window has no row, and no period is known that has some and could go with it.
var errEmpty = errors.New("no row to send")

// periods reads the periods that changed, or all of them a year at a time. Only periods that have ended are read.
func (r *run) periods(ctx context.Context) error {
	m, clock := r.job.Mapping, r.reader.Clock()
	bucket := m.Grain.Bucket
	first, last := source.Start(bucket, day(*m.HistoryFrom)), source.Next(bucket, source.Start(bucket, clock.Day), -1)
	if last.Before(first) {
		return nil
	}
	mark := ""
	var err error
	if m.Watermark != nil {
		if mark, err = r.reader.Mark(ctx); err != nil { // before anything else: what changes from here on is above it
			return err
		}
	}
	s := r.state
	every := time.Duration(m.Reread.FullEveryDays) * 24 * time.Hour
	if s.Full == nil && (s.Whole.IsZero() || clock.Now.Sub(s.Whole) >= every || clock.Now.Before(s.Whole)) {
		s.Full = &Full{Mark: mark, Next: key(first), Began: clock.Now}
		if err := r.save(); err != nil {
			return err
		}
		r.warnSlow(ctx)
	}
	var todo []window
	if s.Full != nil {
		if next := day(s.Full.Next); !next.After(last) {
			todo = split(bucket, window{next, last})
		}
	} else {
		if todo, err = r.changed(ctx, first, last); err != nil {
			return err
		}
	}
	if err := r.each(ctx, todo, first, last); err != nil {
		return err
	}
	if s.Full != nil {
		if err := r.empty(ctx, first, last); err != nil {
			return err
		}
		mark, s.Whole, s.Full = s.Full.Mark, s.Full.Began, nil
	}
	s.Mark, s.Through = mark, key(last)
	return r.save()
}

// empty sends the periods without a row that a full read could not send by themselves, now that others are known.
func (r *run) empty(ctx context.Context, first, last time.Time) error {
	bucket := r.job.Mapping.Grain.Bucket
	var unknown []time.Time
	for at := first; !at.After(last); at = source.Next(bucket, at, 1) {
		if _, ok := r.state.Digests[key(at)]; !ok {
			unknown = append(unknown, at)
		}
	}
	for _, w := range windows(bucket, unknown) {
		if err := r.open(ctx); err != nil {
			return err
		}
		err := r.stretch(ctx, w, first, last)
		if errors.Is(err, errEmpty) {
			return &Stop{Code: "no_rows"}
		}
		if errors.Is(err, errTooLarge) {
			return &Stop{Code: "extract_too_large"}
		}
		if err != nil {
			return err
		}
	}
	return nil
}

// each reads and sends one window after the other.
func (r *run) each(ctx context.Context, todo []window, first, last time.Time) error {
	s, bucket := r.state, r.job.Mapping.Grain.Bucket
	for len(todo) > 0 {
		w := todo[0]
		todo = todo[1:]
		if err := r.open(ctx); err != nil {
			return err
		}
		err := r.stretch(ctx, w, first, last)
		if errors.Is(err, errTooLarge) {
			r.close() // the query is given up half-way
			parts := halves(bucket, w)
			if parts == nil {
				return &Stop{Code: "extract_too_large"}
			}
			todo = append(parts, todo...)
			continue
		}
		if errors.Is(err, errEmpty) {
			if s.Full == nil {
				return &Stop{Code: "rows_dropped"}
			}
			r.close()
			err = nil // for the end of the full read
		}
		if err != nil {
			return err
		}
		if s.Full != nil {
			s.Full.Next = key(source.Next(bucket, w.last, 1))
		}
		if err := r.save(); err != nil {
			return err
		}
	}
	return nil
}

// changed is what a run between two full reads reads: the periods with a changed row, the last few, and the ones since the
// last run.
func (r *run) changed(ctx context.Context, first, last time.Time) ([]window, error) {
	m := r.job.Mapping
	bucket := m.Grain.Bucket
	from := source.Next(bucket, last, 1-m.Reread.Periods)
	if since := source.Next(bucket, day(r.state.Through), 1); r.state.Through != "" && since.Before(from) {
		from = since
	}
	if from.Before(first) {
		from = first
	}
	var all []time.Time
	for at := from; !at.After(last); at = source.Next(bucket, at, 1) {
		all = append(all, at)
	}
	if m.Watermark != nil {
		found, err := r.reader.Changed(ctx, r.state.Mark, first, last)
		if err != nil {
			return nil, err
		}
		all = append(all, found...)
	}
	return windows(bucket, all), nil
}

// stretch reads the periods of a window, and sends them if one of them is not as it was sent before.
func (r *run) stretch(ctx context.Context, w window, first, last time.Time) error {
	path, digests, err := r.read(ctx, w)
	defer func() { remove(path) }()
	if err != nil {
		return err
	}
	different, rows := false, int64(0)
	for one, now := range digests {
		was := r.state.Digests[one]
		if dropped(was, now) {
			return &Stop{Code: "rows_dropped"}
		}
		rows += now.Rows
		different = different || now != was
	}
	if !different {
		r.close()
		return nil
	}
	if rows == 0 { // Horizon refuses a batch without a row, so the periods go with one that has some
		wider, ok := r.widen(w, first, last)
		if !ok {
			return errEmpty
		}
		return r.stretch(ctx, wider, first, last)
	}
	return r.send(ctx, path, w, digests)
}

// widen stretches a window to the closest period outside it that was sent with rows.
func (r *run) widen(w window, first, last time.Time) (window, bool) {
	bucket := r.job.Mapping.Grain.Bucket
	for before, after := w.first, w.last; before.After(first) || after.Before(last); {
		if before = source.Next(bucket, before, -1); !before.Before(first) && r.state.Digests[key(before)].Rows > 0 {
			return window{before, w.last}, true
		}
		if after = source.Next(bucket, after, 1); !after.After(last) && r.state.Digests[key(after)].Rows > 0 {
			return window{w.first, after}, true
		}
	}
	return w, false
}

// dropped says that a period has so few rows left that the source is in doubt: a lost right, a broken view or half a
// restore must not erase history. An approval accepts the new numbers. A few rows less are no reason to stop.
func dropped(before, now Digest) bool {
	return now.Rows*2 < before.Rows && before.Rows-now.Rows > lostRows
}

// read writes the rows of a window to a file, and makes the digest of each of its periods. Rows are never held.
func (r *run) read(ctx context.Context, w window) (string, map[string]Digest, error) {
	folder := filepath.Join(r.Dir, WorkFolder)
	if err := os.MkdirAll(folder, 0o700); err != nil {
		return "", nil, err
	}
	file, err := os.CreateTemp(folder, r.job.MappingID+"-*.parquet")
	if err != nil {
		return "", nil, err
	}
	defer file.Close()
	m := r.job.Mapping
	columns, at := source.Columns(m), -1
	for i, one := range columns {
		if one.Name == source.Period(m) {
			at = i
		}
	}
	found := map[string]*adder{}
	if at < 0 {
		found[whole] = &adder{}
	} else {
		for one := w.first; !one.After(w.last); one = source.Next(m.Grain.Bucket, one, 1) {
			found[key(one)] = &adder{}
		}
	}
	limit := r.Limit
	if limit == 0 {
		limit = maxBytes
	}
	out := newTable(file, columns, limit)
	var scratch []byte
	err = r.reader.Rows(ctx, w.first, w.last, func(row []any) error {
		name := whole
		if at >= 0 {
			period, _ := row[at].(time.Time)
			name = key(period)
		}
		sum := found[name]
		if sum == nil {
			return &source.Failure{Code: "invalid_value", Name: source.Period(m)}
		}
		scratch = sum.add(row, scratch)
		return out.add(row)
	})
	if err != nil {
		return file.Name(), nil, err
	}
	if _, err := out.close(); err != nil {
		return file.Name(), nil, err
	}
	digests := map[string]Digest{}
	for name, sum := range found {
		digests[name] = sum.digest()
	}
	return file.Name(), digests, nil
}

func remove(path string) {
	if path != "" {
		_ = os.Remove(path)
	}
}

// send has a file committed, and remembers what was in it.
func (r *run) send(ctx context.Context, path string, w window, digests map[string]Digest) error {
	r.close()
	m := r.job.Mapping
	file, _, err := gateway.Describe(path, "application/vnd.apache.parquet", m.Dataset)
	if err != nil {
		return err
	}
	file.Name = m.Dataset + ".parquet"
	file.Job = &gateway.Job{MappingID: r.job.MappingID, Version: r.job.Version}
	s := Sending{Dataset: m.Dataset, Version: r.job.Version, Approval: r.job.Approval, Digests: digests}
	if m.Grain != nil {
		s.First, s.Last = key(w.first), key(w.last)
		file.Job.Window = &gateway.Window{First: s.First, Last: s.Last}
	}
	err = r.Sender.Send(ctx, file, func(uploadID string) error {
		s.UploadID = uploadID
		r.state.Sending = &s
		return r.save()
	})
	var stop *Stop
	if err != nil && (!errors.As(err, &stop) || stop.Passing) {
		return err // it may still be committed: the next run waits for it first
	}
	r.state.Sending = nil
	if err != nil {
		return errors.Join(err, r.save())
	}
	r.keep(s)
	r.sent++
	return r.save()
}

func (r *run) warnSlow(ctx context.Context) {
	if slow, err := r.reader.Slow(ctx); err == nil && len(slow) > 0 {
		r.Log.Warn("columns without an index: each run reads the whole table", "mapping", r.job.MappingID, "columns", slow)
	}
}
