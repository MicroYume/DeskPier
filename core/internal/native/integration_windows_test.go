//go:build windows

package native

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// Reuse this Go test binary as a real third-party stdio service. No interpreter.
func TestNativePeer(t *testing.T) {
	if os.Getenv("DP_PEER") != "fixture" {
		return
	}
	s := mcp.NewServer(&mcp.Implementation{Name: "fixture", Version: "1"}, nil)
	s.AddTool(tool("echo", "Fixture", "text", true), func(ctx context.Context, r *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
		return result(M{"args": json.RawMessage(r.Params.Arguments), "fixture": true}), nil
	})
	if s.Run(context.Background(), &mcp.StdioTransport{}) != nil {
		os.Exit(1)
	}
	os.Exit(0)
}
func waitState(t *testing.T, a *App, ready func(M) bool) M {
	t.Helper()
	deadline := time.Now().Add(9 * time.Second)
	for time.Now().Before(deadline) {
		snap := state(t, a)
		if ready(snap) {
			return snap
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("state timeout")
	return nil
}
func TestGoPeerAllowsOnlySelected(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	config := asJSON(M{"mcpServers": M{"echo-server": M{"command": os.Args[0], "args": []string{"-test.run=^TestNativePeer$"}, "env": M{"DP_PEER": "fixture", "PRIVATE": "must-not-leak"}, "cwd": dir}}})
	id := do(t, a, "import", M{"config": config})["ids"].([]any)[0].(string)
	do(t, a, "start", M{"id": id})
	snap := waitState(t, a, func(v M) bool { return v["servers"].([]any)[1].(M)["running"] == true })
	if strings.Contains(asJSON(snap), "must-not-leak") {
		t.Fatal("env leak")
	}
	auth := do(t, a, "copy", M{"id": id})
	url, k := auth["url"].(string), auth["token"].(string)
	if len(rpc(t, url, k, "tools/list", M{})["tools"].([]any)) != 0 {
		t.Fatal("default allow")
	}
	do(t, a, "tools", M{"id": id, "names": []string{"echo"}})
	do(t, a, "save-address", M{"name": "test", "services": []string{"demo", id}})
	addrID := state(t, a)["addresses"].([]any)[0].(M)["id"]
	do(t, a, "resume-address", M{"id": addrID})
	link := do(t, a, "copy-address", M{"id": addrID})["url"].(string)
	cli := mcp.NewClient(&mcp.Implementation{Name: "client", Version: "1"}, nil)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	session, err := cli.Connect(ctx, &mcp.StreamableClientTransport{Endpoint: link, DisableStandaloneSSE: true, MaxRetries: -1}, &mcp.ClientSessionOptions{ProtocolVersion: "2025-11-25"})
	if err != nil {
		t.Fatal("connect")
	}
	defer session.Close()
	ls, err := session.ListTools(ctx, nil)
	if err != nil || len(ls.Tools) != 4 {
		t.Fatal("combined tools")
	}
	called, e := session.CallTool(ctx, &mcp.CallToolParams{Name: id + "__echo", Arguments: M{"text": "private-marker"}})
	if e != nil || called.IsError || !strings.Contains(asJSON(called), "private-marker") {
		t.Fatal("call failed")
	}
	if strings.Contains(asJSON(state(t, a)), "private-marker") {
		t.Fatal("payload leak")
	}
	do(t, a, "stop", M{"id": id})
	if len(rpc(t, link, "", "tools/list", M{})["tools"].([]any)) != 3 {
		t.Fatal("sibling stopped")
	}
	if rpc(t, link, "", "tools/call", M{"name": id + "__echo"})["isError"] != true {
		t.Fatal("stale grant")
	}
}
func TestNativeTicketAndOrigin(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	if _, e := Start(Options{Dir: dir}); e == nil {
		t.Fatal("duplicate")
	}
	u, e := Control(dir, "ticket")
	if e != nil {
		t.Fatal(e)
	}
	_, k, _ := strings.Cut(u, "#")
	client := request(t, a.Panel+"/api/session", k, M{}, 200)["key"].(string)
	request(t, a.Panel+"/api/session", k, M{}, 403)
	request(t, a.Panel+"/api/state", client, nil, 200)
	for _, h := range []string{"Origin", "X-Forwarded-For", "Host"} {
		req, _ := http.NewRequest("GET", a.Panel+"/api/state", nil)
		req.Header.Set("X-DeskPier", client)
		if h == "Host" {
			req.Host = "invalid.example"
		} else {
			req.Header.Set(h, "https://invalid.example")
		}
		r, e := http.DefaultClient.Do(req)
		if e != nil {
			t.Fatal(e)
		}
		r.Body.Close()
		if r.StatusCode != 403 {
			t.Fatal(h)
		}
	}
	if _, e := Control(dir, "shutdown"); e != nil {
		t.Fatal(e)
	}
	select {
	case <-a.Done():
	case <-time.After(3 * time.Second):
		t.Fatal("shutdown")
	}
	a.Close()
	if _, e := Control(dir, "ticket"); e == nil {
		t.Fatal("stale ticket")
	}
}
func TestNativeStrictImportAndProtection(t *testing.T) {
	for _, s := range []string{`{"mcpServers":{"a":{"command":"x.exe","Command":"other"}}}`, `{"mcpServers":{"a":{"url":"https://example.invalid"}}}`, `{"mcpServers":{"a":{"command":"x.exe","args":["${env:secret}"]}}}`, `{"servers":{"a":{"command":"x.exe","enabled":true}}}`} {
		if _, e := parseServices(s); e == nil {
			t.Fatal("bad import")
		}
	}
	dir := t.TempDir()
	a := boot(t, dir)
	do(t, a, "add-skill", M{"name": "notes", "content": "private-body"})
	a.Close()
	path := filepath.Join(dir, "config.dpapi")
	data, _ := os.ReadFile(path)
	if strings.Contains(string(data), "private-body") {
		t.Fatal("plaintext")
	}
	data[len(data)-1] ^= 7
	os.WriteFile(path, data, 0600)
	if b, e := Start(Options{Dir: dir}); e == nil {
		b.Close()
		t.Fatal("bad storage accepted")
	}
	after, _ := os.ReadFile(path)
	if string(after) != string(data) {
		t.Fatal("corrupt storage overwritten")
	}
}
func TestCommandResolver(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PATH", dir)
	for _, p := range []string{"node.exe", "npm.cmd", "node_modules/npm/bin/npm-cli.js"} {
		name := filepath.Join(dir, p)
		os.MkdirAll(filepath.Dir(name), 0700)
		os.WriteFile(name, []byte{}, 0600)
	}
	cmd, err := command(Launch{Command: "npm", Args: []string{"hi & echo"}})
	if err != nil || cmd.Path != filepath.Join(dir, "node.exe") || len(cmd.Args) != 3 || cmd.Args[2] != "hi & echo" {
		t.Fatal("npm resolver")
	}
	if _, e := command(Launch{Command: filepath.Join(dir, "runner.cmd")}); e == nil {
		t.Fatal("shell shim")
	}
}
func TestPublicIsolation(t *testing.T) {
	a := boot(t, t.TempDir())
	do(t, a, "save-address", M{"name": "private", "services": []string{"demo"}})
	id := state(t, a)["addresses"].([]any)[0].(M)["id"]
	do(t, a, "resume-address", M{"id": id})
	link := do(t, a, "copy-address", M{"id": id})["url"].(string)
	for _, base := range []string{a.Panel, a.Local} {
		request(t, strings.Replace(link, a.Edge, base, 1), "", M{}, 404)
	}
	do(t, a, "public", M{"url": "https://example.invalid"})
	request(t, link, "", M{}, 404)
	do(t, a, "resume-address", M{"id": id})
	request(t, link, "", M{}, 404)
	r, _ := http.NewRequest("POST", a.Edge+"/api/action", strings.NewReader(fmt.Sprint(`{"action":"shutdown"}`)))
	r.Header.Set("X-DeskPier", a.Key)
	res, e := http.DefaultClient.Do(r)
	if e != nil {
		t.Fatal(e)
	}
	defer res.Body.Close()
	b, _ := io.ReadAll(res.Body)
	if res.StatusCode != 404 || len(b) != 0 {
		t.Fatal("admin exposed")
	}
}
