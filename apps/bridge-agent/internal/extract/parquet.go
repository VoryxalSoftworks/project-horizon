package extract

import (
	"bufio"
	"errors"
	"os"
	"time"

	"github.com/parquet-go/parquet-go"
	"github.com/parquet-go/parquet-go/compress/zstd"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/source"
)

const (
	// groupRows is how many rows are held before they are written.
	groupRows = 128 * 1024
	batchRows = 1024
)

// errTooLarge says that a file grew above what an upload may be.
var errTooLarge = errors.New("the file is larger than an upload may be")

// table writes rows to a Parquet file as they come: text, doubles and dates, all of them nullable. A date is a date and not
// a timestamp, so that no time zone can move a day (03-integrations §3.3).
type table struct {
	file    *os.File
	out     *bufio.Writer
	writer  *parquet.GenericWriter[any]
	columns []source.Column
	pending []parquet.Row
	written *counter
	limit   int64
}

type counter struct {
	to *bufio.Writer
	n  int64
}

func (c *counter) Write(data []byte) (int, error) {
	n, err := c.to.Write(data)
	c.n += int64(n)
	return n, err
}

func newTable(file *os.File, columns []source.Column, limit int64) *table {
	group := parquet.Group{} // in the order of the names, as the columns are
	for _, one := range columns {
		node := parquet.String()
		switch one.Kind {
		case source.Number:
			node = parquet.Leaf(parquet.DoubleType)
		case source.Date:
			node = parquet.Date()
		case source.Text:
			node = parquet.Encoded(node, &parquet.RLEDictionary)
		}
		group[one.Name] = parquet.Optional(node)
	}
	t := &table{file: file, out: bufio.NewWriterSize(file, 256*1024), columns: columns, limit: limit}
	t.written = &counter{to: t.out}
	t.writer = parquet.NewGenericWriter[any](t.written, parquet.NewSchema("extract", group),
		parquet.Compression(&zstd.Codec{Level: zstd.SpeedFastest}), parquet.MaxRowsPerRowGroup(groupRows),
		parquet.PageBufferSize(64*1024), parquet.DataPageStatistics(false))
	return t
}

func (t *table) add(row []any) error {
	values := make(parquet.Row, len(row))
	for i, value := range row {
		one := parquet.NullValue()
		level := 1
		switch v := value.(type) {
		case nil:
			level = 0
		case string:
			one = parquet.ByteArrayValue([]byte(v))
		case float64:
			one = parquet.DoubleValue(v)
		case time.Time:
			one = parquet.Int32Value(int32(v.Unix() / 86400)) // #nosec G115 -- a day of PostgreSQL's calendar fits
		}
		values[i] = one.Level(0, level, i)
	}
	if t.pending = append(t.pending, values); len(t.pending) < batchRows {
		return nil
	}
	return t.flush()
}

func (t *table) flush() error {
	_, err := t.writer.WriteRows(t.pending)
	t.pending = t.pending[:0]
	if err == nil && t.written.n > t.limit {
		return errTooLarge
	}
	return err
}

// close ends the file and returns its size.
func (t *table) close() (int64, error) {
	if err := errors.Join(t.flush(), t.writer.Close(), t.out.Flush()); err != nil {
		return 0, err
	}
	if t.written.n > t.limit {
		return 0, errTooLarge
	}
	return t.written.n, nil
}
