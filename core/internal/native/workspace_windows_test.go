//go:build windows

package native

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func workspaceID(t *testing.T, a *App, name string) (string, string) {
	t.Helper()
	root := t.TempDir()
	x := do(t, a, "add-workspace", M{"name": name, "path": root})
	id := x["ids"].([]any)[0].(string)
	do(t, a, "tools", M{"id": id, "names": []string{"read_file", "write_file", "request_shell"}})
	return id, root
}
func startCall(t *testing.T, url, key, name string, args M) <-chan M {
	t.Helper()
	done := make(chan M, 1)
	go func() {
		defer close(done)
		body, _ := json.Marshal(M{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": M{"name": name, "arguments": args}})
		req, _ := http.NewRequest("POST", url, bytes.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		if key != "" {
			req.Header.Set("Authorization", "Bearer "+key)
		}
		r, e := (&http.Client{Timeout: 10 * time.Second}).Do(req)
		if e != nil {
			return
		}
		defer r.Body.Close()
		var packet struct{ Result M }
		if json.NewDecoder(r.Body).Decode(&packet) == nil {
			done <- packet.Result
		}
	}()
	return done
}
func pendingID(t *testing.T, a *App) string {
	t.Helper()
	snap := waitState(t, a, func(v M) bool { return len(v["pending"].([]any)) == 1 })
	return snap["pending"].([]any)[0].(M)["id"].(string)
}
func linkFor(t *testing.T, a *App, primary string, services ...string) (string, string) {
	t.Helper()
	id := do(t, a, "save-address", M{"name": "group-" + primary, "services": services, "primary": primary})["id"].(string)
	do(t, a, "resume-address", M{"id": id})
	return id, do(t, a, "copy-address", M{"id": id})["url"].(string)
}
func TestAddressModesAndApprovalRevocation(t *testing.T) {
	a := boot(t, t.TempDir())
	w, root := workspaceID(t, a, "one")
	w2, _ := workspaceID(t, a, "two")
	id, link := linkFor(t, a, w, w, w2)
	_, link2 := linkFor(t, a, w2, w, w2)
	do(t, a, "mode", M{"id": id, "mode": "full"})
	args := M{"path": "row.txt", "content": "first"}
	res := <-startCall(t, link, "", "write_file", args)
	if res == nil || res["isError"] == true {
		t.Fatal("full write failed", res)
	}
	args["content"] = "second"
	done := startCall(t, link2, "", w+"__write_file", args)
	p := pendingID(t, a)
	do(t, a, "stop", M{"id": w2})
	if v := <-done; v == nil || v["isError"] != true {
		t.Fatal("in-flight secondary access after primary stop")
	}
	request(t, a.Panel+"/api/action", a.Key, M{"action": "approve", "id": p, "revision": state(t, a)["revision"]}, 409)
	request(t, link2, "", M{}, 404)
	if len(rpc(t, link, "", "tools/list", M{})["tools"].([]any)) != 3 {
		t.Fatal("disabled secondary affected primary")
	}
	data, _ := os.ReadFile(filepath.Join(root, "row.txt"))
	if string(data) != "first" {
		t.Fatal("stale approval applied")
	}
	do(t, a, "restart", M{"id": w})
	done = startCall(t, link, "", "write_file", args)
	do(t, a, "approve", M{"id": pendingID(t, a)})
	if v := <-done; v == nil || v["isError"] == true {
		t.Fatal("approval failed")
	}
	data, _ = os.ReadFile(filepath.Join(root, "row.txt"))
	if string(data) != "second" {
		t.Fatal("write missing")
	}
}
func TestRootReplacementAndPendingDisconnect(t *testing.T) {
	a := boot(t, t.TempDir())
	w, root := workspaceID(t, a, "rep")
	_, link := linkFor(t, a, w, w)
	client := &http.Client{Timeout: 800 * time.Millisecond}
	done := make(chan struct{})
	go func() {
		defer close(done)
		r, e := client.Post(link, "application/json", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"write_file","arguments":{"path":"x","content":"bad"}}}`))
		if e == nil {
			io.Copy(io.Discard, r.Body)
			r.Body.Close()
		}
	}()
	pendingID(t, a)
	<-done
	waitState(t, a, func(v M) bool { return len(v["pending"].([]any)) == 0 })
	if _, e := os.Stat(filepath.Join(root, "x")); !os.IsNotExist(e) {
		t.Fatal("unapproved")
	}
	old := filepath.Join(filepath.Dir(root), "moved-by-test")
	if err := os.Rename(root, old); err != nil {
		t.Fatal(err)
	}
	if os.Mkdir(root, 0700) != nil {
		t.Fatal("test dir")
	}
	os.WriteFile(filepath.Join(root, "x"), []byte("hidden"), 0600)
	r := rpc(t, link, "", "tools/call", M{"name": "read_file", "arguments": M{"path": "x"}})
	if r["isError"] != true || strings.Contains(asJSON(r), "hidden") {
		t.Fatal("identity lost")
	}
}
func TestExtensionOverrides(t *testing.T) {
	a := boot(t, t.TempDir())
	w, _ := workspaceID(t, a, "work")
	id := do(t, a, "add-skill", M{"name": "skill", "content": "private-text"})["ids"].([]any)[0].(string)
	_, fixed := linkFor(t, a, w, w)
	auth := do(t, a, "copy", M{"id": w})
	count := func() int {
		return len(rpc(t, auth["url"].(string), auth["token"].(string), "tools/list", M{})["tools"].([]any))
	}
	if count() != 3 {
		t.Fatal("default")
	}
	do(t, a, "global", M{"id": id, "mode": "on"})
	if count() != 5 {
		t.Fatal("global")
	}
	do(t, a, "override", M{"id": w, "primary": id, "mode": "off"})
	if count() != 3 {
		t.Fatal("off")
	}
	do(t, a, "override", M{"id": w, "primary": id, "mode": "inherit"})
	if count() != 5 || len(rpc(t, fixed, "", "tools/list", M{})["tools"].([]any)) != 3 {
		t.Fatal("fixed or inheritance")
	}
}
