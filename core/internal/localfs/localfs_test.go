//go:build windows

package localfs_test

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"deskpier.local/core/internal/localfs"
	"golang.org/x/sys/windows"
)

func callObject(t *testing.T, root, name string, args map[string]any) map[string]any {
	t.Helper()
	value, err := localfs.Call(context.Background(), root, []string{filepath.Join(t.TempDir(), "forbidden")}, name, args)
	if err != nil {
		t.Fatalf("%s: %v", name, err)
	}
	object, ok := value.(map[string]any)
	if !ok {
		t.Fatalf("%s returned %T", name, value)
	}
	if _, err := json.Marshal(object); err != nil {
		t.Fatal(err)
	}
	return object
}

func TestCreateWriteReadAndListWorkflow(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	created := callObject(t, root, "create_directory", map[string]any{"path": "docs"})
	if created["status"] != "created" || created["path"] != "docs" {
		t.Fatalf("create result: %#v", created)
	}
	content := "第一行\r\n🙂 safe & text\n"
	written := callObject(t, root, "write_file", map[string]any{"path": `docs\说明.txt`, "content": content})
	if written["status"] != "written" || written["path"] != "docs/说明.txt" || written["bytes"] != len([]byte(content)) {
		t.Fatalf("write result: %#v", written)
	}
	callObject(t, root, "write_file", map[string]any{"path": "root.txt", "content": "root"})
	read := callObject(t, root, "read_file", map[string]any{"path": "docs/说明.txt"})
	if read["text"] != content {
		t.Fatalf("read text: %#v", read)
	}
	listed := callObject(t, root, "list_files", nil)
	items, ok := listed["items"].([]map[string]any)
	if !ok || len(items) != 2 || listed["truncated"] != false {
		t.Fatalf("list result: %#v", listed)
	}
	if items[0]["path"] != "docs" || items[0]["type"] != "directory" || items[1]["path"] != "root.txt" || items[1]["bytes"] != int64(4) {
		t.Fatalf("wrong directory items: %#v", items)
	}
}

