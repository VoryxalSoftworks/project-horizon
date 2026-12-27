package plan

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
)

var (
	fingerprint = regexp.MustCompile(`^[a-z2-7]{52}$`)
	agentPart   = regexp.MustCompile(`^[0-9a-f]{32}$`)
)

// keep is how many plan keys an agent trusts at once: the current one and, while a key is being replaced, the other.
const keep = 2

// Code is an enrolment code, <tenant id>.<secret>.<agent id>.<fingerprint of the plan key>. A tenant admin copies it from
// Horizon's API, so what it says did not pass through the gateway. The last two parts stay on this machine.
type Code struct {
	Gateway  string // what the gateway gets: the tenant and the secret
	TenantID string
	AgentID  string // empty in a code of before #507, as is Key
	Key      string
}

// ParseCode reads an enrolment code. One that has another form is sent as it is, and the gateway refuses it.
func ParseCode(text string) Code {
	parts := strings.Split(text, ".")
	c := Code{Gateway: text}
	if uuid.MatchString(parts[0]) {
		c.TenantID = parts[0]
	}
	if len(parts) == 4 && agentPart.MatchString(parts[2]) && fingerprint.MatchString(parts[3]) {
		id := parts[2]
		c.Gateway = parts[0] + "." + parts[1]
		c.AgentID = strings.Join([]string{id[:8], id[8:12], id[12:16], id[16:20], id[20:]}, "-")
		c.Key = parts[3]
	}
	return c
}

// Trust adds a fingerprint to the ones an agent trusts, the newest last. The key that signed the stored plan (inUse, may
// be empty) always stays: without it that plan, and its version, could not be read again.
func Trust(keys []string, key, inUse string) ([]string, error) {
	if !fingerprint.MatchString(key) {
		return nil, errors.New("a plan key's fingerprint is 52 lowercase letters and digits")
	}
	keys = append(slices.DeleteFunc(slices.Clone(keys), func(one string) bool { return one == key }), key)
	last := keys[max(0, len(keys)-keep):]
	if slices.Contains(keys, inUse) && !slices.Contains(last, inUse) {
		return append([]string{inUse}, last...), nil
	}
	return last, nil
}

// StoredKey is the fingerprint of the key that comes with the stored plan. Empty without one.
func StoredKey(dir string) string {
	data, err := os.ReadFile(filepath.Join(dir, File)) // #nosec G304 -- the agent's own data folder
	if err != nil {
		return ""
	}
	var signed Signed
	if json.Unmarshal(data, &signed) != nil {
		return ""
	}
	public, err := base64.StdEncoding.DecodeString(signed.PublicKey)
	if err != nil {
		return ""
	}
	return Fingerprint(public)
}
