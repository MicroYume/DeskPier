//go:build windows

package native

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"deskpier.local/core/internal/localfs"
)

func TestPeerRemovedToolDoesNotLockOutService(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	cfg := asJSON(M{"mcpServers": M{"fixture": M{"command": os.Args[0], "args": []string{"-test.run=^TestNativePeer$"}, "env": M{"DP_PEER": "fixture"}}}})
	id := do(t, a, "import", M{"config": cfg})["ids"].([]any)[0].(string)
	a.mu.Lock()
	a.config.service(id).Enabled = []string{"echo", "removed"}
	a.mu.Unlock()
	do(t, a, "start", M{"id": id})
	s := waitState(t, a, func(v M) bool { return v["servers"].([]any)[1].(M)["starting"] == false })["servers"].([]any)[1].(M)
	if s["running"] != true || len(s["tools"].([]any)) != 1 || s["tools"].([]any)[0].(M)["enabled"] != true {
		t.Fatal("unable to edit the updated catalog")
	}
	a.Close()
	c, e := load(a.path)
	if e != nil || !slices.Equal(c.service(id).Enabled, []string{"echo"}) {
		t.Fatal("removed authorization survived restart")
	}
}

func TestDraftQuotaCountsOnlyActiveChanges(t *testing.T) {
	a := boot(t, t.TempDir())
	id, _ := workspaceID(t, a, "quota")
	do(t, a, "tools", M{"id": id, "names": []string{"write_text"}})
	auth := do(t, a, "copy", M{"id": id})
	a.mu.Lock()
	a.drafts = map[owner]*draft{}
	for range 32 {
		s := newScope()
		t.Cleanup(s.cancel)
		a.drafts[owner{s.ctx, s.ctx}] = &draft{rev: 2, changes: map[string]fileChange{}}
	}
	a.mu.Unlock()
	args := M{"path": "new.txt", "text": "test", "expected_revision": 0}
	res := call(t, auth["url"].(string), auth["token"].(string), "write_text", args)
	if res["isError"] == true {
		t.Fatal("discarded drafts blocked new work")
	}
	do(t, a, "draft-discard", M{"id": state(t, a)["drafts"].([]any)[0].(M)["id"]})
	if call(t, auth["url"].(string), auth["token"].(string), "write_text", args)["isError"] != true {
		t.Fatal("stale write after discard")
	}
}

func TestResumeInterruptedGroup(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	id, root := workspaceID(t, a, "resume")
	path := filepath.Join(root, "existing.txt")
	if e := os.WriteFile(path, []byte("partially applied"), 0600); e != nil {
		t.Fatal(e)
	}
	val := func(s string) localfs.Version { return localfs.Version{Exists: true, Text: s} }
	a.mu.Lock()
	s := *a.config.service(id)
	h := historyEntry{ID: secret(), Identity: s.Identity, Recovery: true, Changes: []fileChange{{"existing.txt", val("orig"), val("partially applied")}, {"other.txt", localfs.Version{}, val("not applied")}}}
	e := a.storeHistory(s, h)
	a.mu.Unlock()
	if e != nil {
		t.Fatal(e)
	}
	a.Close()
	b := boot(t, dir)
	do(t, b, "start", M{"id": id})
	do(t, b, "mode", M{"id": id, "mode": "full"})
	auth := do(t, b, "copy", M{"id": id})
	if call(t, auth["url"].(string), auth["token"].(string), "write_file", M{"path": "blocked.txt", "content": "blocked"})["isError"] != true {
		t.Fatal("unresolved recovery allowed a write")
	}
	if _, e := os.Stat(filepath.Join(root, "blocked.txt")); !os.IsNotExist(e) {
		t.Fatal("write reached disk")
	}
	do(t, b, "undo-write", M{"id": h.ID})
	if data, e := os.ReadFile(path); e != nil || string(data) != "orig" || len(state(t, b)["historyFiles"].([]any)) != 0 {
		t.Fatal("partial group not recovered")
	}
	if _, e := os.Stat(filepath.Join(root, "other.txt")); !os.IsNotExist(e) {
		t.Fatal("unexpected create")
	}
}

func TestSkillNullArguments(t *testing.T) {
	b := binding{scripts: map[string]scriptGrant{"helper": {skillData(), t.Context()}}}
	for _, args := range []string{`null`, `[null]`, `["safe",null]`} {
		if b.scriptCall(json.RawMessage(`{"name":"helper","script":"scripts/hello.py","args":`+args+`}`)) != nil {
			t.Errorf("allowed %s", args)
		}
	}
}

// Keep the cancellation callback queued, as it can be while a poller holds
// the app lock. Permission must also be checked synchronously at pickup.
type deferredGrant struct{ context.Context }

