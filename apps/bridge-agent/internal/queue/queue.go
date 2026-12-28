// Package queue keeps the extracts that could not be sent, on disk, until they can.
//
// Each one is a folder under <data>/queue: a copy of the file, and state.json, which says what it is and how far it got. A
// folder is made under a temporary name and renamed, so an extract is there whole or not at all. The names sort in the
// order the extracts were read, and they are sent in that order: a later one may replace the rows of an earlier one.
//
// The files hold the customer's data. They stay in the agent's private folder, whose access list they inherit, and go as
// soon as they are sent, refused, too old, or the oldest of a full queue. Log lines name an extract by its id, dataset, size
// and age, and never by its file name or a value.
package queue

import (
	"cmp"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
)

const (
	folder    = "queue"
	fileName  = "extract"
	stateName = "state.json"
	temporary = ".tmp-"
	// a temporary folder this old is what a crash left, and not a copy that is still being made
	abandoned = 24 * time.Hour
)

// ErrTooLarge says that an extract alone is over the queue's size bound.
var ErrTooLarge = errors.New("the extract is larger than the queue may be (buffer.max_mb)")

// Extract is one file that waits.
type Extract struct {
	ID          string           `json:"-"`
	Owner       string           `json:"owner"` // the tenant and the agent that read it: nobody else may send it
	Dataset     string           `json:"dataset"`
	ContentType string           `json:"content_type"`
	Name        string           `json:"name"`
	Size        int64            `json:"size"`
	Queued      time.Time        `json:"queued"`
	NotBefore   time.Time        `json:"not_before,omitzero"`
	Failures    int              `json:"failures,omitempty"` // in a row, without a step forward
	Faults      int              `json:"faults,omitempty"`   // answers that the gateway failed on this extract
	Progress    gateway.Progress `json:"progress,omitzero"`

	path string
}

// File is the extract's copy, as the gateway client sends it.
func (e *Extract) File() gateway.File {
	return gateway.File{
		Path: filepath.Join(e.path, fileName), Name: e.Name, ContentType: e.ContentType, Dataset: e.Dataset, Size: e.Size,
	}
}

// Queue is the waiting extracts of one agent. The running agent and a command may use it at the same time.
type Queue struct {
	dir      string
	maxBytes int64
	maxAge   time.Duration
	log      *slog.Logger
	Now      func() time.Time
}

// New is the queue in the agent's data folder. It makes nothing until an extract waits.
func New(data string, maxBytes int64, maxAge time.Duration, log *slog.Logger) *Queue {
	return &Queue{dir: filepath.Join(data, folder), maxBytes: maxBytes, maxAge: maxAge, log: log, Now: time.Now}
}

// Forget removes every waiting extract: a new enrolment is a new agent, maybe of another tenant.
func Forget(data string) error {
	return patiently(func() error { return os.RemoveAll(filepath.Join(data, folder)) })
}

// Add copies the file at source into the queue as extract e, and drops the oldest ones first when there is no room.
// Returns those.
func (q *Queue) Add(source string, e Extract) ([]Extract, error) {
	in, err := os.Open(source) // #nosec G304 -- a file the operator named
	if err != nil {
		return nil, err
	}
	defer in.Close()
	if e.Size > q.maxBytes {
		return nil, ErrTooLarge
	}
	if err := os.MkdirAll(q.dir, 0o700); err != nil {
		return nil, err
	}
	work, err := os.MkdirTemp(q.dir, temporary)
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(work) // gone already after a successful rename
	if err := copyTo(filepath.Join(work, fileName), in, e.Size); err != nil {
		return nil, err
	}
	if e.Queued.IsZero() {
		e.Queued = q.Now()
	}
	e.path = work
	if err := q.Save(&e); err != nil {
		return nil, err
	}
	dropped, err := q.trim(e.Size) // only now: a copy that fails costs no other extract
	if err != nil {
		return dropped, err
	}
	id, err := q.newID()
	if err != nil {
		return dropped, err
	}
	return dropped, patiently(func() error { return os.Rename(work, filepath.Join(q.dir, id)) })
}

func copyTo(path string, in io.Reader, size int64) error {
	out, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600) // #nosec G304 -- inside the queue
	if err != nil {
		return err
	}
	n, err := io.Copy(out, io.LimitReader(in, size+1))
	if err == nil && n != size {
		err = errors.New("the file changed while it was copied")
	}
	if err == nil {
		err = out.Sync()
	}
	return errors.Join(err, out.Close())
}

const stamp = "20060102T150405.000000000"

// newID sorts after every extract that waits, also when the clock was set back.
func (q *Queue) newID() (string, error) {
	entries, err := os.ReadDir(q.dir)
	if err != nil {
		return "", err
	}
	at := q.Now().UTC()
	for _, entry := range entries {
		last, _, _ := strings.Cut(entry.Name(), "-")
		if other, err := time.Parse(stamp, last); err == nil && !at.After(other) {
			at = other.Add(time.Nanosecond)
		}
	}
	random := make([]byte, 4)
	_, _ = rand.Read(random) // never fails (crypto/rand)
	return at.Format(stamp) + "-" + hex.EncodeToString(random), nil
}

