// Package source reads the customer's databases: which ones, what may be read in each, and how.
//
// sources.json, in the agent's data folder, is written by `horizon-agent source add` on this machine. Horizon can neither
// read nor change it: a job plan names a source ("erp"), a table and columns, and this package refuses what the file does
// not list, whoever signed the plan. An address, a user or a password never leaves this package but to the database. Its
// errors hold a code of ours and the database's error number (Failure), so that no log line can carry more.
package source

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/identity"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

// File is the sources' file in the data folder.
const File = "sources.json"

// PostgreSQL is the driver there is so far.
const PostgreSQL = "postgresql"

// How a connection is protected.
const (
	TLSVerify     = "verify"     // encrypted, to a server whose certificate is checked: the default
	TLSUnverified = "unverified" // encrypted, to whoever answers
	TLSOff        = "off"        // readable on the network
)

var name = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,31}$`)

// Source is one database of the customer.
type Source struct {
	Name     string `json:"name"`
	Driver   string `json:"driver"`
	Host     string `json:"host"`
	Port     int    `json:"port"`
	Database string `json:"database"`
	User     string `json:"user"`
	// Password is as Protect made it: encrypted for this machine on Windows, plain in a file of mode 0600 elsewhere.
	Password string `json:"password,omitempty"`
	// PasswordFile is read at each connection instead, for a secret that another program keeps.
	PasswordFile string  `json:"password_file,omitempty"`
	TLS          string  `json:"tls"`
	CAFile       string  `json:"ca_file,omitempty"` // PEM of the CAs of the server's certificate; empty: the system's
	Hours        string  `json:"hours,omitempty"`   // local hours it may be read in, HH:MM-HH:MM; empty: any
	Tables       []Table `json:"tables"`
}

// Table is a table or a view that may be read. No columns: all of them.
type Table struct {
	Schema  string   `json:"schema"`
	Name    string   `json:"name"`
	Columns []string `json:"columns,omitempty"`
}

// ParseTable reads "schema.table" or "schema.table:column,column".
func ParseTable(text string) (Table, error) {
	relation, columns, some := strings.Cut(text, ":")
	schema, table, ok := strings.Cut(relation, ".")
	t := Table{Schema: schema, Name: table}
	if some {
		t.Columns = strings.Split(columns, ",")
	}
	if !ok || t.validate() != nil {
		return t, fmt.Errorf("a table is schema.table or schema.table:column,column, not %q", text)
	}
	return t, nil
}

func (t Table) validate() error {
	for _, one := range append([]string{t.Schema, t.Name}, t.Columns...) {
		if !plan.IsIdentifier(one) {
			return fmt.Errorf("%q is not the name of a table or a column that the agent can read", one)
		}
	}
	return nil
}

// Validate checks what a person wrote.
func (s Source) Validate() error {
	switch {
	case !name.MatchString(s.Name):
		return errors.New("a source's name is 1 to 32 lowercase letters, digits, - or _, a letter first")
	case s.Driver != PostgreSQL:
		return fmt.Errorf("the driver is %s, not %q", PostgreSQL, s.Driver)
	case s.Host == "" || s.Database == "" || s.User == "":
		return errors.New("a source needs a host, a database and a user")
	case s.Port < 1 || s.Port > 65535:
		return errors.New("the port is 1 to 65535")
	case s.Password != "" && s.PasswordFile != "":
		return errors.New("a source has a password or a password file, not both")
	case !slices.Contains([]string{TLSVerify, TLSUnverified, TLSOff}, s.TLS):
		return errors.New("tls is verify, unverified or off")
	case s.CAFile != "" && s.TLS != TLSVerify:
		return errors.New("a CA file is for tls verify")
	case len(s.Tables) == 0:
		return errors.New("a source lists the tables that may be read")
	}
	for _, table := range s.Tables {
		if err := table.validate(); err != nil {
			return err
		}
	}
	if s.Hours != "" {
		if _, _, err := config.ParseWindow(s.Hours); err != nil {
			return errors.New("the hours are HH:MM-HH:MM")
		}
	}
	return nil
}

// Address is host:port, for the person at this machine.
func (s Source) Address() string { return net.JoinHostPort(s.Host, strconv.Itoa(s.Port)) }

// Open says whether the source may be read at this local time.
func (s Source) Open(at time.Time) bool {
	if s.Hours == "" {
		return true
	}
	start, end, err := config.ParseWindow(s.Hours)
	if err != nil {
		return false
	}
	minute := at.Hour()*60 + at.Minute()
	if start <= end {
		return start <= minute && minute < end
	}
	return minute >= start || minute < end
}

// Allows checks that everything a mapping reads is on this machine's list. The names are compared as they are written.
func (s Source) Allows(m plan.Mapping) error {
	at := slices.IndexFunc(s.Tables, func(t Table) bool { return t.Schema == m.Relation.Schema && t.Name == m.Relation.Name })
	if at < 0 {
		return &Failure{Code: "table_not_allowed", Name: m.Relation.Schema + "." + m.Relation.Name}
	}
	if listed := s.Tables[at].Columns; len(listed) > 0 {
		for _, column := range m.Reads() {
			if !slices.Contains(listed, column) {
				return &Failure{Code: "column_not_allowed", Name: column}
			}
		}
	}
	return nil
}

func (s Source) password() (string, error) {
	if s.PasswordFile == "" {
		return unprotect(s.Password)
	}
	data, err := os.ReadFile(s.PasswordFile)
	if err != nil {
		return "", errors.New("the password file cannot be read")
	}
	return strings.TrimRight(string(data), "\r\n"), nil
}

// Load reads the sources. None when nothing was added yet.
func Load(dir string) ([]Source, error) {
	data, err := os.ReadFile(filepath.Join(dir, File)) // #nosec G304 -- the agent's own data folder
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("read the sources: %w", err)
	}
	var sources []Source
	if err := json.Unmarshal(data, &sources); err != nil {
		return nil, fmt.Errorf("%s is not readable JSON", File) // the cause may quote the file
	}
	for _, s := range sources {
		if err := s.Validate(); err != nil {
			return nil, fmt.Errorf("source %q: %w", s.Name, err)
		}
	}
	return sources, nil
}

// Save writes the sources so that only the agent's account, SYSTEM and administrators can read them.
func Save(dir string, sources []Source) error {
	for _, s := range sources {
		if err := s.Validate(); err != nil {
			return err
		}
	}
	data, err := json.MarshalIndent(sources, "", "  ") // #nosec G117 -- into the private file only
	if err != nil {
		return err
	}
	return identity.WritePrivate(filepath.Join(dir, File), append(data, '\n'))
}

// Find is the source of that name.
func Find(sources []Source, wanted string) (Source, error) {
	for _, s := range sources {
		if s.Name == wanted {
			return s, nil
		}
	}
	return Source{}, &Failure{Code: "source_unknown", Name: wanted}
}

// Failure is why a source could not be read, in what may be logged and sent to Horizon: a code of ours, the database's
// own error number, and a name that the mapping holds. Never the database's message, which can quote an address, a query
// or a value: that is in Detail, for the person who runs a command on this machine.
type Failure struct {
	Code     string
	Database string
	Name     string
	cause    error
	secret   string
}

// Passing says whether trying again soon may work: the server was away, busy or restarting. A query that took too long, a
// missing right or a value that does not fit waits for the job's next time, so that a customer's database is not asked the
// same heavy question all day, nor a wrong password tried until the user is locked.
func (f *Failure) Passing() bool {
	switch f.Code {
	case "connection_failed":
		return !strings.HasPrefix(f.Database, "28") && !strings.HasPrefix(f.Database, "42")
	case "query_failed":
		for _, class := range []string{"08", "40", "53", "55", "57P"} {
			if strings.HasPrefix(f.Database, class) {
				return true
			}
		}
		return f.Database == "" // the connection broke
	}
	return false
}

func (f *Failure) Error() string {
	text := f.Code
	if f.Name != "" {
		text += " (" + f.Name + ")"
	}
	if f.Database != "" {
		text += ", database error " + f.Database
	}
	return text
}

// Detail is the database's message without the password. For a terminal only, never for a log.
func (f *Failure) Detail() string {
	if f.cause == nil {
		return ""
	}
	text := f.cause.Error()
	if f.secret != "" {
		text = strings.ReplaceAll(text, f.secret, "***")
	}
	return text
}
