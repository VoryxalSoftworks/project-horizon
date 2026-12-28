package gateway

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"time"
)

// Batch is what the gateway reports of an ingested file: statuses and counts, never a value from it.
type Batch struct {
	ID       string `json:"id"`
	UploadID string `json:"upload_id"`
	Dataset  string `json:"dataset"`
	Status   string `json:"status"`
	Rows     *int   `json:"rows"`
	Problems int    `json:"problems"`
}

// File is one extract to send as a dataset.
type File struct {
	Path        string
	Name        string // what Horizon shows; the path is never sent
	ContentType string
	Dataset     string
	Size        int64
	Job         *Job // what of the agent's plan it was read for; nil for a file that a person sends
}

// Job names the approved mapping that a file was read for, and the periods it holds: the batch replaces all of them.
type Job struct {
	MappingID string  `json:"mapping_id"`
	Version   int     `json:"version"`
	Window    *Window `json:"window,omitempty"` // none for master data
}

// Window is the first days of the first and of the last period, YYYY-MM-DD.
type Window struct {
	First string `json:"first"`
	Last  string `json:"last"`
}

// Progress is how far a file got, so that sending it again goes on from there, after a restart too. Its URL lets its
// holder write one file once: it is kept in the agent's private folder only, and never logged.
type Progress struct {
	UploadID string            `json:"upload_id,omitempty"`
	PartSize int64             `json:"part_size,omitempty"` // 0: the file goes whole, to URL
	ETags    []string          `json:"etags,omitempty"`     // what the store answered for each part that arrived
	URL      string            `json:"url,omitempty"`
	Headers  map[string]string `json:"headers,omitempty"`
	Sent     bool              `json:"sent,omitempty"` // the whole file arrived
}

type ticket struct {
	UploadID string            `json:"upload_id"`
	URL      string            `json:"url"`
	Headers  map[string]string `json:"headers"`
	PartSize int64             `json:"part_size"`
}

type upload struct {
	ID        string  `json:"id"`
	Status    string  `json:"status"`
	Rejection *string `json:"rejection"`
}

// Rejection is a file that the gateway looked at and refused, with its code.
type Rejection struct{ Code string }

func (r *Rejection) Error() string { return "the gateway rejected the file: " + r.Code }

// LakeProblem is an error that the store behind an upload URL answered.
type LakeProblem struct {
	Status     int
	RetryAfter time.Duration
}

func (p *LakeProblem) Error() string {
	return fmt.Sprintf("send the file: the upload URL answered %d", p.Status)
}

// FileError is a file that this machine could not read. It does not say which: the name is the customer's.
type FileError struct{ Err error }

func (e *FileError) Error() string { return "read the file: " + e.Err.Error() }

// Unwrap is the cause, without the path.
func (e *FileError) Unwrap() error { return e.Err }

func unreadable(err error) error {
	var path *fs.PathError
	if errors.As(err, &path) {
		err = path.Err
	}
	return &FileError{Err: err}
}

var (
	// PollEvery is how often an upload or a batch is read while it is worked on.
	PollEvery = 2 * time.Second
	// ValidatedPolls is how many more reads a validated batch gets to reach committed.
	ValidatedPolls = 15
	// PartsAbove is the size above which a file is sent in parts. A smaller one is sent again whole. The gateway says how
	// large a part is; the agent holds one in memory.
	PartsAbove int64 = 16 << 20
)

const (
	inspectPolls = 600     // reads of an upload before it is left for later: more than the gateway waits for a file
	maxPart      = 1 << 30 // a larger part is not one the agent holds in memory
	maxParts     = 10_000
)

// errStartOver says that the upload cannot be gone on with: the file needs a new one.
var errStartOver = errors.New("the upload cannot be resumed")

// Later says whether sending the same file again later can work, and the wait that was asked for (0: none). It cannot when
// the gateway refused the request or the file. An answer without a code is not the gateway's: a proxy or a load
// balancer sent it, which says nothing about the file.
func Later(err error) (time.Duration, bool) {
	var p *Problem
	var lake *LakeProblem
	var rejected *Rejection
	var file *FileError
	switch {
	case errors.As(err, &p):
		busy := p.Status == http.StatusTooManyRequests || p.Status == http.StatusRequestTimeout || p.Status >= 500
		return p.RetryAfter, busy || p.Code == "" || Refused(err)
	case errors.As(err, &lake):
		return lake.RetryAfter, true
	case errors.As(err, &rejected), errors.As(err, &file), errors.Is(err, fs.ErrNotExist):
		return 0, false
	}
	return 0, err != nil // nothing answered
}

