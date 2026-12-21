//go:build windows

package skillpack_test

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf16"

	"deskpier.local/core/internal/skillpack"
	"golang.org/x/sys/windows"
)

func validFiles() map[string][]byte {
	return map[string][]byte{
		"SKILL.md":        []byte("---\nname: demo-skill\ndescription: 合成说明\n---\n# 指令\n仅处理虚构数据。\n"),
		"scripts/main.py": []byte("# 不执行\nprint('synthetic')\r\n"),
		"assets/logo.png": {0xff, 0x00, 0xd8, 0x80},
		"README":          []byte("read me\n"),
	}
}

func TestValidateAndText(t *testing.T) {
	files := validFiles()
	if err := skillpack.Validate(files); err != nil {
		t.Fatal(err)
	}
	for path, raw := range map[string][]byte{"SKILL.md": files["SKILL.md"], "scripts/main.py": files["scripts/main.py"], "README": files["README"]} {
		text, err := skillpack.Text(files, path)
		if err != nil || text != string(raw) {
			t.Fatalf("Text(%q) = %q, %v", path, text, err)
		}
	}
	for _, path := range []string{"assets/logo.png", "missing.txt", "../SKILL.md", ""} {
		if _, err := skillpack.Text(files, path); err == nil {
			t.Fatalf("Text accepted %q", path)
		} else if strings.Contains(err.Error(), "synthetic") || strings.Contains(err.Error(), path) && path != "" {
			t.Fatalf("Text leaked input: %q", err)
		}
	}
}

func TestValidateRejectsInvalidPackages(t *testing.T) {
	tooDeep := make([]string, 11)
	for i := range tooDeep {
		tooDeep[i] = "d"
	}
	tooDeep[10] = "x.txt"
	oversizedFile := bytes.Repeat([]byte{'x'}, 512*1024+1)
	oversizedDocument := append([]byte("---\nname: demo\ndescription: x\n---\n"), bytes.Repeat([]byte{'x'}, 48*1024)...)
	cases := []struct {
		name  string
		files map[string][]byte
	}{
		{"empty", nil},
		{"missing document", map[string][]byte{"a.txt": []byte("a")}},
		{"invalid document encoding", map[string][]byte{"SKILL.md": {0xff}}},
		{"oversized document", map[string][]byte{"SKILL.md": oversizedDocument}},
		{"escape", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "../x.txt": []byte("x")}},
		{"absolute", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "/x.txt": []byte("x")}},
		{"backslash", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], `scripts\main.py`: []byte("x")}},
		{"dot component", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "a/./x.txt": []byte("x")}},
		{"device", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "NUL.txt": []byte("x")}},
		{"hidden", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], ".env.txt": []byte("x")}},
		{"sensitive", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "config/credentials.json": []byte("x")}},
		{"unsupported", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "program.exe": []byte("x")}},
		{"invalid UTF-8 text", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "bad.txt": {0xff}}},
		{"NUL text", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "bad.txt": {'a', 0, 'b'}}},
		{"case collision", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "Readme": []byte("a"), "README": []byte("b")}},
		{"too deep", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], strings.Join(tooDeep, "/"): []byte("x")}},
		{"path too long", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], strings.Repeat("a", 197) + ".txt": []byte("x")}},
		{"file too large", map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "large.txt": oversizedFile}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if err := skillpack.Validate(tc.files); err == nil {
				t.Fatal("invalid package accepted")
			} else if strings.Contains(err.Error(), "synthetic") || strings.Contains(err.Error(), "0xff") {
				t.Fatalf("unsanitized error: %q", err)
			}
		})
	}

	packageTooLarge := map[string][]byte{"SKILL.md": validFiles()["SKILL.md"]}
	for i := 0; i < 5; i++ {
		packageTooLarge[fmt.Sprintf("%02d.txt", i)] = bytes.Repeat([]byte{'x'}, 450*1024)
	}
	if err := skillpack.Validate(packageTooLarge); err == nil {
		t.Fatal("oversized package accepted")
	}
	tooMany := map[string][]byte{"SKILL.md": validFiles()["SKILL.md"]}
	for i := 0; i < 128; i++ {
		tooMany[fmt.Sprintf("%03d.txt", i)] = nil
	}
	if err := skillpack.Validate(tooMany); err == nil {
		t.Fatal("129-file package accepted")
	}
}

func TestValidateAcceptsExactLimits(t *testing.T) {
	files := map[string][]byte{"SKILL.md": validFiles()["SKILL.md"], "large.txt": bytes.Repeat([]byte{'x'}, 512*1024)}
	for i := 0; i < 126; i++ {
		files[fmt.Sprintf("%03d.txt", i)] = nil
	}
	if len(files) != 128 {
		t.Fatal("bad test fixture")
	}
	if err := skillpack.Validate(files); err != nil {
		t.Fatalf("exact file/count limits rejected: %v", err)
	}
}

