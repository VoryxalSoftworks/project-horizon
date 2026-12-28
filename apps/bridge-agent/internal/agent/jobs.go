package agent

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/extract"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/queue"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/source"
)

const (
	// planEvery is how often the job plan is asked for.
	planEvery = 5 * time.Minute
	// jobsEvery is how often the agent looks for a job that is due.
	jobsEvery = 20 * time.Second
	// sendFor is how long a file that was read is tried again while the gateway is busy or away. After it, the database
	// is read again later: what was read is not kept, since the database has it.
	sendFor = time.Hour
	// settleFor is how long a run waits for its batch. The next run of the job goes on waiting.
	settleFor = time.Hour
)

var (
	// settleEvery is how often a batch is read while it is worked on.
	settleEvery = 5 * time.Second
	// jobWait is the first wait before a file is sent again. Each next one is twice as long.
	jobWait = firstWait
)

// Reports holds how the last run of each job went, until Horizon knows.
type Reports struct {
	mu  sync.Mutex
	all map[string]gateway.JobReport
}

// add keeps the newest report of a job.
func (r *Reports) add(one gateway.JobReport) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.all == nil {
		r.all = map[string]gateway.JobReport{}
	}
	if known, ok := r.all[one.MappingID]; !ok || !one.At.Before(known.At) {
		r.all[one.MappingID] = one
	}
}

// take is what is new, at most as many as a plan has jobs.
func (r *Reports) take() []gateway.JobReport {
	r.mu.Lock()
	defer r.mu.Unlock()
	var some []gateway.JobReport
	for id, one := range r.all {
		if len(some) == plan.MaxJobs {
			break
		}
		some = append(some, one)
		delete(r.all, id)
	}
	return some
}

// back returns what a heartbeat could not say.
func (r *Reports) back(taken []gateway.JobReport) {
	for _, one := range taken {
		r.add(one)
	}
}

// runJobs runs the jobs of the plan when they are due, one at a time, until ctx ends.
func (a *Agent) runJobs(ctx context.Context) {
	_ = os.RemoveAll(filepath.Join(a.Dir, extract.WorkFolder)) // what a run that was stopped left
	runner := &extract.Runner{
		Dir: a.Dir, Owner: a.owner, Open: source.Connect, Sender: jobSender{a}, Log: a.Log, Now: time.Now,
	}
	var jobs *plan.Plan
	var next time.Time
	var problem string
	for ctx.Err() == nil {
		if now := time.Now(); !now.Before(next) {
			next = now.Add(planEvery)
			taken, err := a.Plan(ctx)
			said := ""
			if err == nil {
				if jobs == nil && taken != nil {
					a.lastReports(taken.Jobs)
				}
				jobs = taken
			} else {
				said = err.Error()
			}
			if said != "" && said != problem && ctx.Err() == nil {
				a.Log.Warn("no job plan", "error", err)
			}
			problem = said
		}
		ran := false
		if jobs != nil {
			ran = a.runDue(ctx, runner, jobs.Jobs)
		}
		if ran {
			continue // the next one that is due, with a look at the plan first when it is time
		}
		select {
		case <-ctx.Done():
		case <-time.After(jobsEvery):
		}
	}
}

// lastReports has the next heartbeat say how the jobs went before this start, which the one before may not have said.
func (a *Agent) lastReports(jobs []plan.Job) {
	for _, job := range jobs {
		if state, err := extract.LoadState(a.Dir, a.owner, job); err == nil && state.Last != nil {
			a.Reports.add(*state.Last)
		}
	}
}

