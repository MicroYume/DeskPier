//go:build windows

package native

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func boot(t *testing.T, dir string) *App {
	t.Helper()
	a, err := Start(Options{Dir: dir})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(a.Close)
	return a
}
func request(t *testing.T, url, key string, body any, code int) M {
	t.Helper()
	method := "POST"
	if body == nil {
		method = "GET"
	}
	data, _ := json.Marshal(body)
	req, err := http.NewRequest(method, url, bytes.NewReader(data))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	if strings.Contains(url, "/api/") {
		req.Header.Set("X-DeskPier", key)
	} else if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	resp, e := (&http.Client{Timeout: 12 * time.Second}).Do(req)
	if e != nil {
		t.Fatal("loopback request failed")
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != code {
		t.Fatalf("status %d want %d", resp.StatusCode, code)
	}
	var out M
	json.Unmarshal(b, &out)
	return out
}
func state(t *testing.T, a *App) M {
	t.Helper()
	return request(t, a.Panel+"/api/state", a.Key, nil, 200)
}
func do(t *testing.T, a *App, op string, data M) M {
	t.Helper()
	data["action"] = op
	data["revision"] = state(t, a)["revision"]
	return request(t, a.Panel+"/api/action", a.Key, data, 200)
}
func rpc(t *testing.T, url, token, method string, params M) M {
	t.Helper()
	r := request(t, url, token, M{"id": 1, "jsonrpc": "2.0", "method": method, "params": params}, 200)
	if r["result"] == nil {
		t.Fatalf("no %s result", method)
	}
	return r["result"].(M)
}
func TestNativeVersion(t *testing.T) {
	a := boot(t, t.TempDir())
	version, _ := state(t, a)["version"].(string)
	if version == "" || version == "native" {
		t.Fatal("no release version in panel state")
	}
	ck := do(t, a, "copy", M{"id": "demo"})
	r := rpc(t, ck["url"].(string), ck["token"].(string), "initialize", M{
		"protocolVersion": "2025-06-18", "capabilities": M{},
		"clientInfo": M{"name": "test", "version": "1"},
	})
	info, _ := r["serverInfo"].(M)
	if info["name"] != "DeskPier" || info["version"] != version {
		t.Fatal("MCP and panel report different releases")
	}
}

func TestNativeIsolatedLifecycle(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	request(t, a.Panel+"/api/state", "invalid", nil, 403)
	request(t, a.Edge+"/api/state", a.Key, nil, 404)
	ck := do(t, a, "copy", M{"id": "demo"})
	url, key := ck["url"].(string), ck["token"].(string)
	request(t, url, "invalid", M{}, 401)
	if len(rpc(t, url, key, "tools/list", M{})["tools"].([]any)) != 3 {
		t.Fatal("demo")
	}
	r := rpc(t, url, key, "tools/call", M{"name": "echo", "arguments": M{"text": "private payload"}})
	if r["structuredContent"].(M)["text"] != "private payload" {
		t.Fatal("echo")
	}
	old := state(t, a)
	do(t, a, "tools", M{"id": "demo", "names": []string{"echo"}})
	request(t, a.Panel+"/api/action", a.Key, M{"action": "stop", "id": "demo", "revision": old["revision"]}, 409)
	do(t, a, "save-address", M{"name": "Preview", "slug": "example", "services": []string{"demo"}, "auto": true})
	id := state(t, a)["addresses"].([]any)[0].(M)["id"]
	addr := M{"id": id}
	do(t, a, "resume-address", addr)
	link := do(t, a, "copy-address", addr)["url"].(string)
	if len(rpc(t, link, "", "tools/list", M{})["tools"].([]any)) != 1 {
		t.Fatal("address")
	}
	snap, _ := json.Marshal(state(t, a))
	if bytes.Contains(snap, []byte(key)) || bytes.Contains(snap, []byte(link)) || bytes.Contains(snap, []byte("private payload")) {
		t.Fatal("secret in state")
	}
	a.Close()
	b := boot(t, dir)
	if !state(t, b)["addresses"].([]any)[0].(M)["active"].(bool) {
		t.Fatal("not restored")
	}
	link = do(t, b, "copy-address", addr)["url"].(string)
	do(t, b, "reset-address", addr)
	request(t, link, "", M{}, 404)
	do(t, b, "emergency", M{})
	b.Close()
	c := boot(t, dir)
	if state(t, c)["addresses"].([]any)[0].(M)["active"].(bool) {
		t.Fatal("emergency lost")
	}
	raw, err := os.ReadFile(filepath.Join(dir, "config.dpapi"))
	if err != nil || bytes.Contains(raw, []byte(key)) {
		t.Fatal("unprotected config")
	}
}
func TestCancelledApproval(t *testing.T) {
	a := boot(t, t.TempDir())
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if a.confirm(ctx, Service{ID: "demo"}, "test", "private", false) {
		t.Fatal("cancelled")
	}
	if len(state(t, a)["pending"].([]any)) != 0 {
		t.Fatal("pending leaked")
	}
}

func TestCustomAddressKeyIsCreateOnly(t *testing.T) {
	a := boot(t, t.TempDir())
	initial := secret()
	create := M{"action": "save-address", "name": "custom", "slug": "custom", "key": initial, "services": []string{"demo"}}
	id := do(t, a, "save-address", create)["id"].(string)
	if strings.Contains(asJSON(state(t, a)), initial) || !strings.HasSuffix(do(t, a, "copy-address", M{"id": id})["url"].(string), "/"+initial) {
		t.Fatal("custom key not scoped to copy")
	}
	create["slug"] = "second"
	for _, k := range []string{initial, "short", strings.Repeat("ab", 21) + "c", strings.Repeat("$", 43)} {
		create["key"] = k
		create["revision"] = state(t, a)["revision"]
		request(t, a.Panel+"/api/action", a.Key, create, 400)
	}
	create["key"] = secret()
	create["id"] = id
	request(t, a.Panel+"/api/action", a.Key, create, 400)
	do(t, a, "reset-address", M{"id": id})
	if strings.Contains(do(t, a, "copy-address", M{"id": id})["url"].(string), initial) {
		t.Fatal("reset kept old key")
	}
}
