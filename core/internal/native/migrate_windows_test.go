//go:build windows

package native

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func wrapLegacy(t *testing.T, text string) string {
	t.Helper()
	blob, err := protect([]byte(text), true)
	if err != nil {
		t.Fatal(err)
	}
	return base64.StdEncoding.EncodeToString(blob)
}
func countLegacyCodexReads(t *testing.T, real bool) *int {
	t.Helper()
	previous := legacyLoadCodex
	reads := 0
	legacyLoadCodex = func() (map[string]json.RawMessage, error) {
		reads++
		if real {
			return previous()
		}
		return map[string]json.RawMessage{}, nil
	}
	t.Cleanup(func() { legacyLoadCodex = previous })
	return &reads
}

func legacyFixture(t *testing.T, dir string) (M, string) {
	t.Helper()
	id, unlock, e := pin(dir, "")
	if e != nil {
		t.Fatal(e)
	}
	unlock()
	var serial, hi, lo uint32
	if _, e = fmt.Sscanf(id, "%08x:%08x%08x", &serial, &hi, &lo); e != nil {
		t.Fatal(e)
	}
	root := M{"path": dir, "identity": fmt.Sprintf("%d-%d-%d", serial, hi, lo)}
	service := wrapLegacy(t, asJSON(M{"command": "unavailable.exe", "env": M{"FILTER": "private-env"}}))
	skill := wrapLegacy(t, "---\nname: sample\ndescription: example\n---\nprivate-skill")
	key := secret()
	uid := "111111111111111111111111"
	link := M{"id": uid, "name": "group", "slug": "lab", "key": key, "workspaces": []string{"w"}, "services": []string{"m"}, "skills": []string{"sample"}, "mode": "full", "policy": "auto", "base": "https://demo.example.invalid:8443", "remember": true, "scope": "", "bindings": []string{}}
	return M{"servers": M{"m": M{"sealed": service, "adapter": "standard", "enabled": true, "allowed_tools": []string{"shell"}}, "w": M{"title": "project", "adapter": "standard", "workspace": root}, "old": M{"codex": "x"}}, "library": M{"skills": M{"sample": M{"name": "sample", "description": "example", "sealed": skill}}, "enabled": []string{"mcp:m"}}, "addresses": M{uid: wrapLegacy(t, asJSON(link))}}, key
}
func TestLegacyPreviewAndOptIn(t *testing.T) {
	t.Setenv("CODEX_HOME", t.TempDir())
	reads := countLegacyCodexReads(t, false)
	dir := t.TempDir()
	a := boot(t, dir)
	old, key := legacyFixture(t, t.TempDir())
	input := M{"config": asJSON(old)}
	before := state(t, a)
	preview := do(t, a, "legacy-preview", input)
	if len(preview["items"].([]any)) != 4 || len(preview["skipped"].([]any)) != 1 || asJSON(before) != asJSON(state(t, a)) {
		t.Fatal("preview altered config or missed resources")
	}
	do(t, a, "legacy-import", input)
	snap := state(t, a)
	for _, s := range []string{key, "private-env", "private-skill", "unavailable.exe"} {
		if strings.Contains(asJSON(snap)+asJSON(preview), s) {
			t.Fatal("leak")
		}
	}
	for _, v := range snap["servers"].([]any)[1:] {
		s := v.(M)
		if s["running"] != false || s["auto"] != false || s["global"] != false || s["mode"] != "ask" {
			t.Fatal("inherited privileges")
		}
	}
	addr := snap["addresses"].([]any)[0].(M)
	if addr["active"] != false || addr["auto"] != false || addr["mode"] != "ask" {
		t.Fatal("unexpected activation")
	}
	data := M{"id": addr["id"]}
	link := do(t, a, "copy-address", data)["url"].(string)
	if link != "https://demo.example.invalid:8443/lab/"+key {
		t.Fatal("did not preserve fixed address")
	}
	local := a.Edge + "/lab/" + key
	request(t, local, "", M{}, 404)
	do(t, a, "start", M{"id": addr["primary"]})
	do(t, a, "resume-address", data)
	if n := len(rpc(t, local, "", "tools/list", M{})["tools"].([]any)); n != 5 {
		t.Fatalf("workspace: %d", n)
	}
	a.Close()
	b := boot(t, dir)
	request(t, b.Edge+"/lab/"+key, "", M{}, 404)
	if do(t, b, "copy-address", data)["url"] != link {
		t.Fatal("lost old URL on restart")
	}
	if *reads != 0 {
		t.Fatal("invalid legacy Codex reference accessed the source")
	}
}
func TestLegacyRefusesRebinding(t *testing.T) {
	t.Setenv("CODEX_HOME", t.TempDir())
	reads := countLegacyCodexReads(t, false)
	a := boot(t, t.TempDir())
	old, _ := legacyFixture(t, t.TempDir())
	srv := old["servers"].(M)
	srv["w"].(M)["workspace"].(M)["identity"] = "0-0-0"
	srv["m"].(M)["sealed"] = "broken"
	do(t, a, "legacy-import", M{"config": asJSON(old)})
	snap := state(t, a)
	if len(snap["servers"].([]any)) != 2 || len(snap["addresses"].([]any)) != 0 || snap["publicBase"] != "" {
		t.Fatal("partially rebound address")
	}
	old, _ = legacyFixture(t, t.TempDir())
	do(t, a, "public", M{"url": "https://different.invalid"})
	do(t, a, "legacy-import", M{"config": asJSON(old)})
	if len(state(t, a)["addresses"].([]any)) != 0 {
		t.Fatal("wrong origin accepted")
	}
	if *reads != 0 {
		t.Fatal("invalid legacy Codex reference accessed the source")
	}
}

