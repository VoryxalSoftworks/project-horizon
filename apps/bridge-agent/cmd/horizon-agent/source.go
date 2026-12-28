package main

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"golang.org/x/term"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/config"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/source"
)

const sourceUsage = "usage: horizon-agent source add <name>|list|remove <name>|check <name>|preview <mapping.json> [flags]"

// tables is --table, given once for each table.
type tables []source.Table

func (t *tables) String() string { return "" }

func (t *tables) Set(text string) error {
	one, err := source.ParseTable(text)
	*t = append(*t, one)
	return err
}

func sources(ctx context.Context, args []string, stdin *os.File, stdout io.Writer) error {
	if len(args) == 0 {
		return errors.New(sourceUsage)
	}
	verb, args := args[0], args[1:]
	argument := ""
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		argument, args = args[0], args[1:]
	}
	fs := flag.NewFlagSet("source "+verb, flag.ContinueOnError)
	dir := dirFlag(fs)
	s := source.Source{Name: argument}
	if verb == "add" {
		fs.StringVar(&s.Driver, "driver", source.PostgreSQL, "the kind of database")
		fs.StringVar(&s.Host, "host", "", "the database server")
		fs.IntVar(&s.Port, "port", 5432, "its port")
		fs.StringVar(&s.Database, "database", "", "the database's name")
		fs.StringVar(&s.User, "user", "", "a user that can only read")
		fs.StringVar(&s.PasswordFile, "password-file", "", "a file with the password, read at each connection; without it, the command asks")
		fs.StringVar(&s.TLS, "tls", source.TLSVerify, "verify, unverified (the server's certificate is not checked) or off (nothing is encrypted)")
		fs.StringVar(&s.CAFile, "ca-file", "", "PEM file of the CAs that sign the server's certificate (optional)")
		fs.StringVar(&s.Hours, "hours", "", "local hours the database may be read in, HH:MM-HH:MM (optional)")
		fs.Var((*tables)(&s.Tables), "table", "a table or view that may be read, schema.table or schema.table:column,column; repeat it")
	}
	if err := open(fs, dir, args); err != nil {
		return err
	}
	if fs.NArg() > 0 || (argument == "") != (verb == "list") {
		return errors.New(sourceUsage)
	}
	if _, err := config.Load(*dir); err != nil {
		return err // the folder is private from the enrolment on
	}
	known, err := source.Load(*dir)
	if err != nil {
		return err
	}
	others := slices.DeleteFunc(slices.Clone(known), func(one source.Source) bool { return one.Name == argument })
	switch verb {
	case "add":
		return addSource(*dir, others, s, stdin, stdout)
	case "list":
		for _, one := range known {
			describe(stdout, one)
		}
		return nil
	case "remove":
		if len(others) == len(known) {
			return fmt.Errorf("no source is named %q", argument)
		}
		return source.Save(*dir, others)
	case "check":
		return checkSource(ctx, known, argument, stdout)
	case "preview":
		return preview(ctx, known, argument, stdout)
	}
	return errors.New(sourceUsage)
}

func addSource(dir string, others []source.Source, s source.Source, stdin *os.File, stdout io.Writer) error {
	if s.PasswordFile != "" {
		absolute, err := filepath.Abs(s.PasswordFile) // the service runs in another folder
		if err != nil {
			return err
		}
		s.PasswordFile = absolute
	}
	if err := s.Validate(); err != nil {
		return err
	}
	if s.PasswordFile == "" {
		password, err := askPassword(stdin, stdout)
		if err != nil {
			return err
		}
		if s.Password, err = source.Protect(password); err != nil {
			return err
		}
	}
	if err := source.Save(dir, append(others, s)); err != nil {
		return err
	}
	_, err := fmt.Fprintf(stdout, "saved on this machine only; `horizon-agent source check %s` tries it\n", s.Name)
	return err
}