func (deferredGrant) AfterFunc(func()) func() bool { return func() bool { return true } }
func TestPollChecksOriginalScriptGrant(t *testing.T) {
	a := boot(t, t.TempDir())
	id, _ := workspaceID(t, a, "job")
	t.Setenv("PATH", t.TempDir())
	a.mu.Lock()
	r := a.runs[id]
	s := *a.config.service(id)
	a.pollAfter = time.Nanosecond
	a.mu.Unlock()
	s.Enabled = []string{"request_status", "request_shell", "run_skill_script"}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	b := binding{svc: s, run: r, access: r.access.ctx, route: r.access.ctx, request: t.Context(), name: "run_skill_script", mode: "ask", scripts: map[string]scriptGrant{"helper": {skillData(), deferredGrant{ctx}}}}
	res := a.dispatch(t.Context(), b, json.RawMessage(`{"name":"helper","script":"scripts/hello.py"}`))
	task := res.StructuredContent.(M)["request_id"].(string)
	do(t, a, "approve", M{"id": pendingID(t, a)})
	a.mu.Lock()
	j := a.calls[task]
	a.mu.Unlock()
	select {
	case <-j.done:
	case <-time.After(3 * time.Second):
		t.Fatal("timeout")
	}
	// Replace the simulated interpreter error with an opaque successful result.
	a.mu.Lock()
	j.result = result(M{"sensitive": true})
	a.mu.Unlock()
	cancel()
	b.name = "request_status"
	got := a.waitCall(t.Context(), b, task, 0, false, false)
	if !got.IsError || got.StructuredContent != nil {
		t.Fatal("revoked skill result returned")
	}
}

func TestRejectInvalidPublicBase(t *testing.T) {
	for _, s := range []string{"https://example.invalid:99999", "https://example.invalid:0", "https://example.invalid:", "https://ex..ample.invalid", "https://foo.invalid?a=1"} {
		if _, e := publicBase(s); e == nil {
			t.Error(s)
		}
	}
}

func TestNativeToolCheck(t *testing.T) {
	a := boot(t, t.TempDir())
	id, _ := workspaceID(t, a, "tools")
	dir := t.TempDir()
	marker := filepath.Join(dir, "must-not-run")
	for _, name := range []string{"npm.cmd", "node.exe"} {
		if e := os.WriteFile(filepath.Join(dir, name), []byte("@echo unsafe > \""+marker+"\"\r\n"), 0600); e != nil {
			t.Fatal(e)
		}
	}
	if e := os.Link(filepath.Join(dir, "node.exe"), filepath.Join(dir, "python.exe")); e != nil {
		t.Fatal(e)
	}
	if e := os.Mkdir(filepath.Join(dir, "git.exe"), 0700); e != nil {
		t.Fatal(e)
	}
	t.Setenv("PATH", `relative;.;`+dir)
	const tool = "request_tool_check"
	do(t, a, "tools", M{"id": id, "names": []string{tool, "request_status"}})
	auth := do(t, a, "copy", M{"id": id})
	url, key := auth["url"].(string), auth["token"].(string)
	ch := startCall(t, url, key, tool, M{})
	do(t, a, "reject", M{"id": pendingID(t, a)})
	if (<-ch)["isError"] != true {
		t.Fatal("manual denial ignored")
	}
	do(t, a, "mode", M{"id": id, "mode": "auto"})
	result := userData(t, call(t, url, key, tool, M{}))
	tools := result["tools"].(M)
	if result["status"] != "completed" || len(tools) != 6 || tools["npm"] != true || tools["git"] != false || tools["python"] != false || len(result) != 2 {
		t.Fatal("unexpected tool summary", result)
	}
	for _, value := range tools {
		if _, ok := value.(bool); !ok {
			t.Fatal("leaked metadata")
		}
	}
	if call(t, url, key, tool, M{"path": dir})["isError"] != true {
		t.Fatal("accepted path")
	}
	if _, e := os.Stat(marker); !os.IsNotExist(e) {
		t.Fatal("executed a candidate")
	}
}

func TestAddressAutoRestoresOnlyConfirmedResources(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	w, _ := workspaceID(t, a, "primary")
	s := do(t, a, "add-skill", M{"name": "notes", "content": "demo"})["ids"].([]any)[0].(string)
	draft := M{"action": "save-address", "name": "auto", "slug": "auto-test", "services": []string{w}, "auto": true, "primary": w, "revision": state(t, a)["revision"]}
	// An old panel cannot opt services into launch without confirming the names.
	request(t, a.Panel+"/api/action", a.Key, draft, 400)
	draft["startup"] = []string{w, s}
	request(t, a.Panel+"/api/action", a.Key, draft, 400)
	draft["startup"] = []string{w}
	addr := do(t, a, "save-address", draft)["id"].(string)
	do(t, a, "resume-address", M{"id": addr})
	do(t, a, "mode", M{"id": addr, "mode": "full"})
	a.Close()
	b := boot(t, dir)
	before := state(t, b)["addresses"].([]any)[0].(M)
	if before["active"] != true || before["mode"] != "ask" {
		t.Fatal("auto failed to restore a fresh ask connection")
	}
	do(t, b, "auto", M{"id": w})
	draft["id"], draft["services"], draft["startup"] = addr, []string{s, w}, []string{s}
	do(t, b, "save-address", draft)
	do(t, b, "resume-address", M{"id": addr})
	b.Close()
	c := boot(t, dir)
	snap := state(t, c)
	services := snap["servers"].([]any)
	if services[1].(M)["running"] != false || services[2].(M)["running"] != true || snap["addresses"].([]any)[0].(M)["active"] != false {
		t.Fatal("did not preserve manual startup preferences")
	}
	do(t, c, "start", M{"id": w})
	if state(t, c)["addresses"].([]any)[0].(M)["active"] != true {
		t.Fatal("primary start did not restore")
	}
}