func TestSearchAndFindHonorIgnoreRules(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	callObject(t, root, "create_directory", map[string]any{"path": "docs"})
	callObject(t, root, "write_file", map[string]any{"path": "docs/a.txt", "content": "one\r\n错AbC🙂\rthree\n"})
	callObject(t, root, "write_file", map[string]any{"path": "docs/b.log", "content": "boot\nERROR old\n"})
	callObject(t, root, "write_file", map[string]any{"path": "go.mod", "content": "module example.test/synthetic\n"})
	for name, data := range map[string]string{
		".mcpignore":    "# synthetic\nignored.txt\nprivate/*.txt\n",
		"ignored.txt":   "错abc must not be returned",
		"private/c.txt": "错abc must not be returned",
		".git/config":   "错abc must not be returned",
	} {
		full := filepath.Join(root, filepath.FromSlash(name))
		if err := os.MkdirAll(filepath.Dir(full), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(data), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	docs := callObject(t, root, "list_files", map[string]any{"path": "docs"})
	if len(docs["items"].([]map[string]any)) != 2 {
		t.Fatalf("docs are not visible: %#v", docs)
	}
	for _, query := range []string{"错AbC", "错abc"} {
		found := callObject(t, root, "search_text", map[string]any{"query": query})
		items := found["items"].([]map[string]any)
		if len(items) != 1 || items[0]["path"] != "docs/a.txt" || items[0]["line"] != 2 || items[0]["text"] != "错AbC🙂" || found["truncated"] != false {
			t.Fatalf("search %q result: %#v", query, found)
		}
	}
	projects := callObject(t, root, "find_files", map[string]any{"kind": "project"})
	projectItems := projects["items"].([]map[string]any)
	if len(projectItems) != 1 || projectItems[0]["path"] != "go.mod" || projectItems[0]["project_root"] != "." {
		t.Fatalf("project discovery: %#v", projects)
	}
	logs := callObject(t, root, "find_files", map[string]any{"kind": "log", "limit": float64(1)})
	logItems := logs["items"].([]map[string]any)
	if len(logItems) != 1 || logItems[0]["path"] != "docs/b.log" || logItems[0]["modified"].(float64) <= 0 || logs["scanned"].(int) < 1 {
		t.Fatalf("log discovery: %#v", logs)
	}
	for _, path := range []string{"ignored.txt", "private/c.txt", ".git/config", ".mcpignore"} {
		if _, err := localfs.Call(context.Background(), root, nil, "read_file", map[string]any{"path": path}); err == nil {
			t.Fatalf("read ignored path %q", path)
		}
	}
}

func TestSensitivePathsHardLinksAndReparsePoints(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"../outside.txt", `C:/outside.txt`, ".env", ".git/config", "secret.pem", "NUL.txt", "folder/../escape.txt", ".gateway-tmp-copy"} {
		if _, err := localfs.Call(context.Background(), root, nil, "write_file", map[string]any{"path": path, "content": "must not escape"}); err == nil {
			t.Fatalf("unsafe write accepted %q", path)
		}
	}
	callObject(t, root, "write_file", map[string]any{"path": "ordinary.txt", "content": "original"})
	if err := os.Link(filepath.Join(root, "ordinary.txt"), filepath.Join(root, "hardlink.txt")); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"ordinary.txt", "hardlink.txt"} {
		if _, err := localfs.Call(context.Background(), root, nil, "read_file", map[string]any{"path": path}); err == nil {
			t.Fatalf("hard link accepted %q", path)
		}
	}
	t.Run("reparse", func(t *testing.T) {
		outside := filepath.Join(t.TempDir(), "secret.txt")
		if err := os.WriteFile(outside, []byte("outside-secret"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Symlink(outside, filepath.Join(root, "link.txt")); err != nil {
			t.Skipf("synthetic symlink unavailable: %v", err)
		}
		if _, err := localfs.Call(context.Background(), root, nil, "read_file", map[string]any{"path": "link.txt"}); err == nil {
			t.Fatal("reparse point was followed")
		}
		alias := filepath.Join(filepath.Dir(root), "workspace-alias")
		if err := os.Symlink(root, alias); err != nil {
			t.Skipf("synthetic directory symlink unavailable: %v", err)
		}
		if _, err := localfs.Validate(alias, nil); err == nil {
			t.Fatal("Validate accepted a reparse root")
		}
		if _, err := localfs.Validate(root, []string{filepath.Join(alias, "future")}); err == nil {
			t.Fatal("Validate accepted a forbidden alias to a future child")
		}
	})
}

func TestReadLogSearchAndOlderPage(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	raw := "\ufefffirst\r\nError old\n\n错误ERROR" + strings.Repeat("过", 6000) + "error\r\nend\n"
	callObject(t, root, "write_file", map[string]any{"path": "big.log", "content": raw})
	page := callObject(t, root, "read_log", map[string]any{"path": "big.log", "query": "eRRoR", "context": 1})
	wantLines := []string{"", "错误ERROR" + strings.Repeat("过", 4089), "end"}
	if !reflect.DeepEqual(page["lines"], wantLines) || page["match_index"] != 1 || page["next_before"] != int64(strings.Index(raw, "错误")) ||
		page["bytes"] != int64(len([]byte(raw))) || page["scanned_bytes"] != int64(len([]byte(raw))) || page["clipped"] != true || page["view"] != "disk" {
		t.Fatalf("latest log page: %#v", page)
	}
	older := callObject(t, root, "read_log", map[string]any{"path": "big.log", "query": "eRRoR", "context": 1, "before": page["next_before"]})
	if !reflect.DeepEqual(older["lines"], []string{"first", "Error old", ""}) || older["match_index"] != 1 || older["next_before"] != int64(len("\ufefffirst\r\n")) {
		t.Fatalf("older log page: %#v", older)
	}
	if err := os.WriteFile(filepath.Join(root, "bad.log"), []byte{0xff}, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := localfs.Call(context.Background(), root, nil, "read_log", map[string]any{"path": "bad.log"}); err == nil || strings.Contains(err.Error(), root) {
		t.Fatalf("invalid UTF-8 error: %v", err)
	}
}

func TestUnicodeSimpleFold(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	callObject(t, root, "write_file", map[string]any{"path": "unicode.log", "content": "S\nK\n"})
	found := callObject(t, root, "search_text", map[string]any{"query": "ſ"})
	items := found["items"].([]map[string]any)
	if len(items) != 1 || items[0]["line"] != 1 {
		t.Fatalf("simple-fold search: %#v", found)
	}
	page := callObject(t, root, "read_log", map[string]any{"path": "unicode.log", "query": "ſ", "context": 0})
	if !reflect.DeepEqual(page["lines"], []string{"S"}) || page["match_index"] != 0 {
		t.Fatalf("simple-fold log search: %#v", page)
	}
}

func TestWriteFailurePreservesTargetAndRemovesTemporaryFile(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	callObject(t, root, "write_file", map[string]any{"path": "locked.txt", "content": "original"})
	full := filepath.Join(root, "locked.txt")
	name, err := windows.UTF16PtrFromString(full)
	if err != nil {
		t.Fatal(err)
	}
	handle, err := windows.CreateFile(name, windows.GENERIC_READ, windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE, nil, windows.OPEN_EXISTING, windows.FILE_ATTRIBUTE_NORMAL, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer windows.CloseHandle(handle)
	if _, err := localfs.Call(context.Background(), root, nil, "write_file", map[string]any{"path": "locked.txt", "content": "replacement"}); err == nil || strings.Contains(err.Error(), root) {
		t.Fatalf("locked replacement error: %v", err)
	}
	raw, err := os.ReadFile(full)
	if err != nil || string(raw) != "original" {
		t.Fatalf("original changed: %q, %v", raw, err)
	}
	leftovers, err := filepath.Glob(filepath.Join(root, ".gateway-tmp-*"))
	if err != nil || len(leftovers) != 0 {
		t.Fatalf("temporary files remain: %#v, %v", leftovers, err)
	}
}

func TestBoundedResultsAndTextValidation(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	callObject(t, root, "write_file", map[string]any{"path": "hits.txt", "content": strings.Repeat("hit\n", 101)})
	found := callObject(t, root, "search_text", map[string]any{"query": "HIT"})
	if len(found["items"].([]map[string]any)) != 100 || found["truncated"] != true {
		t.Fatalf("hit limit: %#v", found)
	}
	big := filepath.Join(root, "big")
	if err := os.Mkdir(big, 0o700); err != nil {
		t.Fatal(err)
	}
	payload := bytes.Repeat([]byte{'x'}, 256*1024)
	for index := 0; index < 33; index++ {
		if err := os.WriteFile(filepath.Join(big, fmt.Sprintf("%02d.txt", index)), payload, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	found = callObject(t, root, "search_text", map[string]any{"path": "big", "query": "missing"})
	if len(found["items"].([]map[string]any)) != 0 || found["truncated"] != true {
		t.Fatalf("search byte budget: %#v", found)
	}
	many := filepath.Join(root, "many")
	if err := os.Mkdir(many, 0o700); err != nil {
		t.Fatal(err)
	}
	for index := 0; index < 2001; index++ {
		if err := os.WriteFile(filepath.Join(many, fmt.Sprintf("%04d.txt", index)), nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	listed := callObject(t, root, "list_files", map[string]any{"path": "many"})
	if len(listed["items"].([]map[string]any)) != 200 || listed["truncated"] != true {
		t.Fatalf("list result budget: items=%d truncated=%v", len(listed["items"].([]map[string]any)), listed["truncated"])
	}
	discovered := callObject(t, root, "find_files", map[string]any{"path": "many", "query": "no-match", "limit": 100})
	if discovered["scanned"] != 2000 || discovered["truncated"] != true || len(discovered["items"].([]map[string]any)) != 0 {
		t.Fatalf("discovery scan budget: %#v", discovered)
	}
	for name, raw := range map[string][]byte{"invalid.txt": {0xff}, "nul.txt": {'a', 0, 'b'}, "large.txt": bytes.Repeat([]byte{'x'}, 256*1024+1)} {
		if err := os.WriteFile(filepath.Join(root, name), raw, 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := localfs.Call(context.Background(), root, nil, "read_file", map[string]any{"path": name}); err == nil {
			t.Fatalf("accepted invalid text %q", name)
		}
	}
	if _, err := localfs.Call(context.Background(), root, nil, "write_file", map[string]any{"path": "nul-write.txt", "content": "a\x00b"}); err == nil {
		t.Fatal("accepted NUL write")
	}
}

func TestReadLogTailPaging(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	callObject(t, root, "write_file", map[string]any{"path": "tail.log", "content": "zero\none\ntwo\nthree\n"})
	latest := callObject(t, root, "read_log", map[string]any{"path": "tail.log", "lines": 2})
	if !reflect.DeepEqual(latest["lines"], []string{"two", "three"}) || latest["next_before"] != int64(9) || latest["match_index"] != nil {
		t.Fatalf("latest tail: %#v", latest)
	}
	older := callObject(t, root, "read_log", map[string]any{"path": "tail.log", "lines": 2, "before": latest["next_before"]})
	if !reflect.DeepEqual(older["lines"], []string{"zero", "one"}) || older["next_before"] != nil {
		t.Fatalf("older tail: %#v", older)
	}
	hit := callObject(t, root, "read_log", map[string]any{"path": "tail.log", "query": "ONE", "context": 1})
	if !reflect.DeepEqual(hit["lines"], []string{"zero", "one", "two"}) || hit["match_index"] != 1 || hit["next_before"] != int64(5) {
		t.Fatalf("tail query: %#v", hit)
	}
}

func TestStrictArgumentsAndCancellation(t *testing.T) {
	root := filepath.Join(t.TempDir(), "workspace")
	if err := os.Mkdir(root, 0o700); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name string
		args map[string]any
	}{
		{"read_file", nil},
		{"read_file", map[string]any{"path": "a", "extra": true}},
		{"read_file", map[string]any{"path": 1}},
		{"search_text", map[string]any{"query": ""}},
		{"find_files", map[string]any{"kind": "other"}},
		{"find_files", map[string]any{"limit": 1.5}},
		{"read_log", map[string]any{"path": "a.log", "query": "x", "lines": 2}},
		{"read_log", map[string]any{"path": "a.log", "context": 2}},
		{"read_log", map[string]any{"path": "a.log", "query": "two\nlines"}},
		{"write_file", map[string]any{"path": "a", "content": strings.Repeat("x", 256*1024+1)}},
		{"write_file", map[string]any{"path": "bad.txt", "content": "x", "extra": true}},
	} {
		if _, err := localfs.Call(context.Background(), root, nil, tc.name, tc.args); err == nil {
			t.Fatalf("accepted %s %#v", tc.name, tc.args)
		} else if strings.Contains(err.Error(), root) || strings.Contains(err.Error(), "permission denied") {
			t.Fatalf("leaked OS detail: %q", err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := localfs.Call(ctx, root, nil, "write_file", map[string]any{"path": "never.txt", "content": "never"}); err == nil {
		t.Fatal("canceled write executed")
	}
	if _, err := os.Stat(filepath.Join(root, "never.txt")); !os.IsNotExist(err) {
		t.Fatal("canceled write created a file")
	}
}

func TestToolsAndUnknownCall(t *testing.T) {
	tools := localfs.Tools()
	want := []string{"list_files", "read_file", "search_text", "find_files", "read_log", "write_file", "create_directory"}
	if len(tools) != len(want) {
		t.Fatalf("got %d tools", len(tools))
	}
	for i, name := range want {
		tool := tools[i]
		if tool["name"] != name || tool["description"] == "" {
			t.Fatalf("bad tool %d: %#v", i, tool)
		}
		schema, ok := tool["inputSchema"].(map[string]any)
		if !ok || schema["type"] != "object" || schema["additionalProperties"] != false {
			t.Fatalf("bad schema for %s", name)
		}
		annotations, ok := tool["annotations"].(map[string]any)
		if !ok || annotations["openWorldHint"] != false || annotations["readOnlyHint"] != (i < 5) {
			t.Fatalf("bad annotations for %s", name)
		}
		if _, err := json.Marshal(tool); err != nil {
			t.Fatal(err)
		}
	}
	root := filepath.Join(t.TempDir(), "workspace")
	if _, err := localfs.Call(context.Background(), root, nil, "shell", nil); err == nil || !strings.Contains(err.Error(), "未知") {
		t.Fatalf("unknown tool error: %v", err)
	}
}

func TestValidateCanonicalAndForbiddenOverlap(t *testing.T) {
	root := filepath.Join(t.TempDir(), "工作区")
	forbidden := filepath.Join(t.TempDir(), "网关数据")
	got, err := localfs.Validate(root, []string{forbidden})
	if err != nil {
		t.Fatal(err)
	}
	if got != filepath.Clean(root) || !filepath.IsAbs(got) {
		t.Fatalf("not a canonical absolute path: %q", got)
	}
	for _, bad := range []string{
		"relative\\workspace",
		filepath.VolumeName(root) + `\`,
		filepath.Join(root, ".git"),
	} {
		if _, err := localfs.Validate(bad, []string{forbidden}); err == nil {
			t.Fatalf("accepted unsafe root %q", bad)
		} else if !strings.Contains(err.Error(), "请") {
			t.Fatalf("unsanitized error: %q", err)
		}
	}
	for _, other := range []string{root, strings.ToUpper(root), filepath.Dir(root), filepath.Join(root, "child")} {
		if _, err := localfs.Validate(root, []string{other}); err == nil {
			t.Fatalf("accepted intersecting forbidden path %q", other)
		}
	}
}