// Faulty says whether the trouble may be with this file, rather than with a gateway or a store that is busy or away: the
// gateway answered that it failed, the store (or a proxy that looks inside) refused the bytes, or the copy cannot be read.
func Faulty(err error) bool {
	var p *Problem
	var lake *LakeProblem
	var file *FileError
	if errors.As(err, &lake) {
		return lake.Status < 500 && lake.Status != http.StatusTooManyRequests && lake.Status != http.StatusRequestTimeout
	}
	return errors.Is(err, errStartOver) || errors.As(err, &file) ||
		errors.As(err, &p) && p.Code != "" && p.Status >= 500 && p.Status != http.StatusServiceUnavailable
}

// Send sends a file as a dataset, from where progress says: an upload from the gateway, the bytes straight to the store,
// whole or in parts, then the gateway inspects the file and takes it as a batch. save is called after each step that must
// not be repeated. Returns once the batch is accepted.
func (c *Client) Send(ctx context.Context, f File, progress *Progress, save func() error) (*Batch, error) {
	fresh := progress.UploadID == ""
	batch, err := c.send(ctx, f, progress, save)
	// The URL of a whole file ends after some minutes, and only the store's clock says when: this machine's may be wrong.
	var refused *LakeProblem
	if !fresh && progress.PartSize == 0 && errors.As(err, &refused) && refused.Status == http.StatusForbidden {
		err = errStartOver
	}
	if errors.Is(err, errStartOver) {
		*progress = Progress{}
		if err := save(); err != nil {
			return nil, err
		}
		if !fresh { // once: a new upload that fails the same way is left for later
			return c.send(ctx, f, progress, save)
		}
	}
	return batch, err
}

func (c *Client) send(ctx context.Context, f File, progress *Progress, save func() error) (*Batch, error) {
	state := upload{Status: "awaiting_file"}
	var err error
	if progress.UploadID == "" {
		err = c.request(ctx, f, progress, save)
	} else {
		err = c.read(ctx, progress.UploadID, &state)
	}
	if err != nil {
		return nil, err
	}
	if state.Status == "awaiting_file" {
		if err := c.transfer(ctx, f, progress, save); err != nil {
			return nil, err
		}
		var parts any
		if progress.PartSize > 0 {
			parts = map[string]any{"etags": progress.ETags}
		}
		err := c.call(ctx, http.MethodPost, "/agent/v1/uploads/"+progress.UploadID+":complete", parts, nil)
		if err != nil {
			return nil, startOver(err)
		}
	}
	for polls := 0; state.Status == "awaiting_file"; polls++ {
		if polls == inspectPolls {
			return nil, errors.New("the gateway has not inspected the file yet")
		}
		if err := sleep(ctx); err != nil {
			return nil, err
		}
		if err := c.read(ctx, progress.UploadID, &state); err != nil {
			return nil, err
		}
	}
	if state.Status != "inspected" {
		code := "unknown"
		if state.Rejection != nil {
			code = *state.Rejection
		}
		if code == "not_received" {
			return nil, errStartOver
		}
		return nil, &Rejection{Code: code}
	}
	return c.Ingest(ctx, progress.UploadID, f)
}

// Ingest has an upload that was inspected taken as a batch. Asked again, it answers the same batch.
func (c *Client) Ingest(ctx context.Context, uploadID string, f File) (*Batch, error) {
	ask := map[string]any{"dataset": f.Dataset}
	if f.Job != nil {
		ask["job"] = f.Job
	}
	var b Batch
	if err := c.call(ctx, http.MethodPost, "/agent/v1/uploads/"+uploadID+":ingest", ask, &b); err != nil {
		return nil, err
	}
	if b.ID == "" {
		return nil, errors.New("the gateway answered no batch")
	}
	return &b, nil
}

func (c *Client) request(ctx context.Context, f File, progress *Progress, save func() error) error {
	ask := map[string]any{"filename": f.Name, "content_type": f.ContentType, "size": f.Size}
	if f.Size > PartsAbove {
		ask["in_parts"] = true
	}
	var t ticket
	if err := c.call(ctx, http.MethodPost, "/agent/v1/uploads", ask, &t); err != nil {
		return err
	}
	if t.UploadID == "" || t.PartSize < 0 || t.PartSize > maxPart || (t.PartSize == 0) == (t.URL == "") {
		return errors.New("the gateway answered no upload")
	}
	if t.PartSize > 0 && (f.Size-1)/t.PartSize >= maxParts {
		return errors.New("the gateway asked for more parts than a file may have")
	}
	*progress = Progress{UploadID: t.UploadID, PartSize: t.PartSize, URL: t.URL, Headers: t.Headers}
	return save()
}

func (c *Client) read(ctx context.Context, id string, into *upload) error {
	return startOver(c.call(ctx, http.MethodGet, "/agent/v1/uploads/"+id, nil, into))
}

// startOver turns the gateway's answers that end an upload, and not the file, into errStartOver.
func startOver(err error) error {
	var p *Problem
	if errors.As(err, &p) {
		switch p.Code {
		case "upload_not_found", "upload_expired", "invalid_parts":
			return errStartOver
		}
	}
	return err
}