func TestMaterializeAndCleanup(t *testing.T) {
	parent := t.TempDir()
	files := validFiles()
	dir, cleanup, err := skillpack.Materialize(files, parent)
	if err != nil {
		t.Fatal(err)
	}
	if cleanup == nil || !filepath.IsAbs(dir) || filepath.Dir(dir) != filepath.Clean(parent) || !strings.HasPrefix(filepath.Base(dir), "deskpier-skill-") {
		t.Fatalf("unsafe snapshot location %q", dir)
	}
	for path, want := range files {
		raw, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(path)))
		if err != nil || !bytes.Equal(raw, want) {
			t.Fatalf("materialized %q: %v", path, err)
		}
	}
	other, otherCleanup, err := skillpack.Materialize(files, parent)
	if err != nil {
		t.Fatal(err)
	}
	if other == dir {
		t.Fatal("snapshot path was reused")
	}
	otherCleanup()
	cleanup()
	cleanup()
	if _, err := os.Lstat(dir); !os.IsNotExist(err) {
		t.Fatalf("snapshot remains: %v", err)
	}
	entries, err := os.ReadDir(parent)
	if err != nil || len(entries) != 0 {
		t.Fatalf("parent not cleaned: %#v, %v", entries, err)
	}
}

func TestMaterializeRejectsWithoutWriting(t *testing.T) {
	parent := t.TempDir()
	fileParent := filepath.Join(parent, "file")
	if err := os.WriteFile(fileParent, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, badParent := range []string{"relative", filepath.Join(parent, "missing"), fileParent} {
		if dir, cleanup, err := skillpack.Materialize(validFiles(), badParent); err == nil || dir != "" || cleanup != nil {
			t.Fatalf("accepted parent %q: %q, %v", badParent, dir, err)
		} else if strings.Contains(err.Error(), badParent) {
			t.Fatalf("parent leaked in error: %q", err)
		}
	}
	bad := validFiles()
	bad["../escape.txt"] = []byte("must not escape")
	if dir, cleanup, err := skillpack.Materialize(bad, parent); err == nil || dir != "" || cleanup != nil {
		t.Fatalf("invalid package materialized: %q, %v", dir, err)
	}
	entries, err := os.ReadDir(parent)
	if err != nil || len(entries) != 1 || entries[0].Name() != "file" {
		t.Fatalf("unexpected parent changes: %#v, %v", entries, err)
	}
}

func TestCleanupDoesNotFollowJunction(t *testing.T) {
	parent := t.TempDir()
	outside := t.TempDir()
	marker := filepath.Join(outside, "keep.txt")
	if err := os.WriteFile(marker, []byte("outside must survive"), 0o600); err != nil {
		t.Fatal(err)
	}
	dir, cleanup, err := skillpack.Materialize(validFiles(), parent)
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()
	links := filepath.Join(dir, "links")
	if err := os.Mkdir(links, 0o700); err != nil {
		t.Fatal(err)
	}
	junction := filepath.Join(links, "external")
	if err := os.Mkdir(junction, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := makeJunction(junction, outside); err != nil {
		t.Skipf("synthetic junction unavailable: %v", err)
	}
	raw, err := os.ReadFile(filepath.Join(junction, "keep.txt"))
	if err != nil || string(raw) != "outside must survive" {
		t.Fatalf("junction is not active: %q, %v", raw, err)
	}
	cleanup()
	if _, err := os.Lstat(dir); !os.IsNotExist(err) {
		t.Fatalf("snapshot remains after junction cleanup: %v", err)
	}
	raw, err = os.ReadFile(marker)
	if err != nil || string(raw) != "outside must survive" {
		t.Fatalf("cleanup followed junction: %q, %v", raw, err)
	}
}

func TestCleanupDoesNotDeleteReplacementRoot(t *testing.T) {
	parent := t.TempDir()
	dir, cleanup, err := skillpack.Materialize(validFiles(), parent)
	if err != nil {
		t.Fatal(err)
	}
	moved := dir + "-moved"
	if err := os.Rename(dir, moved); err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(moved)
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	keep := filepath.Join(dir, "keep.txt")
	if err := os.WriteFile(keep, []byte("unrelated replacement"), 0o600); err != nil {
		t.Fatal(err)
	}
	cleanup()
	if raw, err := os.ReadFile(keep); err != nil || string(raw) != "unrelated replacement" {
		t.Fatalf("replacement was deleted: %q, %v", raw, err)
	}
}

func makeJunction(link, target string) error {
	name, err := windows.UTF16PtrFromString(link)
	if err != nil {
		return err
	}
	handle, err := windows.CreateFile(name, windows.GENERIC_READ|windows.GENERIC_WRITE,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE,
		nil, windows.OPEN_EXISTING, windows.FILE_FLAG_BACKUP_SEMANTICS|windows.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if err != nil {
		return err
	}
	defer windows.CloseHandle(handle)
	substitute := utf16.Encode([]rune(`\??\` + target + "\x00"))
	printed := utf16.Encode([]rune(target + "\x00"))
	pathBytes := 2 * (len(substitute) + len(printed))
	buffer := make([]byte, 16+pathBytes)
	binary.LittleEndian.PutUint32(buffer[0:4], windows.IO_REPARSE_TAG_MOUNT_POINT)
	binary.LittleEndian.PutUint16(buffer[4:6], uint16(8+pathBytes))
	binary.LittleEndian.PutUint16(buffer[8:10], 0)
	binary.LittleEndian.PutUint16(buffer[10:12], uint16(2*(len(substitute)-1)))
	binary.LittleEndian.PutUint16(buffer[12:14], uint16(2*len(substitute)))
	binary.LittleEndian.PutUint16(buffer[14:16], uint16(2*(len(printed)-1)))
	at := 16
	for _, value := range append(substitute, printed...) {
		binary.LittleEndian.PutUint16(buffer[at:at+2], value)
		at += 2
	}
	var returned uint32
	return windows.DeviceIoControl(handle, windows.FSCTL_SET_REPARSE_POINT, &buffer[0], uint32(len(buffer)), nil, 0, &returned, nil)
}
