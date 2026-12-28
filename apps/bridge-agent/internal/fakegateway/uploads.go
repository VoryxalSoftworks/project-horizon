package fakegateway

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// Uploads is the upload flow of the fake gateway, and the store behind its URLs.
type Uploads struct {
	// PartSize is the size of the parts that an upload in parts gets.
	PartSize int
	// Answer, when set, may answer a request in place of the gateway: a status other than 0, and its Retry-After. A status
	// under 0 breaks the connection off: nothing answers.
	Answer func(call string) (status int, retryAfter string)
	// Store is the same for a PUT to the store: "whole", or "part 3".
	Store func(call string) (status int)
	// Lifetime is how long the URL of a whole file works.
	Lifetime time.Duration

	// Statuses are what a batch is, read after read, the last one for good. Empty: committed at once.
	Statuses []string
	// Jobs is the job that each batch named.
	Jobs []any

	mu      sync.Mutex
	server  *httptest.Server
	files   map[string]*file
	calls   []string
	Batches []string // what was ingested, "<dataset>: <content>"
}

type file struct {
	size    int
	parts   map[int]string
	content string
	ends    time.Time
	arrived bool
	aborted bool
	expired bool
}

func (u *Uploads) start(t *testing.T) {
	u.PartSize, u.Lifetime, u.files = 4, time.Hour, map[string]*file{}
	u.server = httptest.NewServer(http.HandlerFunc(u.store))
	t.Cleanup(u.server.Close)
}

// Calls is every request to the gateway's upload flow and to the store, in order, but for the reads.
func (u *Uploads) Calls() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return slices.Clone(u.calls)
}

// Taken is what was ingested so far.
func (u *Uploads) Taken() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return slices.Clone(u.Batches)
}

// Lose makes the store forget every unfinished upload.
func (u *Uploads) Lose() {
	u.mu.Lock()
	defer u.mu.Unlock()
	for _, f := range u.files {
		f.aborted = true
	}
}

// Expire makes every upload so far too old to go on with.
func (u *Uploads) Expire() {
	u.mu.Lock()
	defer u.mu.Unlock()
	for _, f := range u.files {
		f.expired = true
	}
}

func (u *Uploads) serve(w http.ResponseWriter, r *http.Request, body map[string]any) {
	u.mu.Lock()
	defer u.mu.Unlock()
	path := strings.TrimPrefix(r.URL.Path, "/agent/v1/")
	if batch, ok := strings.CutPrefix(path, "batches/"); ok {
		answer(w, `{"id":%q,"status":%q}`, batch, u.status())
		return
	}
	id, verb, _ := strings.Cut(strings.TrimPrefix(path, "uploads/"), ":")
	id, part, inParts := strings.Cut(id, "/parts/")
	call := "create"
	switch {
	case inParts:
		call = "url " + part
	case verb != "":
		call = verb
	case r.Method == http.MethodGet:
		call = "read"
	}
	if call != "read" {
		u.calls = append(u.calls, call)
	}
	if u.Answer != nil {
		if status, after := u.Answer(call); status != 0 {
			refuseWith(w, status, after)
			return
		}
	}
	f := u.files[id]
	if call != "create" && f == nil {
		problem(w, http.StatusNotFound, "upload_not_found")
		return
	}
	switch call {
	case "create":
		id = strconv.Itoa(len(u.files) + 1)
		size, _ := body["size"].(float64)
		u.files[id] = &file{size: int(size), parts: map[int]string{}, ends: time.Now().Add(u.Lifetime)}
		if body["in_parts"] == true {
			answer(w, `{"upload_id":%q,"part_size":%d,"expires_at":%q}`, id, u.PartSize, time.Now().Add(time.Hour).Format(time.RFC3339))
			return
		}
		answer(w, `{"upload_id":%q,"url":%q,"headers":{"If-None-Match":"*"},"expires_at":%q}`, id,
			u.server.URL+"/"+id+"?signature=secret", time.Now().Add(-time.Hour).Format(time.RFC3339)) // this machine's clock is wrong
	case "complete":
		if !f.arrived && !f.aborted {
			etags, _ := body["etags"].([]any)
			for n, etag := range etags {
				if etag != fmt.Sprintf(`"%s-%d"`, id, n+1) {
					problem(w, http.StatusUnprocessableEntity, "invalid_parts")
					return
				}
				f.content += f.parts[n+1]
			}
			f.arrived = len(f.content) == f.size
		}
		answer(w, `{"id":%q,"status":"awaiting_file"}`, id)
	case "read":
		if f.arrived {
			answer(w, `{"id":%q,"status":"inspected"}`, id)
			return
		}
		answer(w, `{"id":%q,"status":"awaiting_file"}`, id)
	case "ingest":
		u.Batches = append(u.Batches, fmt.Sprintf("%s: %s", body["dataset"], f.content))
		u.Jobs = append(u.Jobs, body["job"])
		answer(w, `{"id":%q,"upload_id":%q,"status":%q,"rows":1}`, "batch-"+id, id, u.status())
	case "abort":
		f.aborted = true
		w.WriteHeader(http.StatusNoContent)
	default: // url N
		if f.expired {
			problem(w, http.StatusConflict, "upload_expired")
			return
		}
		answer(w, `{"url":%q,"headers":{},"expires_at":%q}`, u.server.URL+"/"+id+"/"+part+"?signature=secret",
			time.Now().Add(time.Hour).Format(time.RFC3339))
	}
}

func (u *Uploads) status() string {
	if len(u.Statuses) == 0 {
		return "committed"
	}
	now := u.Statuses[0]
	if len(u.Statuses) > 1 {
		u.Statuses = u.Statuses[1:]
	}
	return now
}

func (u *Uploads) store(w http.ResponseWriter, r *http.Request) {
	u.mu.Lock()
	defer u.mu.Unlock()
	id, part, inParts := strings.Cut(strings.TrimPrefix(r.URL.Path, "/"), "/")
	call := "whole"
	if inParts {
		call = "part " + part
	}
	u.calls = append(u.calls, call)
	f := u.files[id]
	if !inParts && time.Now().After(f.ends) {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	if !inParts && f.arrived {
		w.WriteHeader(http.StatusPreconditionFailed)
		return
	}
	if f.aborted {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	data, _ := io.ReadAll(r.Body) // only now: like a real store, it refuses without taking the bytes
	if u.Store != nil {
		if status := u.Store(call); status != 0 {
			if status == Lost { // it arrives, and the answer does not
				f.content, f.arrived = string(data), true
			}
			refuseWith(w, status, "")
			return
		}
	}
	if !inParts {
		f.content, f.arrived = string(data), len(data) == f.size
		return
	}
	number, _ := strconv.Atoi(part)
	f.parts[number] = string(data)
	w.Header().Set("ETag", fmt.Sprintf(`"%s-%d"`, id, number))
}

// NoAnswer breaks the connection off, and Lost does so after a whole file was stored.
const (
	NoAnswer = -1
	Lost     = -2
)

func refuseWith(w http.ResponseWriter, status int, after string) {
	if status < 0 {
		panic(http.ErrAbortHandler)
	}
	if after != "" {
		w.Header().Set("Retry-After", after)
	}
	problem(w, status, "test_refusal")
}

func problem(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/problem+json")
	w.WriteHeader(status)
	_, _ = fmt.Fprintf(w, `{"code":%q}`, code)
}

func answer(w http.ResponseWriter, format string, values ...any) {
	w.Header().Set("Content-Type", "application/json")
	_, _ = fmt.Fprintf(w, format, values...) // #nosec G705 -- JSON for the agent under test, never a browser
}