// Save records how far an extract got. Its error is fs.ErrNotExist when the extract was dropped meanwhile.
func (q *Queue) Save(e *Extract) error {
	data, err := json.Marshal(e)
	if err != nil {
		return err
	}
	return patiently(func() error { return config.WriteAtomic(filepath.Join(e.path, stateName), data, 0o600) })
}

// List is what waits, in the order to send it.
func (q *Queue) List() ([]Extract, error) {
	entries, err := os.ReadDir(q.dir) // sorted by name
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var found []Extract
	for _, entry := range entries {
		if !entry.IsDir() || strings.HasPrefix(entry.Name(), temporary) {
			continue
		}
		e := Extract{path: filepath.Join(q.dir, entry.Name())}
		var data []byte
		err := patiently(func() (err error) {
			data, err = os.ReadFile(filepath.Join(e.path, stateName)) // #nosec G304 -- inside the queue
			return err
		})
		if err == nil {
			err = json.Unmarshal(data, &e)
		}
		var syntax *json.SyntaxError
		var wrong *json.UnmarshalTypeError
		if errors.As(err, &syntax) || errors.As(err, &wrong) || errors.Is(err, fs.ErrNotExist) {
			if _, gone := os.Stat(e.path); errors.Is(gone, fs.ErrNotExist) {
				continue // dropped by another process since the folder was listed
			}
			q.log.Error("extract dropped: its state cannot be read", "extract", entry.Name())
			if err := q.remove(e.path); err != nil {
				return nil, err
			}
			continue
		}
		if err != nil {
			return nil, err
		}
		e.ID = entry.Name()
		found = append(found, e)
	}
	return found, nil
}

// Trim drops what is too old, and the oldest extracts while the queue is over its size. Returns what it dropped.
func (q *Queue) Trim() ([]Extract, error) { return q.trim(0) }

// trim makes room for an extract of `room` bytes too.
func (q *Queue) trim(room int64) ([]Extract, error) {
	if err := q.sweep(); err != nil {
		return nil, err
	}
	waiting, err := q.List()
	if err != nil {
		return nil, err
	}
	total := room
	for _, e := range waiting {
		total += e.Size
	}
	// By the time each was read, which is not the order of the names when the clock was set back.
	slices.SortStableFunc(waiting, func(a, b Extract) int { return cmp.Compare(a.Queued.UnixNano(), b.Queued.UnixNano()) })
	var dropped []Extract
	for _, e := range waiting {
		age := q.Now().Sub(e.Queued)
		reason := ""
		switch {
		case age > q.maxAge:
			reason = "it waited longer than buffer.max_age_hours"
		case total > q.maxBytes:
			reason = "the queue is over buffer.max_mb, and it is the oldest"
		default:
			continue
		}
		if err := q.Remove(&e); err != nil {
			return dropped, err
		}
		total -= e.Size
		dropped = append(dropped, e)
		q.log.Warn("extract dropped: "+reason, "extract", e.ID, "dataset", e.Dataset, "bytes", e.Size,
			"age", age.Round(time.Second).String())
	}
	return dropped, nil
}

// sweep removes the temporary folders that a crash left.
func (q *Queue) sweep() error {
	entries, err := os.ReadDir(q.dir)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !strings.HasPrefix(entry.Name(), temporary) {
			continue
		}
		if info, err := entry.Info(); err == nil && q.Now().Sub(info.ModTime()) > abandoned {
			if err := os.RemoveAll(filepath.Join(q.dir, entry.Name())); err != nil {
				return err
			}
		}
	}
	return nil
}

// Remove deletes an extract. One that is gone is not an error.
func (q *Queue) Remove(e *Extract) error { return q.remove(e.path) }

// remove renames the folder first, so that a delete that stops half-way never leaves half an extract in the queue.
func (q *Queue) remove(path string) error {
	gone := filepath.Join(q.dir, temporary+"gone-"+filepath.Base(path))
	if err := patiently(func() error { return os.Rename(path, gone) }); err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return nil
		}
		return fmt.Errorf("remove an extract: %w", err)
	}
	return patiently(func() error { return os.RemoveAll(gone) })
}

// patiently tries again for a second while Windows refuses because another process has the file open: the running agent and
// a command read the same states, and a virus scanner reads everything. Other systems do not refuse.
func patiently(step func() error) error {
	err := step()
	for try := 0; try < 20 && runtime.GOOS == "windows" && inUse(err); try++ {
		time.Sleep(50 * time.Millisecond)
		err = step()
	}
	return err
}

func inUse(err error) bool {
	const sharingViolation = syscall.Errno(32)
	return errors.Is(err, fs.ErrPermission) || errors.Is(err, sharingViolation)
}
