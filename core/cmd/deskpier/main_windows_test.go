//go:build windows

package main

import (
	"bytes"
	"context"
	"debug/pe"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"deskpier.local/core/internal/native"
)

// Build the shipping entry point, then exercise a copy with no checkout,
// interpreters, helpers or developer tools in its working directory or PATH.
func TestStandaloneGateway(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "独立 网关 & 1")
	if e := os.Mkdir(dir, 0700); e != nil {
		t.Fatal(e)
	}
	exe := filepath.Join(dir, "DeskPier.exe")
	build := exec.CommandContext(t.Context(), "go", "build", "-trimpath", "-buildvcs=false", "-mod=readonly", "-ldflags=-s -w -H=windowsgui", "-o", exe, ".")
	build.Env = append(os.Environ(), "CGO_ENABLED=0", "GOPROXY=off")
	if out, e := build.CombinedOutput(); e != nil {
		t.Fatalf("native build: %v %s", e, out)
	}
	bin, e := pe.Open(exe)
	if e != nil {
		t.Fatal(e)
	}
	syms, e := bin.ImportedSymbols()
	bin.Close()
	if e != nil {
		t.Fatal(e)
	}
	for _, sym := range syms {
		if strings.Contains(strings.ToLower(sym), "python") {
			t.Fatal("linked to an interpreter")
		}
	}
	if files, e := os.ReadDir(dir); e != nil || len(files) != 1 {
		t.Fatal("not a clean standalone directory")
	}
	ctx, cancel := context.WithTimeout(t.Context(), 24*time.Second)
	defer cancel()
	run := func(args ...string) *exec.Cmd {
		cmd := exec.CommandContext(ctx, exe, append([]string{"-headless"}, args...)...)
		cmd.Dir = dir
		cmd.Env = []string{"PATH=" + dir, "TEMP=" + dir, "TMP=" + dir, "SYSTEMROOT=" + os.Getenv("SYSTEMROOT"), "WINDIR=" + os.Getenv("WINDIR")}
		return cmd
	}
	proc := run("-panel-port", "0", "-local-port", "0", "-edge-port", "0")
	if e := proc.Start(); e != nil {
		t.Fatal(e)
	}
	exited := make(chan struct{})
	var err error
	go func() { err = proc.Wait(); close(exited) }()
	defer func() { cancel(); <-exited }()
	home := filepath.Join(dir, ".deskpier-native")
	var ticket *url.URL
	for ticket == nil {
		select {
		case <-exited:
			t.Fatal("gateway exited on startup", err)
		case <-time.After(50 * time.Millisecond):
		}
		if u, e := native.Control(home, "ticket"); e == nil {
			ticket, e = url.Parse(u)
			if e != nil {
				t.Fatal("invalid panel location")
			}
		}
	}
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}, Timeout: 4 * time.Second}
	request := func(endpoint, key string, body any) []byte {
		t.Helper()
		method := "POST"
		if body == nil {
			method = "GET"
		}
		data, _ := json.Marshal(body)
		r, e := http.NewRequestWithContext(ctx, method, endpoint, bytes.NewReader(data))
		if e != nil {
			t.Fatal("request")
		}
		r.Header.Set("Accept", "application/json, text/event-stream")
		r.Header.Set("Content-Type", "application/json")
		if strings.Contains(endpoint, "/api/") {
			r.Header.Set("X-DeskPier", key)
		} else if key != "" {
			r.Header.Set("Authorization", "Bearer "+key)
		}
		res, e := client.Do(r)
		if e != nil {
			t.Fatal("gateway not responding")
		}
		defer res.Body.Close()
		v, e := io.ReadAll(io.LimitReader(res.Body, 1<<20))
		if e != nil || res.StatusCode != 200 {
			t.Fatal("request rejected", res.StatusCode)
		}
		return v
	}
	base := "http://" + ticket.Host
	for _, p := range []string{"/", "/panel.js", "/panel.css"} {
		if len(request(base+p, "", nil)) < 500 {
			t.Fatal("missing embedded asset", p)
		}
	}
	var session struct{ Key string }
	var snap struct{ Revision uint64 }
	var auth struct{ URL, Token string }
	if json.Unmarshal(request(base+"/api/session", ticket.Fragment, native.M{}), &session) != nil || session.Key == "" {
		t.Fatal("session")
	}
	if json.Unmarshal(request(base+"/api/state", session.Key, nil), &snap) != nil {
		t.Fatal("state")
	}
	if json.Unmarshal(request(base+"/api/action", session.Key, native.M{"action": "copy", "id": "demo", "revision": snap.Revision}), &auth) != nil {
		t.Fatal("connection")
	}
	rpc := native.M{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": native.M{"name": "echo", "arguments": native.M{"text": "原生回环"}}}
	if !bytes.Contains(request(auth.URL, auth.Token, rpc), []byte("原生回环")) {
		t.Fatal("native MCP call failed")
	}
	if run("-stop").Run() != nil {
		t.Fatal("native stop failed")
	}
	<-exited
	if err != nil {
		t.Fatal("unclean exit", err)
	}
	if _, e := os.Stat(filepath.Join(home, "control.dpapi")); !os.IsNotExist(e) {
		t.Fatal("stale launcher credentials")
	}
}
