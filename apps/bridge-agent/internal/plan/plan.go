// Package plan is the agent's job plan: what Horizon may ask it to read, and the checks that decide whether it does.
//
// A plan comes through the gateway, which the agent does not trust with it. It is taken only if all of these hold:
//
//   - the public key that comes with it is one whose fingerprint this machine was given at enrolment, in the code that a
//     tenant admin copied, or later with `horizon-agent trust`;
//   - the signature is of these exact bytes, as a plan and as nothing else;
//   - it names this agent and its tenant;
//   - its version is not below the last one that was taken;
//   - every job says only what the format can say: names of tables and columns, never SQL.
package plan

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base32"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
)

const (
	// File is the last plan the agent took, as it was signed, in the data folder.
	File = "plan.json"
	// MaxJobs is how many jobs a plan has at most.
	MaxJobs = 50

	format     = 1
	domain     = "horizon/agent-plan/v1\n"
	maxFilters = 20
	maxValues  = 100
	maxValue   = 256
)

var (
	// identifier is what a schema, a table or a column may be called. The API applies the same expression.
	identifier = regexp.MustCompile(`^[A-Za-z_À-ÖØ-öø-ÿ][A-Za-z0-9_$#À-ÖØ-öø-ÿ]{0,127}$`)
	source     = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,31}$`)
	zone       = regexp.MustCompile(`^(UTC|[A-Z][A-Za-z_]+(/[A-Za-z0-9_+-]+){1,2})$`)
	clock      = regexp.MustCompile(`^([01][0-9]|2[0-3]):[0-5][0-9]$`)
	key        = regexp.MustCompile(`^[a-z][a-z_]{0,63}$`)
	uuid       = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// Signed is a plan as the gateway hands it out.
type Signed struct {
	Version   int64  `json:"version"`
	Document  string `json:"document"`
	Signature string `json:"signature"`
	PublicKey string `json:"public_key"`
}

// Plan is a document whose signature was checked.
type Plan struct {
	Format   int    `json:"format"`
	TenantID string `json:"tenant_id"`
	AgentID  string `json:"agent_id"`
	Version  int64  `json:"version"`
	IssuedAt string `json:"issued_at"`
	Jobs     []Job  `json:"jobs"`
}

// Job is one approved version of a source mapping. Approval goes up each time a tenant admin approves it.
type Job struct {
	MappingID string  `json:"mapping_id"`
	Version   int     `json:"version"`
	Approval  int     `json:"approval"`
	Mapping   Mapping `json:"mapping"`
}

// Mapping says which table or view feeds a dataset, column by column.
type Mapping struct {
	Source      string            `json:"source"`
	Dataset     string            `json:"dataset"`
	Relation    Relation          `json:"relation"`
	Columns     map[string]Column `json:"columns"`
	Filters     []Filter          `json:"filters"`
	Grain       *Grain            `json:"grain"`
	Watermark   *Watermark        `json:"watermark"`
	HistoryFrom *string           `json:"history_from"`
	Reread      *Reread           `json:"reread"`
	Schedule    Schedule          `json:"schedule"`
	TextDates   bool              `json:"text_dates"`
	TimeZone    *string           `json:"time_zone"`
}

// Relation is a table or a view.
type Relation struct {
	Schema string `json:"schema"`
	Name   string `json:"name"`
}

// Column is where a canonical column comes from: a "column", the "sum" of one, a "constant", or "today".
type Column struct {
	Kind  string  `json:"kind"`
	Value *string `json:"value"`
}

// Filter keeps the rows where a column is equal ("eq") or not ("ne") to a value, "in" a list, or "is_null". The values
// are text or whole numbers (json.Number), and reach the database as parameters.
type Filter struct {
	Column string `json:"column"`
	Op     string `json:"op"`
	Values []any  `json:"values"`
}

// Grain is what one row is.
type Grain struct {
	Keys   []string `json:"keys"`
	Bucket string   `json:"bucket"`
}

// Watermark is a column that grows with each change of a row.
type Watermark struct {
	Column  string `json:"column"`
	Kind    string `json:"kind"`
	Overlap int    `json:"overlap"`
}

// Reread is what is read again whatever the watermark says.
type Reread struct {
	Periods       int `json:"periods"`
	FullEveryDays int `json:"full_every_days"`
}

// Schedule is one of the two.
type Schedule struct {
	EveryMinutes *int    `json:"every_minutes"`
	DailyAt      *string `json:"daily_at"`
}

// Holder is who the plan must be for, and the keys it may be signed with.
type Holder struct {
	TenantID string
	AgentID  string
	Keys     []string // fingerprints
}

// IsIdentifier says whether the format can name a table or a column so.
func IsIdentifier(name string) bool { return identifier.MatchString(name) }

// Reads is every column of the relation that the mapping needs, sorted.
func (m Mapping) Reads() []string {
	var columns []string
	for _, column := range m.Columns {
		if column.Kind == "column" || column.Kind == "sum" {
			columns = append(columns, *column.Value)
		}
	}
	for _, filter := range m.Filters {
		columns = append(columns, filter.Column)
	}
	if m.Watermark != nil {
		columns = append(columns, m.Watermark.Column)
	}
	slices.Sort(columns)
	return slices.Compact(columns)
}

// ReadMapping reads a mapping that is in no plan yet, for a look at what it gives before it is approved. It is checked
// like one of a plan.
func ReadMapping(data []byte) (Mapping, error) {
	var m Mapping
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&m); err != nil {
		return m, fmt.Errorf("the file is not a mapping: %w", err)
	}
	return m, Job{MappingID: "00000000-0000-0000-0000-000000000000", Version: 1, Approval: 1, Mapping: m}.check()
}

// Fingerprint is the SHA-256 of a DER public key, in lowercase base32.
func Fingerprint(publicKey []byte) string {
	sum := sha256.Sum256(publicKey)
	return strings.ToLower(base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString(sum[:]))
}

// Verify checks a plan from the gateway, or from the data folder, and reads it.
func Verify(signed Signed, holder Holder) (*Plan, error) {
	if len(holder.Keys) == 0 {
		return nil, errors.New("this agent knows no plan key: run `horizon-agent trust` with the fingerprint that the app shows")
	}
	public, err := base64.StdEncoding.DecodeString(signed.PublicKey)
	if err != nil {
		return nil, errors.New("the plan's key is not readable")
	}
	if !slices.Contains(holder.Keys, Fingerprint(public)) {
		return nil, errors.New("the plan is signed with a key that this agent does not trust")
	}
	parsed, err := x509.ParsePKIXPublicKey(public)
	if err != nil {
		return nil, errors.New("the plan's key is not readable")
	}
	signer, ok := parsed.(*ecdsa.PublicKey)
	if !ok || signer.Curve != elliptic.P256() {
		return nil, errors.New("the plan's key is not ECDSA P-256")
	}
	signature, err := base64.StdEncoding.DecodeString(signed.Signature)
	if err != nil {
		return nil, errors.New("the plan's signature is not readable")
	}
	digest := sha256.Sum256([]byte(domain + signed.Document))
	if !ecdsa.VerifyASN1(signer, digest[:], signature) {
		return nil, errors.New("the plan's signature is wrong")
	}
	p, err := read(signed.Document)
	if err != nil {
		return nil, err
	}
	if p.TenantID != holder.TenantID || p.AgentID != holder.AgentID {
		return nil, errors.New("the plan is for another agent")
	}
	if p.Version != signed.Version || p.Version < 1 {
		return nil, errors.New("the plan's version is not the one that was signed")
	}
	return p, nil
}

func read(document string) (*Plan, error) {
	decoder := json.NewDecoder(strings.NewReader(document))
	decoder.UseNumber()
	decoder.DisallowUnknownFields() // what this version cannot read, it does not run: a filter could be lost
	var p Plan
	if err := decoder.Decode(&p); err != nil {
		return nil, fmt.Errorf("the plan has something this version cannot read; update the agent: %w", err)
	}
	if _, err := decoder.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("the plan has more than one document")
	}
	if p.Format != format {
		return nil, fmt.Errorf("the plan has format %d; update the agent", p.Format)
	}
	if len(p.Jobs) > MaxJobs {
		return nil, errors.New("the plan has too many jobs")
	}
	seen := map[string]bool{}
	for _, job := range p.Jobs {
		if err := job.check(); err != nil {
			return nil, fmt.Errorf("job %q: %w", job.MappingID, err)
		}
		if seen[job.MappingID] {
			return nil, fmt.Errorf("job %q is there twice", job.MappingID)
		}
		seen[job.MappingID] = true
	}
	return &p, nil
}

func (j Job) check() error {
	if !uuid.MatchString(j.MappingID) || j.Version < 1 || j.Approval < 1 {
		return errors.New("not an approved version of a mapping")
	}
	m := j.Mapping
	if !source.MatchString(m.Source) || !key.MatchString(m.Dataset) {
		return errors.New("the source's or the dataset's name is not valid")
	}
	names := []string{m.Relation.Schema, m.Relation.Name}
	if len(m.Columns) == 0 {
		return errors.New("no column")
	}
	for target, column := range m.Columns {
		if !key.MatchString(target) {
			return fmt.Errorf("%q is not a canonical column", target)
		}
		switch column.Kind {
		case "column", "sum":
			if column.Value == nil {
				return fmt.Errorf("%q names no column", target)
			}
			names = append(names, *column.Value)
		case "constant":
			if column.Value == nil || !plain(*column.Value) {
				return fmt.Errorf("%q has no valid constant", target)
			}
		case "today":
		default:
			return fmt.Errorf("%q comes from an unknown kind of column", target)
		}
	}
	if m.Watermark != nil {
		if m.Watermark.Kind != "time" && m.Watermark.Kind != "number" || m.Watermark.Overlap < 0 {
			return errors.New("the watermark is not valid")
		}
		names = append(names, m.Watermark.Column)
	}
	if len(m.Filters) > maxFilters {
		return errors.New("too many filters")
	}
	for _, filter := range m.Filters {
		if err := filter.check(); err != nil {
			return err
		}
		names = append(names, filter.Column)
	}
	for _, name := range names {
		if !identifier.MatchString(name) {
			return fmt.Errorf("%q is not the name of a table or a column", name)
		}
	}
	return m.checkTimes()
}

func (m Mapping) checkTimes() error {
	if m.Grain != nil {
		period, ok := m.Columns["period_start"]
		if m.Dataset == "inventory_snapshot" {
			period, ok = m.Columns["snapshot_date"]
		}
		if !ok || period.Kind != "column" && period.Kind != "today" {
			return errors.New("no column says which period a row is of")
		}
		if period.Kind == "column" && (m.HistoryFrom == nil || m.Reread == nil) {
			return errors.New("a dataset with periods needs history_from and reread")
		}
	}
	if m.Grain != nil && (len(m.Grain.Keys) == 0 || slices.ContainsFunc(m.Grain.Keys, func(one string) bool { return !key.MatchString(one) }) || !slices.Contains([]string{"day", "week", "month"}, m.Grain.Bucket)) {
		return errors.New("the grain is not valid")
	}
	if (m.Schedule.EveryMinutes == nil) == (m.Schedule.DailyAt == nil) {
		return errors.New("the schedule is not valid")
	}
	if m.Schedule.EveryMinutes != nil && (*m.Schedule.EveryMinutes < 15 || *m.Schedule.EveryMinutes > 1440) {
		return errors.New("the schedule's minutes are not valid")
	}
	if m.Schedule.DailyAt != nil && !clock.MatchString(*m.Schedule.DailyAt) {
		return errors.New("the schedule's time is not valid")
	}
	if m.Reread != nil && (m.Reread.Periods < 1 || m.Reread.Periods > 366 || m.Reread.FullEveryDays < 1 || m.Reread.FullEveryDays > 31) {
		return errors.New("what is read again is not valid")
	}
	if m.HistoryFrom != nil {
		if _, err := time.Parse(time.DateOnly, *m.HistoryFrom); err != nil {
			return errors.New("the first period is not a day")
		}
	}
	if m.TimeZone != nil && !zone.MatchString(*m.TimeZone) {
		return errors.New("the time zone is not valid")
	}
	return nil
}

func (f Filter) check() error {
	fits := false
	switch f.Op {
	case "eq", "ne":
		fits = len(f.Values) == 1
	case "in":
		fits = len(f.Values) >= 1 && len(f.Values) <= maxValues
	case "is_null":
		fits = len(f.Values) == 0
	}
	if !fits {
		return fmt.Errorf("the filter of %q is not valid", f.Column)
	}
	for _, value := range f.Values {
		switch v := value.(type) {
		case string:
			fits = v == "" || plain(v)
		case json.Number:
			_, err := strconv.ParseInt(v.String(), 10, 64)
			fits = err == nil
		default:
			fits = false
		}
		if !fits {
			return fmt.Errorf("a value of the filter of %q is not valid", f.Column)
		}
	}
	return nil
}

func plain(text string) bool {
	length := utf8.RuneCountInString(text)
	return length >= 1 && length <= maxValue && !strings.ContainsFunc(text, func(r rune) bool { return unicode.Is(unicode.C, r) })
}

// Load is the last plan the agent took, checked again. Nil before the first.
func Load(dir string, holder Holder) (*Plan, *Signed, error) {
	data, err := os.ReadFile(filepath.Join(dir, File)) // #nosec G304 -- the agent's own data folder
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil, nil
	}
	if err != nil {
		return nil, nil, fmt.Errorf("read the stored plan: %w", err)
	}
	var signed Signed
	if err := json.Unmarshal(data, &signed); err != nil {
		return nil, nil, fmt.Errorf("read %s: %w", File, err)
	}
	p, err := Verify(signed, holder)
	if err != nil {
		return nil, nil, fmt.Errorf("the stored plan: %w", err)
	}
	return p, &signed, nil
}

// Take checks a plan from the gateway against the last one, and keeps it. A version below the last is refused, or
// whoever runs the gateway could bring back a mapping that was replaced. A stored plan that cannot be checked stops here
// too: without it, nothing says which version was the last.
func Take(dir string, signed Signed, holder Holder) (*Plan, error) {
	last, stored, err := Load(dir, holder)
	if err != nil {
		return nil, err
	}
	p, err := Verify(signed, holder)
	if err != nil {
		return nil, err
	}
	if last != nil && p.Version < last.Version {
		return nil, fmt.Errorf("the plan has version %d, older than %d, which this agent already took", p.Version, last.Version)
	}
	if last != nil && p.Version == last.Version && signed.Document != stored.Document {
		return nil, fmt.Errorf("two different plans have version %d", p.Version)
	}
	var data bytes.Buffer
	if err := json.NewEncoder(&data).Encode(signed); err != nil {
		return nil, err
	}
	return p, config.WriteAtomic(filepath.Join(dir, File), data.Bytes(), 0o600)
}

// Forget removes the stored plan: a new enrolment is a new agent.
func Forget(dir string) error {
	if err := os.Remove(filepath.Join(dir, File)); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}
