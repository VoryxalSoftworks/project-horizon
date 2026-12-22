package gateway

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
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

type ticket struct {
	UploadID string            `json:"upload_id"`
	URL      string            `json:"url"`
	Headers  map[string]string `json:"headers"`
}

type upload struct {
	ID        string  `json:"id"`
	Status    string  `json:"status"`
	Rejection *string `json:"rejection"`
}

// PollEvery is how often an upload or a batch is read while it is worked on.
var PollEvery = 2 * time.Second

// ValidatedPolls is how many more reads a validated batch gets to reach committed.
var ValidatedPolls = 15

// Upload sends a file as a dataset: a write-once URL from the gateway, the bytes straight to it, then the
// gateway inspects and ingests it. Returns the batch once it has ended.
func (c *Client) Upload(ctx context.Context, path, contentType, dataset string) (*Batch, error) {
	file, err := os.Open(path) // #nosec G304 -- a file the operator named
	if err != nil {
		return nil, err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	var t ticket
	request := map[string]any{"filename": filepath.Base(path), "content_type": contentType, "size": info.Size()}
	if err := c.call(ctx, http.MethodPost, "/agent/v1/uploads", request, &t); err != nil {
		return nil, err
	}
	put, err := http.NewRequestWithContext(ctx, http.MethodPut, t.URL, file)
	if err != nil {
		return nil, err
	}
	put.ContentLength = info.Size()
	for k, v := range t.Headers {
		put.Header.Set(k, v)
	}
	res, err := c.lake.Do(put)
	if err != nil {
		return nil, fmt.Errorf("send the file: %w", err)
	}
	_ = res.Body.Close() // nothing in it is read: the status says it all
	if res.StatusCode >= 300 {
		return nil, fmt.Errorf("send the file: the upload URL answered %d", res.StatusCode)
	}
	if err := c.call(ctx, http.MethodPost, "/agent/v1/uploads/"+t.UploadID+":complete", nil, nil); err != nil {
		return nil, err
	}
	var u upload
	for u.Status == "" || u.Status == "awaiting_file" {
		if err := sleep(ctx); err != nil {
			return nil, err
		}
		if err := c.call(ctx, http.MethodGet, "/agent/v1/uploads/"+t.UploadID, nil, &u); err != nil {
			return nil, err
		}
	}
	if u.Status != "inspected" {
		rejection := "unknown"
		if u.Rejection != nil {
			rejection = *u.Rejection
		}
		return nil, fmt.Errorf("the gateway rejected the file: %s", rejection)
	}
	var b Batch
	path = "/agent/v1/uploads/" + t.UploadID + ":ingest"
	if err := c.call(ctx, http.MethodPost, path, map[string]string{"dataset": dataset}, &b); err != nil {
		return nil, err
	}
	// A validated batch of most datasets goes on to committed; a hierarchy batch stays validated. Wait a while.
	validated := 0
	for b.Status == "staging" || b.Status == "staged" || b.Status == "validated" && validated < ValidatedPolls {
		if b.Status == "validated" {
			validated++
		}
		if err := sleep(ctx); err != nil {
			return nil, err
		}
		if err := c.call(ctx, http.MethodGet, "/agent/v1/batches/"+b.ID, nil, &b); err != nil {
			return nil, err
		}
	}
	if b.ID == "" {
		return nil, errors.New("the gateway answered no batch")
	}
	return &b, nil
}

func sleep(ctx context.Context) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(PollEvery):
		return nil
	}
}
