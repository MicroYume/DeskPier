//go:build windows

package native

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestApprovalRejectsStaleFile(t *testing.T) {
	a := boot(t, t.TempDir())
	id, root := workspaceID(t, a, "demo-w")
	_, link := linkFor(t, a, id, id)
	for _, exists := range []bool{false, true} {
		target := filepath.Join(root, "guard.txt")
		if exists {
			os.WriteFile(target, []byte("base"), 0600)
		}
		task := startCall(t, link, "", "write_file", M{"path": "guard.txt", "content": "replace"})
		p := pendingID(t, a)
		if e := os.WriteFile(target, []byte("external"), 0600); e != nil {
			t.Fatal(e)
		}
		do(t, a, "approve", M{"id": p})
		res := <-task
		data, e := os.ReadFile(target)
		if e != nil || string(data) != "external" || res["isError"] != true {
			t.Fatal("stale write allowed")
		}
	}
}
func TestDraftIsolationConflictAndUndo(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	id, root := workspaceID(t, a, "draft")
	do(t, a, "tools", M{"id": id, "names": []string{"draft_status", "read_text", "write_text", "edit_text", "draft_batch"}})
	_, link := linkFor(t, a, id, id)
	_, other := linkFor(t, a, id, id)
	path := filepath.Join(root, "base.txt")
	os.WriteFile(path, []byte("original"), 0600)
	batch := M{"expected_revision": 0, "operations": []M{{"op": "write_text", "path": "new.txt", "text": "sensitive draft"}, {"op": "edit_text", "path": "base.txt", "find": "original", "replacement": "changed"}}}
	data := userData(t, call(t, link, "", "draft_batch", batch))
	if data["revision"] != float64(1) || data["changed_files"] != float64(2) {
		t.Fatal("batch")
	}
	if userData(t, call(t, link, "", "read_text", M{"path": "new.txt"}))["text"] != "sensitive draft" || call(t, other, "", "read_text", M{"path": "new.txt"})["isError"] != true || call(t, link, "", "draft_batch", batch)["isError"] != true {
		t.Fatal("draft scope")
	}
	batch["expected_revision"] = 1
	if call(t, link, "", "draft_batch", batch)["isError"] != true || userData(t, call(t, link, "", "draft_status", M{}))["revision"] != float64(1) {
		t.Fatal("partial publish")
	}
	snap := state(t, a)
	if strings.Contains(asJSON(snap), "sensitive draft") {
		t.Fatal("draft in state")
	}
	d := snap["drafts"].([]any)[0].(M)["id"]
	preview := do(t, a, "draft-preview", M{"id": d})
	if !strings.Contains(asJSON(preview), "sensitive draft") {
		t.Fatal("missing preview")
	}
	os.WriteFile(path, []byte("external"), 0600)
	request(t, a.Panel+"/api/action", a.Key, M{"action": "draft-apply", "id": d, "revision": state(t, a)["revision"]}, 400)
	if _, e := os.Stat(filepath.Join(root, "new.txt")); !os.IsNotExist(e) {
		t.Fatal("partial apply")
	}
	os.WriteFile(path, []byte("original"), 0600)
	do(t, a, "draft-apply", M{"id": d})
	if data, _ := os.ReadFile(path); string(data) != "changed" {
		t.Fatal("not applied")
	}
	a.Close()
	b := boot(t, dir)
	do(t, b, "start", M{"id": id})
	undo := state(t, b)["historyFiles"].([]any)[0].(M)["id"]
	os.WriteFile(path, []byte("outside"), 0600)
	request(t, b.Panel+"/api/action", b.Key, M{"action": "undo-write", "id": undo, "revision": state(t, b)["revision"]}, 400)
	if data, _ := os.ReadFile(path); string(data) != "outside" {
		t.Fatal("undo overwrote user")
	}
	os.WriteFile(path, []byte("changed"), 0600)
	do(t, b, "undo-write", M{"id": undo})
	if data, _ := os.ReadFile(path); string(data) != "original" {
		t.Fatal("undo")
	}
	if _, e := os.Stat(filepath.Join(root, "new.txt")); !os.IsNotExist(e) {
		t.Fatal("created file not reverted")
	}
}
