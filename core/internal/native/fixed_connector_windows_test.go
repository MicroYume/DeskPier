//go:build windows

package native

import (
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strings"
	"testing"
	"time"
)

const testPublicHost = "gateway.example.ts.net:8443"

func fixedEndpoint(t *testing.T, a *App) (string, string) {
	t.Helper()
	do(t, a, "public", M{"url": "https://" + testPublicHost})
	id := do(t, a, "save-address", M{"name": "route", "services": []string{"demo"}, "activate": true, "auto": true, "mode": "ask"})["id"].(string)
	link, err := url.Parse(do(t, a, "copy-public-address", M{"id": id})["url"].(string))
	if err != nil || link.Host != testPublicHost || link.Scheme != "https" {
		t.Fatal("invalid generated URL")
	}
	return id, a.Edge + link.EscapedPath()
}

// Replay the reverse proxy's inbound Host and headers over actual loopback.
// Never connect to the public endpoint, or put the capability in failure output.
func forwardedStatus(t *testing.T, target, host, body string, origins ...string) (int, M) {
	t.Helper()
	method := "POST"
	if body == "" {
		method = "HEAD"
	}
	req, err := http.NewRequest(method, target, strings.NewReader(body))
	if err != nil {
		t.Fatal("bad target")
	}
	req.Host = host
	req.Header.Set("X-Forwarded-Host", host)
	req.Header.Set("X-Forwarded-Proto", "https")
	req.Header.Set("X-Forwarded-For", "192.0.2.1")
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	for _, s := range origins {
		req.Header.Add("Origin", s)
	}
	client := &http.Client{Timeout: 4 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	res, err := client.Do(req)
	if err != nil {
		t.Fatal("loopback failed")
	}
	defer res.Body.Close()
	var data M
	_ = json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&data)
	return res.StatusCode, data
}
func TestFixedConnectorHandshake(t *testing.T) {
	a := boot(t, t.TempDir())
	id, endpoint := fixedEndpoint(t, a)
	for _, tc := range []struct {
		name    string
		origins []string
	}{{"no-origin", nil}, {"gemini", []string{"https://gemini.google.com"}}, {"configured-origin", []string{"https://" + testPublicHost}}} {
		t.Run(tc.name, func(t *testing.T) {
			for _, step := range []struct {
				name, body string
				want       int
			}{
				{"probe", "", 200},
				{"initialize", `{"jsonrpc":"2.0","method":"initialize","id":0,"params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}`, 200},
				{"initialized", `{"jsonrpc":"2.0","method":"notifications/initialized"}`, 202},
				{"list", `{"jsonrpc":"2.0","method":"tools/list","id":1,"params":{}}`, 200},
				{"call", `{"jsonrpc":"2.0","method":"tools/call","id":2,"params":{"name":"echo","arguments":{"text":"ok"}}}`, 200},
			} {
				code, m := forwardedStatus(t, endpoint, testPublicHost, step.body, tc.origins...)
				if code != step.want {
					t.Errorf("%s: HTTP %d, want %d", step.name, code, step.want)
					continue
				}
				if step.body != "" && code == 200 && (m["result"] == nil || m["error"] != nil) {
					t.Errorf("%s: no result", step.name)
				}
				if step.name == "list" && !strings.Contains(asJSON(m), `"name":"echo"`) {
					t.Error("missing tool")
				}
				if step.name == "call" && !strings.Contains(asJSON(m), `"text":"ok"`) {
					t.Error("missing result")
				}
			}
		})
	}
	for _, bad := range [][]string{{"null"}, {""}, {"http://gemini.google.com"}, {"https://gemini.google.com.invalid"}, {"https://gemini.google.com", "https://other.invalid"}, {"https://gemini.google.com", "https://gemini.google.com"}, {"https://gateway.example.ts.net"}} {
		if status, _ := forwardedStatus(t, endpoint, testPublicHost, "", bad...); status != 403 {
			t.Errorf("invalid origin HTTP %d", status)
		}
	}
	if status, _ := forwardedStatus(t, endpoint, "other.invalid", "", "https://gemini.google.com"); status != 404 {
		t.Errorf("wrong host HTTP %d", status)
	}
	if status, _ := forwardedStatus(t, a.Local+"/mcp/demo", strings.TrimPrefix(a.Local, "http://"), "", "https://gemini.google.com"); status != 403 {
		t.Errorf("local origin HTTP %d", status)
	}
	do(t, a, "pause-address", M{"id": id})
	if status, _ := forwardedStatus(t, endpoint, testPublicHost, "", "https://gemini.google.com"); status != 404 {
		t.Errorf("paused HTTP %d", status)
	}
}