func TestLegacyCodexDigestCompatibility(t *testing.T) {
	raw := json.RawMessage(`{"args":["中文","\ud83d\ude00","line\nfeed","quote\"\\"],"command":"native.exe","enabled":false,"env":{"Z":"值","A":"true"},"startup_timeout_sec":20}`)
	// Python: json.dumps(entry, sort_keys=True), including its default separators.
	canonical := `{"args": ["\u4e2d\u6587", "\ud83d\ude00", "line\nfeed", "quote\"\\"], "command": "native.exe", "enabled": false, "env": {"A": "true", "Z": "\u503c"}, "startup_timeout_sec": 20}`
	got, ok := legacyDigest(raw)
	if !ok || got != sourceDigest([]byte(canonical)) {
		t.Fatalf("Python-compatible digest mismatch: %q, %v", got, ok)
	}
	for _, unsupported := range []string{`{"timeout":1.5}`, `{"timeout":1e2}`, `{"nested":[1,2.5]}`} {
		if digest, ok := legacyDigest(json.RawMessage(unsupported)); ok || digest != "" {
			t.Fatalf("unsupported number accepted: %s", unsupported)
		}
	}
}

func TestLegacyCodexInvalidNeverReadsSource(t *testing.T) {
	t.Setenv("CODEX_HOME", t.TempDir())
	reads := countLegacyCodexReads(t, false)
	a := boot(t, t.TempDir())
	fingerprint := strings.Repeat("a", 64)
	cases := map[string]M{
		"missing fingerprint": {"codex": "peer"},
		"short fingerprint":   {"codex": "peer", "fingerprint": "abc"},
		"upper fingerprint":   {"codex": "peer", "fingerprint": strings.Repeat("A", 64)},
		"invalid reference":   {"codex": "../peer", "fingerprint": fingerprint},
		"bad adapter":         {"codex": "peer", "fingerprint": fingerprint, "adapter": "xuexitong"},
		"invalid title":       {"codex": "peer", "fingerprint": fingerprint, "title": "bad\nname"},
		"public":              {"codex": "peer", "fingerprint": fingerprint, "public": true},
		"command mixed":       {"codex": "peer", "fingerprint": fingerprint, "command": "copied.exe"},
		"args mixed":          {"codex": "peer", "fingerprint": fingerprint, "args": []string{}},
		"sealed mixed":        {"codex": "peer", "fingerprint": fingerprint, "sealed": nil},
		"workspace mixed":     {"codex": "peer", "fingerprint": fingerprint, "workspace": nil},
		"aggregate mixed":     {"codex": "peer", "fingerprint": fingerprint, "aggregate": false},
		"unknown mixed":       {"codex": "peer", "fingerprint": fingerprint, "url": "https://invalid.example"},
		"ordinary service":    {"command": "ordinary.exe"},
	}
	for name, service := range cases {
		t.Run(name, func(t *testing.T) {
			do(t, a, "legacy-preview", M{"config": asJSON(M{"servers": M{"bad": service}})})
			if *reads != 0 {
				t.Fatal("invalid or ordinary entry opened Codex config")
			}
		})
	}
}

