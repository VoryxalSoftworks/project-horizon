package extract

import (
	"slices"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/source"
)

// maxWindows is how many stretches of periods a run between two full reads sends at most, each cut at a year. Each batch is a
// version of the tenant's history, of which Horizon keeps 26: periods that are far apart go with what lies between them.
const maxWindows = 4

// window is a stretch of periods, both ends included, by their first days.
type window struct{ first, last time.Time }

// year is how many periods of a bucket are read and sent at once.
func year(bucket string) int {
	return map[string]int{"day": 366, "week": 53, "month": 12}[bucket]
}

// split cuts a stretch into years.
func split(bucket string, w window) []window {
	var all []window
	for first := w.first; !first.After(w.last); {
		next := source.Next(bucket, first, year(bucket))
		last := source.Next(bucket, next, -1)
		if last.After(w.last) {
			last = w.last
		}
		all = append(all, window{first, last})
		first = next
	}
	return all
}

// halves cuts a window in two. Nil when it is one period.
func halves(bucket string, w window) []window {
	periods := count(bucket, w)
	if periods < 2 {
		return nil
	}
	middle := source.Next(bucket, w.first, periods/2)
	return []window{{w.first, source.Next(bucket, middle, -1)}, {middle, w.last}}
}

func count(bucket string, w window) int {
	n := 0
	for day := w.first; !day.After(w.last); day = source.Next(bucket, day, 1) {
		n++
	}
	return n
}

// windows joins periods that follow each other, then the closest ones until at most maxWindows are left, and cuts what is
// longer than a year.
func windows(bucket string, periods []time.Time) []window {
	periods = slices.Clone(periods)
	slices.SortFunc(periods, time.Time.Compare)
	var joined []window
	for _, day := range periods {
		if n := len(joined); n > 0 && !day.After(source.Next(bucket, joined[n-1].last, 1)) {
			joined[n-1].last = day
			continue
		}
		joined = append(joined, window{day, day})
	}
	for len(joined) > maxWindows {
		closest := 1
		for i := 2; i < len(joined); i++ {
			if gap(joined, i) < gap(joined, closest) {
				closest = i
			}
		}
		joined[closest-1].last = joined[closest].last
		joined = slices.Delete(joined, closest, closest+1)
	}
	var all []window
	for _, one := range joined {
		all = append(all, split(bucket, one)...)
	}
	return all
}

func gap(all []window, i int) time.Duration { return all[i].first.Sub(all[i-1].last) }

func key(day time.Time) string { return day.Format(time.DateOnly) }

// day reads a key of the state. The zero time when it is not one.
func day(key string) time.Time {
	at, _ := time.Parse(time.DateOnly, key)
	return at
}
