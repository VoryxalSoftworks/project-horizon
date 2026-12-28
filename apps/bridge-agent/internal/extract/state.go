package extract

import (
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io/fs"
	"math"
	"os"
	"path/filepath"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/gateway"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

// The folders in the data folder: what was sent for each mapping, and the file that is being sent.
const (
	stateFolder = "jobs"
	WorkFolder  = "work"
)

// Digest says what a period held when it was sent, so that it is sent again only when it changed. It has no value of the
// customer's: a sum of the rows' SHA-256, in which their order does not count, and how many they were.
type Digest struct {
	Sum  string `json:"sum"`
	Rows int64  `json:"rows"`
}

// State is what the agent remembers of one mapping between runs. It is of one approval: a version, or the same version
// approved again, starts from nothing, so an approval also accepts numbers that were held back, and sends everything again.
type State struct {
	Owner    string `json:"owner"` // the tenant and the agent it is of
	Version  int    `json:"version"`
	Approval int    `json:"approval"`
	// Mark is the watermark up to which every change was committed, as the database writes it.
	Mark string `json:"mark,omitempty"`
	// Through is the last period that was read.
	Through string `json:"through,omitempty"`
	// Whole is when the last full read began, by the database's clock.
	Whole time.Time `json:"whole,omitzero"`
	// Full is a full read that is not finished.
	Full *Full `json:"full,omitempty"`
	// Digests are by the period's first day. Master data has the one key "all". Horizon may hold rows of a period that is not
	// there, from before an approval or a lost state: it is sent even if it is empty.
	Digests map[string]Digest `json:"digests,omitempty"`
	// Sending is a file that Horizon may have accepted without this agent knowing how it ended.
	Sending *Sending `json:"sending,omitempty"`
	// Started is when the last run began, and Retry when one that failed for a passing reason is tried again.
	Started time.Time          `json:"started,omitzero"`
	Retry   time.Time          `json:"retry,omitzero"`
	Last    *gateway.JobReport `json:"last,omitempty"`
}

// Full is a full read in progress: a year at a time, with the mark from before its first year.
type Full struct {
	Mark  string    `json:"mark,omitempty"`
	Next  string    `json:"next"`
	Began time.Time `json:"began"`
}

// Sending is a file on its way.
type Sending struct {
	UploadID string            `json:"upload_id"`
	Dataset  string            `json:"dataset"`
	Version  int               `json:"version"`
	Approval int               `json:"approval"`
	First    string            `json:"first,omitempty"`
	Last     string            `json:"last,omitempty"`
	Digests  map[string]Digest `json:"digests"` // of the periods in it
}

func statePath(dir, mappingID string) string {
	return filepath.Join(dir, stateFolder, mappingID+".json")
}

// LoadState reads what is known of a job. A state that is lost, damaged or of another agent is an empty one: everything is
// read again, and nothing is lost.
func LoadState(dir, owner string, job plan.Job) (*State, error) {
	fresh := &State{Owner: owner, Version: job.Version, Approval: job.Approval, Digests: map[string]Digest{}}
	data, err := os.ReadFile(statePath(dir, job.MappingID)) // #nosec G304 -- the id is a UUID: the plan was checked
	if errors.Is(err, fs.ErrNotExist) {
		return fresh, nil
	}
	if err != nil {
		return nil, err
	}
	var s State
	if json.Unmarshal(data, &s) != nil || s.Owner != owner {
		return fresh, nil
	}
	if s.Version != job.Version || s.Approval != job.Approval {
		fresh.Sending = s.Sending // it may still be committed: it has to end before anything newer is sent
		return fresh, nil
	}
	if s.Digests == nil {
		s.Digests = map[string]Digest{}
	}
	return &s, nil
}

func (s *State) save(dir, mappingID string) error {
	data, err := json.Marshal(s)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Join(dir, stateFolder), 0o700); err != nil {
		return err
	}
	return config.WriteAtomic(statePath(dir, mappingID), data, 0o600)
}

// Forget removes everything that is known of the jobs: a new enrolment is a new agent.
func Forget(dir string) error {
	return errors.Join(os.RemoveAll(filepath.Join(dir, stateFolder)), os.RemoveAll(filepath.Join(dir, WorkFolder)))
}

// adder makes the digest of a period, row by row.
type adder struct {
	lanes [4]uint64
	rows  int64
}

func (a *adder) add(row []any, scratch []byte) []byte {
	scratch = scratch[:0]
	for _, value := range row {
		switch v := value.(type) {
		case nil:
			scratch = append(scratch, 0)
		case string:
			scratch = append(scratch, 1)
			scratch = binary.AppendUvarint(scratch, uint64(len(v)))
			scratch = append(scratch, v...)
		case float64:
			scratch = append(scratch, 2)
			scratch = binary.BigEndian.AppendUint64(scratch, math.Float64bits(v))
		case time.Time:
			scratch = append(scratch, 3)
			scratch = binary.AppendVarint(scratch, v.Unix())
		}
	}
	sum := sha256.Sum256(scratch)
	for i := range a.lanes {
		a.lanes[i] += binary.BigEndian.Uint64(sum[8*i:])
	}
	a.rows++
	return scratch
}

func (a *adder) digest() Digest {
	if a.rows == 0 {
		return Digest{Sum: "empty"} // which is not the same as a period that nothing is known of
	}
	var sum []byte
	for _, lane := range a.lanes {
		sum = binary.BigEndian.AppendUint64(sum, lane)
	}
	return Digest{Sum: hex.EncodeToString(sum), Rows: a.rows}
}
