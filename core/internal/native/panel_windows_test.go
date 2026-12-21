//go:build windows

package native

import (
	"strings"
	"testing"
)

func TestPanelAddressProtocols(t *testing.T) {
	a := boot(t, t.TempDir())
	do(t, a, "save-address", M{"name": "Preview", "slug": "preview", "services": []string{"demo"}})
	id := state(t, a)["addresses"].([]any)[0].(M)["id"]
	link := func(op string) string { return do(t, a, op, M{"id": id})["url"].(string) }
	old := link("copy-local-address")
	if !strings.HasPrefix(old, a.Edge+"/preview/") {
		t.Fatal("wrong loopback")
	}
	r := request(t, a.Panel+"/api/action", a.Key, M{"action": "copy-public-address", "id": id, "revision": state(t, a)["revision"]}, 400)
	if r["url"] != nil || !strings.Contains(asJSON(r), "HTTPS") {
		t.Fatal("must direct user to configure HTTPS")
	}
	rev := state(t, a)["revision"]
	do(t, a, "public", M{"url": "https://example.invalid"})
	request(t, a.Panel+"/api/action", a.Key, M{"action": "copy-public-address", "id": id, "revision": rev}, 409)
	local, public := link("copy-local-address"), link("copy-public-address")
	if old == local || !strings.HasPrefix(local, a.Edge+"/preview/") || public != "https://example.invalid"+strings.TrimPrefix(local, a.Edge) {
		t.Fatal("copy or rotation mismatch")
	}
}
func TestPanelSkillSummary(t *testing.T) {
	a := boot(t, t.TempDir())
	text := "---\r\nname: sample\r\ndescription: >-\r\n  整理项目\r\n  生成测试。\r\nother: private-note\r\n---\r\nprivate-body"
	do(t, a, "add-skill", M{"name": "sample", "content": text})
	snap := state(t, a)
	s := snap["servers"].([]any)[1].(M)
	if s["description"] != "整理项目 生成测试。" || strings.Contains(asJSON(snap), "private-") {
		t.Fatal("skill description or privacy")
	}
	do(t, a, "add-skill", M{"name": "plain", "content": "description: private-body"})
	if strings.Contains(asJSON(state(t, a)), "private-") {
		t.Fatal("body used for description")
	}
}

func TestPanelSkillActivation(t *testing.T) {
	a := boot(t, t.TempDir())
	add := func(name string) string {
		id := do(t, a, "add-skill", M{"name": name, "content": "demo"})["ids"].([]any)[0].(string)
		do(t, a, "stop", M{"id": id})
		return id
	}
	skill := add("quick")
	do(t, a, "global", M{"id": skill, "mode": "on"})
	if state(t, a)["servers"].([]any)[1].(M)["running"] != true {
		t.Fatal("enable should start the skill file service")
	}
	do(t, a, "stop", M{"id": skill})
	do(t, a, "global", M{"id": skill, "mode": "on"})
	if state(t, a)["servers"].([]any)[1].(M)["running"] != false {
		t.Fatal("duplicate enable revived a manually stopped skill")
	}
	ws := do(t, a, "add-workspace", M{"path": t.TempDir(), "name": "work"})["ids"].([]any)[0].(string)
	other := add("scoped")
	do(t, a, "override", M{"id": ws, "primary": other, "mode": "on"})
	if s := state(t, a)["servers"].([]any)[3].(M); s["running"] != true || s["global"] != false {
		t.Fatal("workspace activation")
	}
}
func TestPanelAddressSkillStartScope(t *testing.T) {
	a := boot(t, t.TempDir())
	skill := do(t, a, "add-skill", M{"name": "bound", "content": "demo"})["ids"].([]any)[0].(string)
	do(t, a, "stop", M{"id": skill})
	req := M{"action": "save-address", "revision": state(t, a)["revision"], "name": "address", "services": []string{skill}, "mode": "ask", "activate": true, "startSkills": []string{"demo"}}
	request(t, a.Panel+"/api/action", a.Key, req, 400)
	req["startSkills"] = []string{skill}
	result := request(t, a.Panel+"/api/action", a.Key, req, 200)
	if s := state(t, a)["servers"].([]any)[1].(M); s["running"] != true || s["global"] != false || s["auto"] != false {
		t.Fatal("address activation")
	}
	do(t, a, "stop", M{"id": skill})
	req["revision"] = state(t, a)["revision"]
	req["id"] = result["id"]
	request(t, a.Panel+"/api/action", a.Key, req, 400)
	delete(req, "startSkills")
	request(t, a.Panel+"/api/action", a.Key, req, 200)
	if state(t, a)["servers"].([]any)[1].(M)["running"] != false {
		t.Fatal("edit revived a stopped service")
	}
	do(t, a, "pause-address", M{"id": result["id"]})
	request(t, a.Panel+"/api/action", a.Key, M{"action": "resume-address", "id": result["id"], "revision": state(t, a)["revision"], "startSkills": []string{"demo"}}, 400)
	do(t, a, "resume-address", M{"id": result["id"]})
	if state(t, a)["servers"].([]any)[1].(M)["running"] != false {
		t.Fatal("unexpected auto-start")
	}
	do(t, a, "pause-address", M{"id": result["id"]})
	do(t, a, "resume-address", M{"id": result["id"], "startSkills": []string{skill}})
	if state(t, a)["servers"].([]any)[1].(M)["running"] != true {
		t.Fatal("confirmed skill start")
	}

}
func TestPanelDescriptionComments(t *testing.T) {
	for in, want := range map[string]string{`'C# 与 # 主题' # private`: "C# 与 # 主题", `"工具" # private`: "工具", `# private`: "", `数据 # private`: "数据", `>- # private` + "\n  多行\n  说明": "多行 说明"} {
		if got := skillDescription("---\nname: demo\ndescription: " + in + "\n---\nprivate"); got != want {
			t.Errorf("%q: got %q want %q", in, got, want)
		}
	}
}

