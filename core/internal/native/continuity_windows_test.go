//go:build windows

package native

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func call(t *testing.T, url, key, name string, args M) M {
	t.Helper()
	return rpc(t, url, key, "tools/call", M{"name": name, "arguments": args})
}
func userData(t *testing.T, r M) M {
	t.Helper()
	v, ok := r["structuredContent"].(M)
	if !ok || r["isError"] == true {
		t.Fatal("missing result", r)
	}
	return v
}
func TestScopedCheckpoint(t *testing.T) {
	a := boot(t, t.TempDir())
	id, _ := workspaceID(t, a, "project")
	do(t, a, "tools", M{"id": id, "names": []string{"task_checkpoint"}})
	_, link := linkFor(t, a, id, id)
	otherID, other := linkFor(t, a, id, id)
	note := M{"note": "private task note", "expected_revision": 0}
	const tool = "task_checkpoint"
	if userData(t, call(t, link, "", tool, note))["revision"] != float64(1) || call(t, link, "", tool, note)["isError"] != true {
		t.Fatal("stale note accepted")
	}
	if userData(t, call(t, other, "", tool, M{}))["note"] != nil || strings.Contains(asJSON(state(t, a)), "private task note") {
		t.Fatal("note leaked")
	}
	if userData(t, call(t, link, "", tool, M{}))["note"] != note["note"] {
		t.Fatal("note lost")
	}
	userData(t, call(t, other, "", tool, note))
	do(t, a, "pause-address", M{"id": otherID})
	do(t, a, "resume-address", M{"id": otherID})
	if userData(t, call(t, other, "", tool, M{}))["note"] != nil {
		t.Fatal("survived revocation")
	}
}
func TestPollContinuityAndIsolation(t *testing.T) {
	a := boot(t, t.TempDir())
	id, root := workspaceID(t, a, "project")
	do(t, a, "tools", M{"id": id, "names": []string{"request_status", "write_file"}})
	_, link := linkFor(t, a, id, id)
	_, other := linkFor(t, a, id, id)
	a.mu.Lock()
	a.pollAfter = 30 * time.Millisecond
	a.mu.Unlock()
	const status = "request_status"
	args := M{"path": "result.txt", "content": "only once"}
	ticket := userData(t, call(t, link, "", "write_file", args))
	q := M{"request_id": ticket["request_id"], "wait_seconds": 0}
	if ticket["status"] != "pending" || call(t, other, "", status, q)["isError"] != true || userData(t, call(t, link, "", status, q))["status"] != "pending" {
		t.Fatal("invalid poll scope")
	}
	do(t, a, "approve", M{"id": pendingID(t, a)})
	delete(q, "wait_seconds")
	if userData(t, call(t, link, "", status, q))["status"] != "written" || call(t, link, "", status, q)["isError"] != true {
		t.Fatal("lost or replayed")
	}
	if data, _ := os.ReadFile(filepath.Join(root, "result.txt")); string(data) != "only once" {
		t.Fatal("write lost")
	}
	ticket = userData(t, call(t, link, "", "write_file", args))
	q = M{"request_id": ticket["request_id"], "cancel": true}
	if userData(t, call(t, link, "", status, q))["status"] != "cancelled" {
		t.Fatal("cancel")
	}
	waitState(t, a, func(m M) bool { return len(m["pending"].([]any)) == 0 })
	ticket = userData(t, call(t, link, "", "write_file", args))
	do(t, a, "rotate", M{"id": id})
	waitState(t, a, func(m M) bool { return len(m["pending"].([]any)) == 0 })
	if call(t, link, "", status, M{"request_id": ticket["request_id"]})["isError"] != true {
		t.Fatal("poll survived rotation")
	}
}