// runDue runs the job that is due and waited longest, and says whether there was one.
func (a *Agent) runDue(ctx context.Context, runner *extract.Runner, jobs []plan.Job) bool {
	sources, err := source.Load(a.Dir)
	if err != nil {
		a.Log.Error("the sources cannot be read", "error", err)
		return false
	}
	waiting, err := a.mine()
	if err != nil {
		a.Log.Error("the queue could not be read", "error", err)
		return false
	}
	var due *plan.Job
	var oldest time.Time
	for i, job := range jobs {
		// What waits in the queue was read before, and would replace what this job sends.
		if slices.ContainsFunc(waiting, func(e queue.Extract) bool { return e.Dataset == job.Mapping.Dataset }) {
			continue
		}
		state, err := extract.LoadState(a.Dir, a.owner, job)
		if err != nil {
			a.Log.Error("what is known of a job cannot be read", "mapping", job.MappingID, "error", err)
			continue
		}
		if !extract.Due(state, job.Mapping.Schedule, runner.Now()) {
			continue
		}
		if s, err := source.Find(sources, job.Mapping.Source); err == nil && !s.Open(runner.Now()) {
			continue
		}
		if due == nil || state.Started.Before(oldest) {
			due, oldest = &jobs[i], state.Started
		}
	}
	if due == nil {
		return false
	}
	report, err := runner.Run(ctx, sources, *due)
	if err != nil {
		if ctx.Err() == nil {
			a.Log.Error("a job could not run on this machine", "mapping", due.MappingID, "error", err)
		}
		return false // a pause: the same trouble is there at once again
	}
	a.Reports.add(*report)
	return true
}

// jobSender sends what a job read. It does not use the queue: a file that waited there could be dropped, or be older than
// what the next run reads.
type jobSender struct{ a *Agent }

func (s jobSender) Send(ctx context.Context, file gateway.File, started func(uploadID string) error) error {
	var progress gateway.Progress
	wait, until := jobWait, time.Now().Add(sendFor)
	for {
		known := progress.UploadID
		batch, err := s.a.Client.Send(ctx, file, &progress, func() error {
			if progress.UploadID == "" || progress.UploadID == known {
				return nil
			}
			known = progress.UploadID
			return started(known)
		})
		if err == nil {
			return s.settled(ctx, batch)
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		asked, later := gateway.Later(err)
		if !later {
			s.abort(progress)
			return refused(err)
		}
		pause := max(wait, asked)
		if time.Now().Add(pause).After(until) {
			s.abort(progress)
			return &extract.Stop{Code: "gateway_unavailable", Passing: true, After: asked}
		}
		s.a.Log.Warn("what a job read could not be sent now", "error", err)
		wait = min(2*wait, maxWait)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(pause):
		}
	}
}

func (s jobSender) abort(progress gateway.Progress) {
	if progress.PartSize == 0 || progress.UploadID == "" {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), abortTimeout)
	defer cancel()
	_ = s.a.Client.Abort(ctx, progress.UploadID) // best effort: the store removes the parts later anyway
}

func (s jobSender) Resume(ctx context.Context, uploadID string, file gateway.File) (bool, error) {
	batch, err := s.a.Client.Ingest(ctx, uploadID, file)
	if err != nil {
		if ctx.Err() != nil {
			return false, ctx.Err()
		}
		if asked, later := gateway.Later(err); later {
			return false, &extract.Stop{Code: "gateway_unavailable", Passing: true, After: asked}
		}
		return false, nil // it never became a batch
	}
	if err := s.settled(ctx, batch); err != nil {
		return false, err
	}
	return true, nil
}

// settled waits until a batch has ended, and is an error unless Horizon took it.
func (s jobSender) settled(ctx context.Context, batch *gateway.Batch) error {
	id, dataset := batch.ID, batch.Dataset
	for until := time.Now().Add(settleFor); ; {
		switch batch.Status {
		case "committed":
			return nil
		case "quarantined", "failed":
			return &extract.Stop{Code: "batch_" + batch.Status}
		case "validated":
			if strings.HasPrefix(dataset, "hierarchy_") {
				return nil // it waits for the other two hierarchy files, and is loaded with them
			}
		}
		if time.Now().After(until) {
			return &extract.Stop{Code: "batch_pending", Passing: true}
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(settleEvery):
		}
		next, err := s.a.Client.Batch(ctx, id)
		if err == nil {
			batch = next
			continue
		}
		if _, later := gateway.Later(err); !later {
			return refused(err)
		}
	}
}

// refused is why the gateway did not take a file: its own code when it is one that a report may hold.
func refused(err error) error {
	var problem *gateway.Problem
	var rejected *gateway.Rejection
	switch {
	case errors.As(err, &problem) && extract.IsCode(problem.Code):
		return &extract.Stop{Code: problem.Code}
	case errors.As(err, &rejected) && extract.IsCode("file_"+rejected.Code):
		return &extract.Stop{Code: "file_" + rejected.Code}
	}
	return &extract.Stop{Code: "gateway_refused"}
}
