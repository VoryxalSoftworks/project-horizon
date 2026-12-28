package extract

import (
	"regexp"
	"time"

	"github.com/VoryxalSoftworks/project-horizon/apps/bridge-agent/internal/plan"
)

var code = regexp.MustCompile(`^[a-z][a-z0-9_]{0,39}$`)

// IsCode says whether a report may hold a code.
func IsCode(text string) bool { return code.MatchString(text) }

// Due says whether a job runs now, by the clock of this machine. A job that never ran does, and so does one whose clock was
// set back.
func Due(s *State, schedule plan.Schedule, now time.Time) bool {
	if s.Started.IsZero() || s.Started.After(now) {
		return true
	}
	if !s.Retry.IsZero() && !now.Before(s.Retry) {
		return true
	}
	if schedule.EveryMinutes != nil {
		return now.Sub(s.Started) >= time.Duration(*schedule.EveryMinutes)*time.Minute
	}
	at, err := time.Parse("15:04", *schedule.DailyAt)
	if err != nil {
		return false
	}
	last := time.Date(now.Year(), now.Month(), now.Day(), at.Hour(), at.Minute(), 0, 0, now.Location())
	if last.After(now) {
		last = last.AddDate(0, 0, -1)
	}
	return s.Started.Before(last)
}
