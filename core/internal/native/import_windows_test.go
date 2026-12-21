//go:build windows

package native

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func codexSample(t *testing.T) (string, string) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("CODEX_HOME", home)
	path := filepath.Join(home, "config.toml")
	raw := fmt.Sprintf(`model = "fixture"
[profiles.local]
name = "not-a-service"
[mcp_servers."alpha-peer"]
command = '%s'
args = [
 "-test.run=^TestNativePeer$", # a real stdio fixture
]
startup_timeout_sec = 20
[mcp_servers."alpha-peer".env]
DP_PEER = "fixture"
PRIVATE = "private-value"
[mcp_servers.b]
command = "not-started.exe"
args = ["secret-arg"]
env_vars = ["FAKE_TEST_TOKEN"]
[mcp_servers.remote]
url = "https://fixture.invalid/private-value"
[mcp_servers.broken]
command = "bad"
args = [123]
`, os.Args[0])
	if err := os.WriteFile(path, []byte("\ufeff"+raw), 0600); err != nil {
		t.Fatal(err)
	}
	return path, raw
}
func TestCodexImportPinnedAndPrivate(t *testing.T) {
	path, raw := codexSample(t)
	data := t.TempDir()
	a := boot(t, data)
	p := do(t, a, "preview-codex", M{})
	items := p["items"].([]any)
	if len(items) != 4 || strings.Contains(asJSON(p), "private-value") || strings.Contains(asJSON(p), "secret-arg") || strings.Contains(asJSON(p), ".exe") || strings.Contains(asJSON(p), "FAKE_TEST_TOKEN") {
		t.Fatal("preview leaked or misparsed")
	}
	var ids []any
	for _, entry := range items {
		v := entry.(M)
		if v["reason"] == "" {
			ids = append(ids, v["id"])
		}
	}
	if len(ids) != 2 {
		t.Fatal("stdio only")
	}
	in := M{"action": "import-codex", "ticket": p["ticket"], "ids": ids, "revision": state(t, a)["revision"]}
	client := request(t, a.Panel+"/api/session", a.ticket(), M{}, 200)["key"].(string)
	request(t, a.Panel+"/api/action", client, in, 409)
	reply := request(t, a.Panel+"/api/action", a.Key, in, 200)
	request(t, a.Panel+"/api/action", a.Key, in, 409)
	sid := reply["ids"].([]any)[0].(string)
	s := state(t, a)["servers"].([]any)[1].(M)
	if s["name"] != "alpha-peer" || s["running"] != false || s["auto"] != false || s["global"] != false || s["origin"] != "codex" {
		t.Fatal("unsafe import")
	}
	c, err := load(a.path)
	if err != nil || strings.Contains(asJSON(c), "private-value") || strings.Contains(asJSON(c), "secret-arg") {
		t.Fatal("copied launch settings")
	}
	if do(t, a, "preview-codex", M{})["items"].([]any)[0].(M)["reason"] == "" {
		t.Fatal("duplicate")
	}
	do(t, a, "start", M{"id": sid})
	waitState(t, a, func(v M) bool { return v["servers"].([]any)[1].(M)["running"] == true })
	auth := do(t, a, "copy", M{"id": sid})
	if len(rpc(t, auth["url"].(string), auth["token"].(string), "tools/list", M{})["tools"].([]any)) != 0 {
		t.Fatal("auto grant")
	}
	a.Close()
	if err = os.WriteFile(path, []byte(strings.ReplaceAll(raw, "private-value", "changed")), 0600); err != nil {
		t.Fatal(err)
	}
	a = boot(t, data)
	do(t, a, "start", M{"id": sid})
	snap := waitState(t, a, func(v M) bool { return v["servers"].([]any)[1].(M)["starting"] == false })
	s = snap["servers"].([]any)[1].(M)
	if s["running"] == true || !strings.Contains(s["error"].(string), "Codex") || strings.Contains(asJSON(snap), "changed") {
		t.Fatal("did not reject changed definition")
	}
}
func TestCodexStaleAndInvalid(t *testing.T) {
	path, raw := codexSample(t)
	a := boot(t, t.TempDir())
	p := do(t, a, "preview-codex", M{})
	items := p["items"].([]any)
	if e := os.WriteFile(path, []byte(strings.Replace(raw, "secret-arg", "updated", 1)), 0600); e != nil {
		t.Fatal(e)
	}
	request(t, a.Panel+"/api/action", a.Key, M{"action": "import-codex", "revision": state(t, a)["revision"], "ticket": p["ticket"], "ids": []any{items[0].(M)["id"], items[1].(M)["id"]}}, 409)
	if len(state(t, a)["servers"].([]any)) != 1 {
		t.Fatal("partial")
	}
	if err := os.WriteFile(path, []byte("[mcp_servers.b]\ncommand = private-value"), 0600); err != nil {
		t.Fatal(err)
	}
	r := request(t, a.Panel+"/api/action", a.Key, M{"action": "preview-codex", "revision": state(t, a)["revision"]}, 400)
	if strings.Contains(asJSON(r), "private-value") {
		t.Fatal("raw error")
	}
}
func TestSelectableJSONPreview(t *testing.T) {
	a := boot(t, t.TempDir())
	raw := `{"mcpServers":{"demo":{"command":"a"},"remote":{"url":"fixture.invalid"},"hello":{"command":"example.exe","args":["secret-arg"]}}}`
	p := do(t, a, "preview-json", M{"config": raw})
	items := p["items"].([]any)
	if len(items) != 3 || strings.Contains(asJSON(p), "secret-arg") {
		t.Fatal("preview")
	}
	good := items[1].(M)
	if good["name"] != "hello" || good["reason"] != "" || items[0].(M)["reason"] == "" || items[2].(M)["reason"] == "" {
		t.Fatal("mixed selection")
	}
	do(t, a, "import-json", M{"config": raw, "ticket": p["ticket"], "ids": []any{good["id"]}})
	if len(state(t, a)["servers"].([]any)) != 2 {
		t.Fatal("wrong count")
	}
}