func TestPanelLocalProbe(t *testing.T) {
	a := boot(t, t.TempDir())
	probe := func(n int) {
		got := do(t, a, "probe", M{"id": "demo"})
		if len(got) != 1 || got["count"] != float64(n) {
			t.Fatal("wrong tool count or extra data")
		}
	}
	probe(3)
	do(t, a, "tools", M{"id": "demo", "names": []string{"echo"}})
	probe(1)
	do(t, a, "tools", M{"id": "demo", "names": []string{}})
	probe(0)
	if len(state(t, a)["history"].([]any)) != 0 {
		t.Fatal("probe invoked a tool")
	}
	do(t, a, "stop", M{"id": "demo"})
	request(t, a.Panel+"/api/action", a.Key, M{"action": "probe", "id": "demo", "revision": state(t, a)["revision"]}, 400)
}
func TestPanelLiveAndClear(t *testing.T) {
	a := boot(t, t.TempDir())
	id, _ := workspaceID(t, a, "pending-panel")
	demo := do(t, a, "copy", M{"id": "demo"})
	auth := do(t, a, "copy", M{"id": id})
	call(t, demo["url"].(string), demo["token"].(string), "echo", M{"text": "private-value"})
	rev := state(t, a)["historyVersion"]
	ch := startCall(t, auth["url"].(string), auth["token"].(string), "request_shell", M{"command": "Write-Output 'private-command'"})
	pending := pendingID(t, a)
	s := state(t, a)
	rows := s["history"].([]any)
	if s["pending"].([]any)[0].(M)["sid"] != id {
		t.Error("missing service identity on pending review")
	}
	if len(rows) != 2 || asJSON(rows[0].(M)["argumentNames"]) != `["command"]` || asJSON(rows[1].(M)["argumentNames"]) != `["text"]` {
		t.Error("live and completed rows must expose declared names")
	}
	if len(rows) != 2 || rows[0].(M)["status"] != "运行中" || strings.Contains(asJSON(rows), "private-") {
		t.Fatal("missing or unsafe live row")
	}
	req := M{"action": "clear-calls", "id": id, "revision": s["revision"], "historyVersion": rev}
	request(t, a.Panel+"/api/action", a.Key, req, 409)
	req["historyVersion"] = s["historyVersion"]
	request(t, a.Panel+"/api/action", a.Key, req, 200)
	do(t, a, "reject", M{"id": pending})
	<-ch
	rows = state(t, a)["history"].([]any)
	if len(rows) != 1 || rows[0].(M)["sid"] != "demo" {
		t.Fatal("cleared wrong service or late row revived")
	}
}

func TestPanelArgumentPrivacy(t *testing.T) {
	a := boot(t, t.TempDir())
	auth := do(t, a, "copy", M{"id": "demo"})
	call(t, auth["url"].(string), auth["token"].(string), "echo", M{"text": "private-value", "private-name": "private-value"})
	row := state(t, a)["history"].([]any)[0].(M)
	if row["arguments"] != float64(2) || asJSON(row["argumentNames"]) != `["text"]` || strings.Contains(asJSON(row), "private-") {
		t.Error("history should show declared parameter names only, never values or unknown keys")
	}
}
