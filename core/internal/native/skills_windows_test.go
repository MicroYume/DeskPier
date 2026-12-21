//go:build windows

package native

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func skillData() map[string][]byte {
	return map[string][]byte{
		"SKILL.md":         []byte("---\nname: helper\ndescription: demo\n---\nprivate-guide"),
		"scripts/hello.py": []byte("import sys; print('sample:', sys.argv[1])"),
		"docs/sample.txt":  []byte("private-resource"),
	}
}
func TestSkillPackageContinuity(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	w, _ := workspaceID(t, a, "sample")
	files := skillData()
	id := do(t, a, "add-package", M{"files": files})["ids"].([]any)[0].(string)
	auth := do(t, a, "copy", M{"id": id})
	url, key := auth["url"].(string), auth["token"].(string)
	if !strings.Contains(asJSON(call(t, url, key, "list_skills", M{})), "scripts/hello.py") {
		t.Fatal("scripts not indexed")
	}
	args := M{"name": "helper", "path": "docs/sample.txt"}
	if !strings.Contains(asJSON(call(t, url, key, "read_skill_file", args)), "private-resource") {
		t.Fatal("missing resource")
	}
	args["path"] = "../outside"
	if call(t, url, key, "read_skill_file", args)["isError"] != true {
		t.Fatal("arbitrary read")
	}
	do(t, a, "tools", M{"id": w, "names": []string{"request_shell", "request_status", "run_skill_script"}})
	_, link := linkFor(t, a, w, w, id)
	_, other := linkFor(t, a, w, w)
	const run = "run_skill_script"
	params := M{"name": "helper", "script": "scripts/hello.py", "args": []string{" & 中文 "}}
	if call(t, other, "", run, params)["isError"] != true {
		t.Fatal("unbound skill")
	}
	ch := startCall(t, link, "", run, params)
	pendingID(t, a)
	do(t, a, "stop", M{"id": id})
	if v := <-ch; v != nil && v["isError"] != true {
		t.Fatal("not cancelled")
	}
	do(t, a, "start", M{"id": id})
	do(t, a, "mode", M{"id": w, "mode": "full"})
	t.Setenv("PATH", t.TempDir())
	do(t, a, "mode", M{"id": state(t, a)["addresses"].([]any)[0].(M)["id"], "mode": "full"})
	if v := call(t, link, "", run, params); v["isError"] != true || !strings.Contains(asJSON(v), "python.exe") {
		t.Fatal("missing interpreter did not give actionable error")
	}
	do(t, a, "tools", M{"id": w, "names": []string{run}})
	if strings.Contains(asJSON(rpc(t, do(t, a, "copy", M{"id": w})["url"].(string), do(t, a, "copy", M{"id": w})["token"].(string), "tools/list", M{})), run) {
		t.Fatal("script without terminal")
	}
	if strings.Contains(asJSON(state(t, a)), "private-resource") {
		t.Fatal("package in panel state")
	}
	a.Close()
	b := boot(t, dir)
	do(t, b, "start", M{"id": id})
	if !strings.Contains(asJSON(call(t, do(t, b, "copy", M{"id": id})["url"].(string), key, "read_skill", M{})), "private-guide") {
		t.Fatal("not durable")
	}
}
func TestLegacyPackAndHostilePaths(t *testing.T) {
	a := boot(t, t.TempDir())
	pack := skillData()
	fixture, _ := legacyFixture(t, t.TempDir())
	fixture["library"] = M{"skills": M{"helper": M{"name": "helper", "sealed": "pkg1p:" + wrapLegacy(t, asJSON(pack))}}}
	do(t, a, "legacy-import", M{"config": asJSON(fixture)})
	if !strings.Contains(asJSON(state(t, a)), "helper") {
		t.Fatal("missing migrated skill")
	}
	pack["../outside.py"] = []byte("bad")
	request(t, a.Panel+"/api/action", a.Key, M{"action": "add-package", "files": pack, "revision": state(t, a)["revision"]}, 400)
	if _, e := os.Stat(filepath.Join(a.options.Dir, "outside.py")); !os.IsNotExist(e) {
		t.Fatal("escaped")
	}
}
