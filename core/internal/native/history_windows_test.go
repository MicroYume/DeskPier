//go:build windows

package native

import (
	"strings"
	"testing"
)

func TestShellDetailsAreLocalAndEphemeral(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	id, _ := workspaceID(t, a, "shell-history")
	do(t, a, "mode", M{"id": id, "mode": "full"})
	auth := do(t, a, "copy", M{"id": id})
	const cmd = "Write-Output 'private-argument';exit 7"
	out := userData(t, call(t, auth["url"].(string), auth["token"].(string), "request_shell", M{"command": cmd}))
	if out["exit_code"] != float64(7) {
		t.Fatal("missing exit code")
	}
	snap := state(t, a)
	if strings.Contains(asJSON(snap), "private-argument") {
		t.Fatal("command in snapshot")
	}
	entry := snap["history"].([]any)[0].(M)
	ref, ok := entry["detail"].(string)
	if !ok || entry["status"] != "失败" {
		t.Fatal("no on-demand command detail for failed command")
	}
	request(t, a.Panel+"/api/action", auth["token"].(string), M{"action": "command-detail", "revision": snap["revision"], "id": ref}, 403)
	info := do(t, a, "command-detail", M{"id": ref})
	if info["command"] != cmd || info["output"] != nil || info["exit_code"] != float64(7) {
		t.Fatal("wrong command detail")
	}
	do(t, a, "mode", M{"id": id, "mode": "ask"})
	snap = state(t, a)
	if strings.Contains(asJSON(snap), ref) {
		t.Fatal("command still accessible")
	}
	request(t, a.Panel+"/api/action", a.Key, M{"action": "command-detail", "id": ref, "revision": snap["revision"]}, 409)
	ch := startCall(t, auth["url"].(string), auth["token"].(string), "request_shell", M{"command": "Write-Output 'no-late-event'"})
	approval := pendingID(t, a)
	do(t, a, "clear-history", M{})
	do(t, a, "approve", M{"id": approval})
	userData(t, <-ch)
	if len(state(t, a)["history"].([]any)) != 0 {
		t.Fatal("late result resurrected history")
	}
	a.Close()
	b := boot(t, dir)
	if len(state(t, b)["history"].([]any)) != 0 {
		t.Fatal("history persisted")
	}
}