func TestLegacyCodexReferenceMigration(t *testing.T) {
	home := t.TempDir()
	t.Setenv("CODEX_HOME", home)
	reads := countLegacyCodexReads(t, true)
	cwd := t.TempDir()
	path := filepath.Join(home, "config.toml")
	toml := fmt.Sprintf(`[mcp_servers."alpha-peer"]
command = '%s'
args = ["-test.run=^TestNativePeer$", "--私密"]
cwd = '%s'
enabled = true
startup_timeout_sec = 20
[mcp_servers."alpha-peer".env]
DP_PEER = "fixture"
PRIVATE = "私有"
`, os.Args[0], cwd)
	if err := os.WriteFile(path, []byte(toml), 0600); err != nil {
		t.Fatal(err)
	}
	quote := func(value string) string {
		raw, err := json.Marshal(value)
		if err != nil || strings.ContainsRune(value, '\x27') {
			t.Fatal("bad synthetic path")
		}
		return string(raw)
	}
	// Independently encode the exact old Python shape; do not use legacyDigest here.
	canonical := fmt.Sprintf(`{"args": ["-test.run=^TestNativePeer$", "--\u79c1\u5bc6"], "command": %s, "cwd": %s, "enabled": true, "env": {"DP_PEER": "fixture", "PRIVATE": "\u79c1\u6709"}, "startup_timeout_sec": 20}`, quote(os.Args[0]), quote(cwd))
	fingerprint := sourceDigest([]byte(canonical))
	reference := M{"title": "迁移引用", "codex": "alpha-peer", "fingerprint": fingerprint, "adapter": "standard", "enabled": true, "allowed_tools": []string{"unsafe"}}
	duplicate := M{"title": "另一个名称", "codex": "alpha-peer", "fingerprint": fingerprint, "adapter": "standard"}
	uid := "222222222222222222222222"
	key := secret()
	link := M{"id": uid, "name": "Codex 组合", "slug": "codex-lab", "key": key, "services": []string{"legacy_peer"}, "base": "https://demo.example.invalid:8443", "mode": "full", "policy": "auto"}
	old := M{"servers": M{"legacy_peer": reference, "other": duplicate}, "addresses": M{uid: wrapLegacy(t, asJSON(link))}}
	input := M{"config": asJSON(old)}
	a := boot(t, t.TempDir())
	preview := do(t, a, "legacy-preview", input)
	if *reads != 1 || len(preview["items"].([]any)) != 2 || len(preview["skipped"].([]any)) != 1 {
		t.Fatalf("preview/read/duplicate mismatch: %s, reads=%d", asJSON(preview), *reads)
	}
	if strings.Contains(asJSON(preview), os.Args[0]) || strings.Contains(asJSON(preview), "私密") || strings.Contains(asJSON(preview), "私有") || strings.Contains(asJSON(preview), cwd) {
		t.Fatal("preview copied launch settings")
	}
	do(t, a, "legacy-import", input)
	if *reads != 2 {
		t.Fatalf("source reads across preview/import = %d", *reads)
	}
	stored, err := load(a.path)
	if err != nil {
		t.Fatal(err)
	}
	var migrated *Service
	for i := range stored.Servers {
		if stored.Servers[i].Codex == "alpha-peer" {
			if migrated != nil {
				t.Fatal("same Codex source imported twice")
			}
			migrated = &stored.Servers[i]
		}
	}
	if migrated == nil || migrated.Name != "迁移引用" || migrated.Fingerprint == fingerprint || len(migrated.Fingerprint) != 64 {
		t.Fatalf("reference not re-pinned: %+v", migrated)
	}
	if migrated.Launch.Command != "" || migrated.Launch.Cwd != "" || len(migrated.Launch.Args) != 0 || len(migrated.Launch.Env) != 0 || len(migrated.Launch.Vars) != 0 || migrated.Auto || migrated.Global || len(migrated.Enabled) != 0 {
		t.Fatalf("launch or privileges copied: %+v", migrated)
	}
	if len(stored.Addresses) != 1 || !stored.Addresses[0].Paused || stored.Addresses[0].Auto || len(stored.Addresses[0].Services) != 1 || stored.Addresses[0].Services[0] != migrated.ID {
		t.Fatalf("address association lost: %+v", stored.Addresses)
	}
	snap := state(t, a)
	if len(snap["servers"].([]any)) != 2 {
		t.Fatal("duplicate service visible")
	}
	for _, raw := range snap["servers"].([]any)[1:] {
		s := raw.(M)
		if s["origin"] != "codex" || s["running"] != false || s["auto"] != false || s["global"] != false || s["mode"] != "ask" {
			t.Fatalf("unsafe migrated state: %s", asJSON(s))
		}
	}
	cmd, err := migrated.launchCommand()
	if err != nil || filepath.Clean(cmd.Path) != filepath.Clean(os.Args[0]) || cmd.Dir != cwd || len(cmd.Args) != 3 || cmd.Args[2] != "--私密" {
		t.Fatalf("new reference did not resolve: %+v, %v", cmd, err)
	}
	if !strings.Contains(strings.Join(cmd.Env, "\n"), "PRIVATE=私有") {
		t.Fatal("current nested env was not resolved")
	}
	if err := os.WriteFile(path, []byte(strings.Replace(toml, "私有", "已变化", 1)), 0600); err != nil {
		t.Fatal(err)
	}
	if cmd, err := migrated.launchCommand(); cmd != nil || err != errCodexChanged {
		t.Fatalf("changed source silently rebound: %+v, %v", cmd, err)
	}
}