// transfer sends what has not arrived yet.
func (c *Client) transfer(ctx context.Context, f File, progress *Progress, save func() error) error {
	if progress.PartSize == 0 {
		return c.whole(ctx, f, progress, save)
	}
	for start := int64(len(progress.ETags)) * progress.PartSize; start < f.Size; start += progress.PartSize {
		var t ticket
		number := strconv.Itoa(len(progress.ETags) + 1)
		err := c.call(ctx, http.MethodPost, "/agent/v1/uploads/"+progress.UploadID+"/parts/"+number, nil, &t)
		if err != nil {
			return startOver(err)
		}
		data, err := slice(f.Path, start, min(progress.PartSize, f.Size-start))
		if err != nil {
			return err
		}
		etag, err := c.put(ctx, t.URL, t.Headers, data)
		var refused *LakeProblem
		if errors.As(err, &refused) && refused.Status == http.StatusNotFound {
			return errStartOver // the store removed the unfinished upload
		}
		if err != nil {
			return err
		}
		if etag == "" {
			return errors.New("send the file: the upload URL answered no ETag")
		}
		progress.ETags = append(progress.ETags, etag)
		if err := save(); err != nil {
			return err
		}
	}
	return nil
}

func (c *Client) whole(ctx context.Context, f File, progress *Progress, save func() error) error {
	if progress.Sent {
		return nil
	}
	data, err := slice(f.Path, 0, f.Size)
	if err != nil {
		return err
	}
	_, err = c.put(ctx, progress.URL, progress.Headers, data)
	var refused *LakeProblem
	// 412: the file is there already. It arrived before, and the answer did not.
	there := errors.As(err, &refused) && refused.Status == http.StatusPreconditionFailed
	if err != nil && !there {
		return err
	}
	progress.Sent, progress.URL, progress.Headers = true, "", nil
	return save()
}

// slice reads a piece of a file. The file is closed before the piece is sent, so that on Windows too it can be removed
// meanwhile.
func slice(path string, start, length int64) ([]byte, error) {
	file, err := os.Open(path) // #nosec G304 -- a file the operator named, or the agent's own copy
	if err != nil {
		return nil, unreadable(err)
	}
	defer file.Close()
	data := make([]byte, length)
	if _, err := io.ReadFull(io.NewSectionReader(file, start, length), data); err != nil {
		return nil, unreadable(err)
	}
	return data, nil
}

// put sends bytes to an upload URL and returns the ETag. Its errors never hold the URL, which is a credential.
func (c *Client) put(ctx context.Context, to string, headers map[string]string, data []byte) (string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, to, bytes.NewReader(data))
	if err != nil {
		return "", errors.New("the gateway answered an upload URL that is none")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	res, err := c.lake.Do(req)
	if err != nil {
		var inner *url.Error
		if errors.As(err, &inner) {
			err = inner.Err
		}
		return "", fmt.Errorf("send the file: %w", err)
	}
	_ = res.Body.Close() // nothing in it is read: the status and the ETag say it all
	if res.StatusCode >= 300 {
		return "", &LakeProblem{Status: res.StatusCode, RetryAfter: retryAfter(res.Header)}
	}
	return res.Header.Get("ETag"), nil
}

// Abort tells the gateway that an upload will not be finished, so that the parts that arrived are deleted.
func (c *Client) Abort(ctx context.Context, uploadID string) error {
	return c.call(ctx, http.MethodPost, "/agent/v1/uploads/"+uploadID+":abort", nil, nil)
}

// Wait reads an accepted batch until it has ended.
func (c *Client) Wait(ctx context.Context, b *Batch) (*Batch, error) {
	id, validated := b.ID, 0
	// A validated batch of most datasets goes on to committed; a hierarchy batch stays validated. Wait a while.
	for b.Status == "staging" || b.Status == "staged" || b.Status == "validated" && validated < ValidatedPolls {
		if b.Status == "validated" {
			validated++
		}
		if err := sleep(ctx); err != nil {
			return nil, err
		}
		if err := c.call(ctx, http.MethodGet, "/agent/v1/batches/"+id, nil, b); err != nil {
			return nil, err
		}
	}
	return b, nil
}

// Batch reads a batch.
func (c *Client) Batch(ctx context.Context, id string) (*Batch, error) {
	var b Batch
	err := c.call(ctx, http.MethodGet, "/agent/v1/batches/"+id, nil, &b)
	return &b, err
}

// Describe is the file at path, to send as a dataset.
func Describe(path, contentType, dataset string) (File, fs.FileInfo, error) {
	info, err := os.Stat(path)
	if err != nil {
		return File{}, nil, err
	}
	if !info.Mode().IsRegular() || info.Size() == 0 {
		return File{}, nil, errors.New("not a file with something in it")
	}
	return File{Path: path, Name: filepath.Base(path), ContentType: contentType, Dataset: dataset, Size: info.Size()}, info, nil
}

func sleep(ctx context.Context) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(PollEvery):
		return nil
	}
}