// askPassword reads the password without showing it, or the first line of what is piped in. It is never an argument, which
// every user of the machine could see.
func askPassword(stdin *os.File, stdout io.Writer) (string, error) {
	terminal := int(stdin.Fd()) // #nosec G115 -- a file descriptor
	if term.IsTerminal(terminal) {
		_, _ = fmt.Fprint(stdout, "Password (not shown): ")
		data, err := term.ReadPassword(terminal)
		_, _ = fmt.Fprintln(stdout)
		return string(data), err
	}
	line, err := bufio.NewReader(stdin).ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return "", err
	}
	return strings.TrimRight(line, "\r\n"), nil
}

func describe(stdout io.Writer, s source.Source) {
	hours := s.Hours
	if hours == "" {
		hours = "any time"
	}
	_, _ = fmt.Fprintf(stdout, "%s: %s, database %s at %s as %s, tls %s, %s\n", s.Name, s.Driver, s.Database, s.Address(), s.User, s.TLS, hours)
	for _, table := range s.Tables {
		columns := "all columns"
		if len(table.Columns) > 0 {
			columns = strings.Join(table.Columns, ", ")
		}
		_, _ = fmt.Fprintf(stdout, "  %s.%s: %s\n", table.Schema, table.Name, columns)
	}
	if s.TLS != source.TLSVerify {
		_, _ = fmt.Fprintf(stdout, "  warning: tls is %s, so the network between here and the database has to be trusted\n", s.TLS)
	}
}

// checkSource connects, and looks at each table and at what the user may do with it. It prints the database's own messages: this is the customer's machine.
func checkSource(ctx context.Context, known []source.Source, name string, stdout io.Writer) error {
	s, err := source.Find(known, name)
	if err != nil {
		return err
	}
	describe(stdout, s)
	failed := 0
	for _, table := range s.Tables {
		what := table.Schema + "." + table.Name
		if err := source.Check(ctx, s, table); err != nil {
			failed++
			_, _ = fmt.Fprintf(stdout, "  %s: %s\n", what, explained(err))
			continue
		}
		_, _ = fmt.Fprintf(stdout, "  %s: can be read, and not written\n", what)
	}
	if failed > 0 {
		return fmt.Errorf("%d of %d tables cannot be used", failed, len(s.Tables))
	}
	return nil
}

func explained(err error) string {
	var failure *source.Failure
	if errors.As(err, &failure) {
		text := failure.Error()
		if failure.Code == "source_can_write" {
			text += ": the user is an administrator, owns the table or can change it; give the agent one that can only read"
		}
		if detail := failure.Detail(); detail != "" {
			text += ": " + detail
		}
		return text
	}
	return err.Error()
}

// preview shows what a mapping gives, month by month, before a tenant admin approves it: a mapping can be valid and wrong,
// for example without the filter of the cancelled rows. Nothing is sent.
func preview(ctx context.Context, known []source.Source, file string, stdout io.Writer) error {
	data, err := os.ReadFile(file) // #nosec G304 G703 -- a file the operator named
	if err != nil {
		return err
	}
	m, err := plan.ReadMapping(data)
	if err != nil {
		return err
	}
	s, err := source.Find(known, m.Source)
	if err != nil {
		return err
	}
	reader, err := source.Connect(ctx, s, m)
	if err != nil {
		return errors.New(explained(err))
	}
	defer reader.Close()
	totals, err := reader.Totals(ctx)
	if err != nil {
		return errors.New(explained(err))
	}
	slow, err := reader.Slow(ctx)
	if err != nil {
		return errors.New(explained(err))
	}
	_, _ = fmt.Fprintf(stdout, "%s from %s.%s in %s; nothing was sent\n", m.Dataset, m.Relation.Schema, m.Relation.Name, m.Source)
	for _, total := range totals {
		month := "all"
		if m.Grain != nil && !source.Today(m) {
			month = "no date (not sent)"
			if !total.Month.IsZero() {
				month = total.Month.Format("2006-01")
			}
		}
		line := fmt.Sprintf("%s: %d rows", month, total.Rows)
		for _, column := range source.Columns(m) {
			if sum, ok := total.Sums[column.Name]; ok {
				line += fmt.Sprintf(", %s %.2f", column.Name, sum)
			}
		}
		_, _ = fmt.Fprintln(stdout, line)
	}
	for _, column := range slow {
		_, _ = fmt.Fprintf(stdout, "warning: %s has no index, so each run reads the whole table\n", column)
	}
	return nil
}