func TestFixedConnectorProbe(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	id, _ := fixedEndpoint(t, a)
	check := func(want string, count float64) {
		t.Helper()
		got := do(t, a, "probe-address", M{"id": id})
		if len(got) != 2 || got["forward"] != want || got["count"] != count {
			t.Fatal("wrong forwarding status, count or non-summary response")
		}
		if len(state(t, a)["history"].([]any)) != 0 {
			t.Fatal("diagnostics should not invoke tools")
		}
	}
	check("idle", 3)
	a.Close()
	a = boot(t, dir)
	check("idle", 3)
	stub := &stubTunnel{make(chan struct{})}
	a.mu.Lock()
	a.netctl = stub
	a.mu.Unlock()
	do(t, a, "tunnel-start", M{})
	waitState(t, a, func(m M) bool { return m["tunnel"] == "running" })
	check("running", 3)
	old := state(t, a)["revision"]
	do(t, a, "stop", M{"id": "demo"})
	check("running", 0)
	request(t, a.Panel+"/api/action", a.Key, M{"action": "probe-address", "id": id, "revision": old}, 409)
	do(t, a, "tunnel-stop", M{})
	msg := request(t, a.Panel+"/api/action", a.Key, M{"action": "probe-address", "id": id, "revision": state(t, a)["revision"]}, 400)
	if msg["url"] != nil || !strings.Contains(asJSON(msg), "暂停") {
		t.Fatal("inactive route needs an actionable error")
	}
	do(t, a, "public", M{"url": "https://custom.invalid"})
	do(t, a, "resume-address", M{"id": id})
	check("external", 0)
	do(t, a, "public", M{"url": ""})
	do(t, a, "resume-address", M{"id": id})
	check("local", 0)
}

func TestFixedConnectorWorkspace(t *testing.T) {
	a := boot(t, t.TempDir())
	workspace, _ := workspaceID(t, a, "sample")
	id, url := linkFor(t, a, workspace, workspace, "demo")
	origin := "https://gemini.google.com"
	if code, _ := forwardedStatus(t, url, strings.TrimPrefix(a.Edge, "http://"), "", origin); code != 403 {
		t.Fatalf("Origin on a local-only endpoint: HTTP %d", code)
	}
	do(t, a, "public", M{"url": "https://" + testPublicHost})
	do(t, a, "resume-address", M{"id": id})
	local := do(t, a, "copy-local-address", M{"id": id})["url"].(string)
	if code, _ := forwardedStatus(t, url, testPublicHost, "", origin); code != 404 {
		t.Fatalf("old key after domain change: HTTP %d", code)
	}
	code, data := forwardedStatus(t, local, testPublicHost, `{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}`, origin)
	if code != 200 || !strings.Contains(asJSON(data), `"name":"read_file"`) || !strings.Contains(asJSON(data), `"name":"demo__echo"`) {
		t.Fatalf("missing workspace or secondary tools: HTTP %d", code)
	}
	if do(t, a, "probe-address", M{"id": id})["count"] != float64(6) {
		t.Fatal("incorrect combined tool count")
	}
}

func TestFixedConnectorObservedContact(t *testing.T) {
	a := boot(t, t.TempDir())
	id, endpoint := fixedEndpoint(t, a)
	other := do(t, a, "save-address", M{"name": "other", "services": []string{"demo"}, "activate": true, "mode": "ask"})["id"].(string)
	last := func(route string) string {
		t.Helper()
		result := do(t, a, "probe-address", M{"id": route})
		value, _ := result["last"].(string)
		return value
	}
	if last(id) != "" || last(id) != "" {
		t.Fatal("self probe counted as client")
	}
	if code, _ := forwardedStatus(t, endpoint, testPublicHost, "", "https://evil.invalid"); code != 403 || last(id) != "" {
		t.Fatal("rejected origin counted")
	}
	for _, step := range []struct{ body, stage string }{
		{"", "HEAD"},
		{`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"hidden-client","version":"1"}}}`, "初始化"},
		{`{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}`, "工具清单"},
		{`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo","arguments":{"text":"hidden-value"}}}`, "工具调用"},
	} {
		if code, _ := forwardedStatus(t, endpoint, testPublicHost, step.body, "https://gemini.google.com"); code != 200 {
			t.Fatal("unexpected HTTP status", code)
		}
		got := last(id)
		if !strings.Contains(got, step.stage) || strings.Contains(got, "hidden") || strings.Contains(got, "192.0.2") || strings.Contains(got, "/") || len(got) > 80 || last(id) != got || last(other) != "" {
			t.Fatalf("missing or unscoped contact: %s", step.stage)
		}
	}
	do(t, a, "pause-address", M{"id": id})
	do(t, a, "resume-address", M{"id": id})
	if last(id) != "" {
		t.Fatal("contact survived revocation")
	}
}
