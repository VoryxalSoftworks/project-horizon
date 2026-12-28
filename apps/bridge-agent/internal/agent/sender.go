package agent

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"math/rand/v2"
	"os"
	"slices"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/queue"
)

const (
	firstWait = 5 * time.Second
	maxWait   = 15 * time.Minute
	// maxAsked is the longest Retry-After that is followed: the daily quota asks for one until midnight UTC.
	maxAsked = 24 * time.Hour
	// lookEvery is how often the queue is looked at while nothing is due: a command may have added to it.
	lookEvery = 10 * time.Second
	// maxFaults is how often one extract may be in trouble by itself before the other datasets stop waiting for it.
	maxFaults    = 10
	abortTimeout = 10 * time.Second
)

// Upload sends one file as a dataset and waits for its batch. When the gateway is busy or away, or other extracts wait
// already, a copy goes to the queue and the answer is nil: the running agent sends it.
func (a *Agent) Upload(ctx context.Context, path, contentType, dataset string) (*gateway.Batch, error) {
	file, before, err := gateway.Describe(path, contentType, dataset)
	if err != nil {
		return nil, err
	}
	waiting, err := a.mine()
	if err != nil {
		return nil, err
	}
	extract := queue.Extract{Owner: a.owner, Dataset: dataset, ContentType: contentType, Name: file.Name, Size: file.Size}
	if len(waiting) == 0 {
		batch, err := a.Client.Send(ctx, file, &extract.Progress, func() error { return nil })
		if err == nil {
			if batch, err = a.Client.Wait(ctx, batch); err != nil {
				return nil, fmt.Errorf("the gateway took the file, but its result could not be read: %w", err)
			}
			return batch, nil
		}
		asked, later := gateway.Later(err)
		if !later || ctx.Err() != nil || gateway.Refused(err) {
			a.abort(extract)
			return nil, err
		}
		a.Log.Warn("the file could not be sent now", "error", err)
		a.delay(&extract, asked)
	}
	after, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if after.Size() != before.Size() || !after.ModTime().Equal(before.ModTime()) {
		a.abort(extract) // the parts that arrived are of another content
		extract.Progress, extract.Size = gateway.Progress{}, after.Size()
	}
	dropped, err := a.Queue.Add(path, extract)
	a.abort(dropped...)
	if err != nil {
		a.abort(extract)
		return nil, fmt.Errorf("the file could not be sent, nor kept: %w", err)
	}
	return nil, nil
}

// sendQueued sends what waits, the oldest first, until ctx ends.
func (a *Agent) sendQueued(ctx context.Context) {
	for {
		wait, err := a.sendNext(ctx)
		if err != nil {
			a.Log.Error("the queue could not be worked on", "error", err)
			wait = lookEvery
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
	}
}

// sendNext drops what is over the queue's bounds, then sends the first extract if it is due. Returns how long to wait
// before the next look.
func (a *Agent) sendNext(ctx context.Context) (time.Duration, error) {
	dropped, err := a.Queue.Trim()
	a.abort(dropped...)
	if err != nil {
		return 0, err
	}
	waiting, err := a.mine()
	if err != nil {
		return 0, err
	}
	e, wait := a.due(waiting)
	if e == nil {
		return wait, nil
	}
	batch, err := a.Client.Send(ctx, e.File(), &e.Progress, func() error {
		e.Failures = 0 // a step forward
		return a.Queue.Save(e)
	})
	if err == nil {
		a.Log.Info("extract sent", "extract", e.ID, "dataset", e.Dataset, "bytes", e.Size, "batch", batch.ID)
		return 0, a.Queue.Remove(e)
	}
	if ctx.Err() != nil {
		return 0, nil // the agent stops: the next run goes on from here
	}
	asked, later := gateway.Later(err)
	var unread *gateway.FileError
	switch {
	case errors.Is(err, fs.ErrNotExist): // dropped by a command that needed the room, which logged it
		a.abort(*e)
		return 0, a.Queue.Remove(e)
	case !later && !errors.As(err, &unread): // the agent's own copy may be readable again, so that is no refusal
		a.abort(*e)
		a.Log.Error("extract dropped: the gateway refuses it", "extract", e.ID, "dataset", e.Dataset, "bytes", e.Size,
			"error", err)
		return 0, a.Queue.Remove(e)
	}
	a.delay(e, asked)
	if gateway.Faulty(err) {
		if e.Faults++; e.Faults == maxFaults {
			a.Log.Error("an extract keeps failing; other datasets go before it", "extract", e.ID, "dataset", e.Dataset)
		}
	}
	a.Log.Warn("extract not sent; trying again later", "extract", e.ID, "dataset", e.Dataset,
		"next", e.NotBefore.UTC().Format(time.RFC3339), "error", err)
	if err := a.Queue.Save(e); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return 0, err
	}
	return 0, nil
}

// mine is what waits and was read for this agent. After a new enrolment, a process that still runs with the certificate
// before finds extracts of the new agent: it must not send them.
func (a *Agent) mine() ([]queue.Extract, error) {
	waiting, err := a.Queue.List()
	return slices.DeleteFunc(waiting, func(e queue.Extract) bool { return e.Owner != a.owner }), err
}

// due is the extract to send now, or nil and how long to wait. That is the oldest one: while it has to wait, so do the
// others, since a gateway that is busy or away is so for all. One that keeps failing by itself holds up only its own
// dataset, where a later extract may replace the rows of an earlier one and must not be overtaken.
func (a *Agent) due(waiting []queue.Extract) (*queue.Extract, time.Duration) {
	next, held := lookEvery, map[string]bool{}
	for i := range waiting {
		e := &waiting[i]
		if held[e.Dataset] {
			continue
		}
		left := e.NotBefore.Sub(a.Queue.Now())
		if left <= 0 || left > maxAsked+time.Minute { // further away than any wait: the clock was set back
			return e, 0
		}
		next = min(next, left)
		if e.Faults < maxFaults {
			break
		}
		held[e.Dataset] = true
	}
	return nil, next
}

// delay sets when an extract is tried again: 5 s, twice as long after each failure up to 15 min, and never before the
// gateway asked for. A little chance on top keeps agents that lost the same gateway from coming back together.
func (a *Agent) delay(e *queue.Extract, asked time.Duration) {
	e.Failures++
	wait := min(firstWait<<min(e.Failures-1, 10), maxWait)
	wait = max(wait, min(asked, maxAsked))
	wait += time.Duration(rand.Int64N(int64(min(wait/5, time.Minute)) + 1)) //nolint:gosec // G404: only spreads the load
	e.NotBefore = a.Queue.Now().Add(wait)
}

// abort lets the gateway delete the parts of extracts that will not be sent. Best effort: the link may be down, and the
// store removes unfinished uploads after some days anyway.
func (a *Agent) abort(extracts ...queue.Extract) {
	for _, e := range extracts {
		if e.Progress.PartSize == 0 || e.Owner != a.owner {
			continue
		}
		ctx, cancel := context.WithTimeout(context.Background(), abortTimeout)
		if err := a.Client.Abort(ctx, e.Progress.UploadID); err != nil {
			a.Log.Warn("the parts of a dropped extract were not deleted now; the store does it later", "error", err)
		}
		cancel()
	}
}
