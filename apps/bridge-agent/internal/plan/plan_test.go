package plan

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	tenant = "11111111-1111-4111-8111-111111111111"
	agent  = "22222222-2222-4222-8222-222222222222"
)

// example is a plan that the API signed: the backend's tests check the same file.
func example(t *testing.T) (Signed, string) {
	t.Helper()
	data, err := os.ReadFile("testdata/plan.json")
	if err != nil {
		t.Fatal(err)
	}
	var content struct {
		Fingerprint string `json:"fingerprint"`
		Plan        Signed `json:"plan"`
	}
	if err := json.Unmarshal(data, &content); err != nil {
		t.Fatal(err)
	}
	return content.Plan, content.Fingerprint
}

type signer struct {
	key    *ecdsa.PrivateKey
	public []byte
}

func newSigner(t *testing.T, curve elliptic.Curve) signer {
	t.Helper()
	key, err := ecdsa.GenerateKey(curve, rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	public, err := x509.MarshalPKIXPublicKey(&key.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	return signer{key, public}
}

func (s signer) sign(t *testing.T, prefix, document string, version int64) Signed {
	t.Helper()
	digest := sha256.Sum256([]byte(prefix + document))
	signature, err := ecdsa.SignASN1(rand.Reader, s.key, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return Signed{version, document, base64.StdEncoding.EncodeToString(signature), base64.StdEncoding.EncodeToString(s.public)}
}

func (s signer) holder() Holder {
	return Holder{tenant, agent, []string{Fingerprint(s.public)}}
}

func edited(t *testing.T, document string, edit func(map[string]any)) string {
	t.Helper()
	var content map[string]any
	if err := json.Unmarshal([]byte(document), &content); err != nil {
		t.Fatal(err)
	}
	content["version"] = 7
	edit(content)
	data, err := json.Marshal(content)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestAPlanTheAPISignedIsRead(t *testing.T) {
	signed, fingerprint := example(t)
	p, err := Verify(signed, Holder{tenant, agent, []string{fingerprint}})
	if err != nil {
		t.Fatal(err)
	}
	if len(p.Jobs) != 3 || p.Jobs[0].Mapping.Relation.Name != "SD2010" || p.Jobs[0].Approval != 2 {
		t.Fatalf("%+v", p.Jobs)
	}
	if got := p.Jobs[0].Mapping.Filters[0]; got.Op != "ne" || got.Values[0] != "*" {
		t.Fatalf("%+v", got)
	}
}

func TestAPlanThatIsNotForThisAgentOrNotSignedForItIsRefused(t *testing.T) {
	good, fingerprint := example(t)
	keys := []string{fingerprint}
	holder := Holder{tenant, agent, keys}
	own := newSigner(t, elliptic.P256())
	changed := good
	changed.Document = strings.Replace(good.Document, "SD2010", "SA1010", 1)
	replaced := changed
	replaced.PublicKey = base64.StdEncoding.EncodeToString(own.public)
	version := good
	version.Version++
	other := newSigner(t, elliptic.P384())
	for name, one := range map[string]struct {
		signed Signed
		holder Holder
		want   string
	}{
		"another table":           {changed, holder, "signature is wrong"},
		"a key of the gateway":    {own.sign(t, domain, good.Document, good.Version), holder, "does not trust"},
		"that key, old signature": {replaced, holder, "does not trust"},
		"another tenant":          {good, Holder{agent, agent, keys}, "another agent"},
		"another agent":           {good, Holder{tenant, tenant, keys}, "another agent"},
		"another version outside": {version, holder, "not the one that was signed"},
		"not signed as a plan":    {own.sign(t, "", good.Document, good.Version), own.holder(), "signature is wrong"},
		"another curve":           {other.sign(t, domain, good.Document, good.Version), other.holder(), "not ECDSA P-256"},
		"no key known":            {good, Holder{tenant, agent, nil}, "horizon-agent trust"},
		"nothing":                 {Signed{}, holder, "does not trust"},
		"a signature of nothing":  {Signed{good.Version, good.Document, "", good.PublicKey}, holder, "signature is wrong"},
	} {
		if _, err := Verify(one.signed, one.holder); err == nil || !strings.Contains(err.Error(), one.want) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestAJobSaysOnlyWhatTheFormatCanSay(t *testing.T) {
	good, _ := example(t)
	own := newSigner(t, elliptic.P256())
	mapping := func(content map[string]any) map[string]any {
		return content["jobs"].([]any)[0].(map[string]any)["mapping"].(map[string]any)
	}
	accepted := own.sign(t, domain, edited(t, good.Document, func(map[string]any) {}), 7)
	if _, err := Verify(accepted, own.holder()); err != nil {
		t.Fatal(err)
	}
	filter := func(value any) func(map[string]any) {
		return func(c map[string]any) {
			mapping(c)["filters"] = []any{map[string]any{"column": "A", "op": "eq", "values": []any{value}}}
		}
	}
	for name, edit := range map[string]func(map[string]any){
		"SQL field":       func(c map[string]any) { mapping(c)["sql"] = "SELECT 1" },
		"password field":  func(c map[string]any) { mapping(c)["password"] = "x" },
		"field of a plan": func(c map[string]any) { c["run"] = "x" },
		"format":          func(c map[string]any) { c["format"] = 2 },
		"table":           func(c map[string]any) { mapping(c)["relation"].(map[string]any)["name"] = "A; DROP TABLE B" },
		"line":            func(c map[string]any) { mapping(c)["relation"].(map[string]any)["name"] = "A\n" },
		"schema":          func(c map[string]any) { mapping(c)["relation"].(map[string]any)["schema"] = `dbo"."x` },
		"no schema":       func(c map[string]any) { mapping(c)["relation"].(map[string]any)["schema"] = "" },
		"column": func(c map[string]any) {
			mapping(c)["columns"].(map[string]any)["item_code"] = map[string]any{"kind": "column", "value": "(SELECT 1)"}
		},
		"expression": func(c map[string]any) {
			mapping(c)["columns"].(map[string]any)["item_code"] = map[string]any{"kind": "expression", "value": "A"}
		},
		"watermark":      func(c map[string]any) { mapping(c)["watermark"].(map[string]any)["column"] = "A OR 1=1" },
		"operator":       func(c map[string]any) { mapping(c)["filters"].([]any)[0].(map[string]any)["op"] = "LIKE" },
		"filter column":  func(c map[string]any) { mapping(c)["filters"].([]any)[0].(map[string]any)["column"] = "1=1 --" },
		"fraction":       filter(1.5),
		"boolean":        filter(true),
		"object":         filter(map[string]any{"sql": "x"}),
		"control":        filter("a\x00b"),
		"too long":       filter(strings.Repeat("x", 257)),
		"source":         func(c map[string]any) { mapping(c)["source"] = "../other" },
		"not approved":   func(c map[string]any) { c["jobs"].([]any)[0].(map[string]any)["approval"] = 0 },
		"the same twice": func(c map[string]any) { c["jobs"] = append(c["jobs"].([]any), c["jobs"].([]any)[0]) },
		"never":          func(c map[string]any) { mapping(c)["schedule"] = map[string]any{"daily_at": "99:99"} },
		"first period":   func(c map[string]any) { mapping(c)["history_from"] = "yesterday" },
		"zone":           func(c map[string]any) { mapping(c)["time_zone"] = "../../etc/passwd" },
		"dataset":        func(c map[string]any) { mapping(c)["dataset"] = "x; y" },
		"grain key":      func(c map[string]any) { mapping(c)["grain"].(map[string]any)["keys"] = []any{"a b"} },
		"every minute":   func(c map[string]any) { mapping(c)["schedule"] = map[string]any{"every_minutes": 1} },
	} {
		signed := own.sign(t, domain, edited(t, good.Document, edit), 7)
		if _, err := Verify(signed, own.holder()); err == nil {
			t.Errorf("%s: taken", name)
		}
	}
	two := own.sign(t, domain, accepted.Document+accepted.Document, 7)
	if _, err := Verify(two, own.holder()); err == nil {
		t.Error("two documents: taken")
	}
}

func TestAnOlderPlanIsNeverTakenAgain(t *testing.T) {
	good, _ := example(t)
	own := newSigner(t, elliptic.P256())
	at := func(version int, issued string) Signed {
		document := edited(t, good.Document, func(c map[string]any) { c["version"], c["issued_at"] = version, issued })
		return own.sign(t, domain, document, int64(version))
	}
	dir := t.TempDir()
	for _, version := range []int{8, 9, 9} {
		if _, err := Take(dir, at(version, "a"), own.holder()); err != nil {
			t.Fatal(err)
		}
	}
	for name, signed := range map[string]Signed{"older": at(8, "a"), "same version": at(9, "b")} {
		if _, err := Take(dir, signed, own.holder()); err == nil {
			t.Errorf("%s: taken", name)
		}
	}
	p, _, err := Load(dir, own.holder())
	if err != nil || p.Version != 9 {
		t.Fatalf("%v %v", p, err)
	}

	stored := filepath.Join(dir, File)
	data, err := os.ReadFile(stored) // #nosec G304 -- in the test's own folder
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(stored, []byte(strings.Replace(string(data), "SD2010", "SA1010", 1)), 0o600); err != nil { // #nosec G703 -- in the test's own folder
		t.Fatal(err)
	}
	if _, _, err := Load(dir, own.holder()); err == nil {
		t.Error("a stored plan that somebody changed: read")
	}
	if _, err := Take(dir, at(8, "a"), own.holder()); err == nil {
		t.Error("with no version to compare with: taken")
	}
	if err := Forget(dir); err != nil || Forget(dir) != nil {
		t.Fatal(err)
	}
	if p, _, err := Load(dir, own.holder()); p != nil || err != nil {
		t.Fatalf("%v %v", p, err)
	}
}

func TestTheCodeSaysWhoTheAgentIsAndWhichKeyToTrust(t *testing.T) {
	_, key := example(t)
	short := tenant + "." + strings.Repeat("a", 32)
	whole := short + "." + strings.ReplaceAll(agent, "-", "") + "." + key
	if got := ParseCode(whole); got != (Code{short, tenant, agent, key}) {
		t.Fatalf("%+v", got)
	}
	if got := ParseCode(short); got != (Code{Gateway: short, TenantID: tenant}) {
		t.Fatalf("%+v", got)
	}
	if got := ParseCode("x." + whole); got != (Code{Gateway: "x." + whole}) {
		t.Fatalf("%+v", got)
	}
}

func TestTrustKeepsTheKeyOfTheStoredPlan(t *testing.T) {
	good, first := example(t)
	second, third, fourth := strings.Repeat("b", 52), strings.Repeat("c", 52), strings.Repeat("d", 52)
	dir := t.TempDir()
	if StoredKey(dir) != "" {
		t.Fatal("a key with no plan")
	}
	holder := Holder{tenant, agent, []string{first}}
	if _, err := Take(dir, good, holder); err != nil {
		t.Fatal(err)
	}
	var err error
	for _, one := range []string{second, third, fourth, third} {
		if holder.Keys, err = Trust(holder.Keys, one, StoredKey(dir)); err != nil {
			t.Fatal(err)
		}
		if _, _, err := Load(dir, holder); err != nil {
			t.Fatal(err)
		}
	}
	if got := strings.Join(holder.Keys, " "); got != strings.Join([]string{first, fourth, third}, " ") {
		t.Fatal(got)
	}
	if keys, err := Trust([]string{second, third}, fourth, first); err != nil || len(keys) != 2 {
		t.Fatalf("%v %v: a key nobody trusted came back", keys, err)
	}
	if _, err := Trust(nil, strings.ToUpper(first), ""); err == nil {
		t.Error("not a fingerprint: trusted")
	}
}

func TestAMappingFromAFileSaysWhichPeriodARowIsOf(t *testing.T) {
	const whole = `{"source":"erp","dataset":"demand_history","relation":{"schema":"s","name":"t"},"columns":{"item_code":{"kind":"column","value":"i"},
		"period_start":{"kind":"column","value":"d"}},"grain":{"keys":["item_code"],"bucket":"week"},"history_from":"2024-01-01",
		"reread":{"periods":5,"full_every_days":7},"schedule":{"daily_at":"02:00"}}`
	if _, err := ReadMapping([]byte(whole)); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"period_start", "history_from", "reread"} {
		var content map[string]any
		if err := json.Unmarshal([]byte(whole), &content); err != nil {
			t.Fatal(err)
		}
		delete(content, name)
		delete(content["columns"].(map[string]any), name)
		data, _ := json.Marshal(content)
		if _, err := ReadMapping(data); err == nil {
			t.Errorf("a mapping without %s was taken", name)
		}
	}
}
