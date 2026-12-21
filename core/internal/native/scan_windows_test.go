//go:build windows

package native

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func fakeSkill(t *testing.T, path, name string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(path, "lib"), 0700); err != nil {
		t.Fatal(err)
	}
	for rel, text := range map[string]string{"SKILL.md": "---\nname: " + name + "\ndescription: 导入样例\n---\nprivate body", "lib/tool.py": "print('private script')", "guide.md": "private notes", "art.png": "\x00\x01", ".env": "not included", "credentials.json": "not included"} {
		if e := os.WriteFile(filepath.Join(path, rel), []byte(text), 0600); e != nil {
			t.Fatal(e)
		}
	}
}

func TestSkillScanBatch(t *testing.T) {
	base, data := t.TempDir(), t.TempDir()
	a := boot(t, data)
	first := filepath.Join(base, "甲")
	fakeSkill(t, first, "sample-a")
	fakeSkill(t, filepath.Join(base, "乙"), "sample-b")
	scan := func() M { return do(t, a, "scan-local", M{"path": base}) }
	read := func(reply M) M {
		items := reply["items"].([]any)
		if len(items) != 2 || strings.Contains(asJSON(reply), "private") || strings.Contains(asJSON(reply), "credentials") || strings.Contains(asJSON(reply), filepath.Base(base)+`\\`) {
			t.Fatal("unexpected preview")
		}
		var ids []string
		for _, item := range items {
			row := item.(M)
			ids = append(ids, row["id"].(string))
			if len(row["files"].([]any)) != 2 || row["scripts"].([]any)[0] != "lib/tool.py" {
				t.Fatal("manifest")
			}
		}
		return M{"action": "import-local", "ticket": reply["ticket"], "ids": ids, "revision": state(t, a)["revision"]}
	}
	req := read(scan())
	if e := os.WriteFile(filepath.Join(first, "lib", "tool.py"), []byte("changed"), 0600); e != nil {
		t.Fatal(e)
	}
	request(t, a.Panel+"/api/action", a.Key, req, 409)
	if len(state(t, a)["servers"].([]any)) != 1 {
		t.Fatal("partial import")
	}
	req = read(scan())
	client := request(t, a.Panel+"/api/session", a.ticket(), M{}, 200)["key"].(string)
	request(t, a.Panel+"/api/action", client, req, 409)
	request(t, a.Panel+"/api/action", a.Key, req, 200)
	request(t, a.Panel+"/api/action", a.Key, req, 409)
	snap := state(t, a)
	if len(snap["servers"].([]any)) != 3 || strings.Contains(asJSON(snap), "private") {
		t.Fatal("import")
	}
	for _, s := range snap["servers"].([]any)[1:] {
		if s.(M)["running"] != false || s.(M)["global"] != false {
			t.Fatal("auto-exposed")
		}
	}
	for _, s := range scan()["items"].([]any) {
		if s.(M)["installed"] != true {
			t.Fatal("duplicate not marked")
		}
	}
	a.Close()
	c, err := load(a.path)
	if err != nil || len(c.Servers) != 3 {
		t.Fatal("restart")
	}
	for _, s := range c.Servers[1:] {
		if len(s.Files) != 4 || string(s.Files["art.png"]) != "\x00\x01" {
			t.Fatal("bad file set")
		}
	}
}

func TestSkillScanRootsAndIsolation(t *testing.T) {
	home := t.TempDir()
	for _, n := range []string{"USERPROFILE", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME"} {
		t.Setenv(n, home)
	}
	root := filepath.Join(home, ".agents", "skills")
	dir := filepath.Join(root, "one")
	fakeSkill(t, dir, "sample")
	fakeSkill(t, filepath.Join(root, ".hidden"), "ignore")
	bad := filepath.Join(root, "links")
	fakeSkill(t, bad, "unsafe")
	if e := os.Link(filepath.Join(bad, "guide.md"), filepath.Join(home, "outside.md")); e != nil {
		t.Fatal(e)
	}
	a := boot(t, t.TempDir())
	for _, query := range []M{{}, {"path": dir}, {"path": root}} {
		items := do(t, a, "scan-local", query)["items"].([]any)
		if len(items) != 1 || items[0].(M)["name"] != "sample" {
			t.Fatal("unexpected sources", len(items))
		}
	}
	for _, p := range []string{`.`, `\\example.invalid\share`, a.options.Dir, dir + `\..`} {
		request(t, a.Panel+"/api/action", a.Key, M{"action": "scan-local", "path": p, "revision": state(t, a)["revision"]}, 400)
	}
	result := do(t, a, "scan-local", M{"path": root})
	do(t, a, "add-skill", M{"name": "another", "content": "other"})
	request(t, a.Panel+"/api/action", a.Key, M{"action": "import-local", "ticket": result["ticket"], "ids": []any{result["items"].([]any)[0].(M)["id"]}, "revision": state(t, a)["revision"]}, 409)
}
