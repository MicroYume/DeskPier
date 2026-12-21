//go:build windows

// Package localfs provides the native, capability-scoped Windows workspace tools.
package localfs

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"golang.org/x/sys/windows"
)

const maxPath = 2048

var (
	errRoot = errors.New("请选择本机固定磁盘内独立、非私密的项目子目录。")
	errPath = errors.New("路径不可用。请使用工作区内未被忽略的普通文件或目录。")
)

func validComponent(name string) bool {
	if name == "" || !utf8.ValidString(name) || utf8.RuneCountInString(name) > 255 ||
		strings.HasSuffix(name, " ") || strings.HasSuffix(name, ".") ||
		strings.ContainsAny(name, `/\<>:"|?*`) {
		return false
	}
	for _, r := range name {
		if r <= 0x1f || r == 0x7f || r >= 0xd800 && r <= 0xdfff ||
			r >= 0x202a && r <= 0x202e || r >= 0x2066 && r <= 0x2069 {
			return false
		}
	}
	base, _, _ := strings.Cut(name, ".")
	base = strings.ToUpper(strings.TrimRight(base, " "))
	switch base {
	case "CON", "AUX", "PRN", "NUL", "CONIN$", "CONOUT$":
		return false
	}
	if strings.HasPrefix(base, "COM") || strings.HasPrefix(base, "LPT") {
		suffix := strings.TrimPrefix(strings.TrimPrefix(base, "COM"), "LPT")
		if len(suffix) == 1 && suffix[0] >= '0' && suffix[0] <= '9' {
			return false
		}
		if suffix == "¹" || suffix == "²" || suffix == "³" {
			return false
		}
	}
	return true
}

func absolute(value string) (string, error) {
	if value == "" || !utf8.ValidString(value) || utf8.RuneCountInString(value) > maxPath || len(value) < 3 ||
		value[1] != ':' || value[2] != '\\' && value[2] != '/' ||
		value[0] < 'A' || value[0] > 'Z' && value[0] < 'a' || value[0] > 'z' {
		return "", errRoot
	}
	volume := strings.ToUpper(value[:1]) + ":"
	rest := value[2:]
	for _, name := range strings.FieldsFunc(rest, func(r rune) bool { return r == '\\' || r == '/' }) {
		if !validComponent(name) {
			return "", errRoot
		}
	}
	clean := filepath.Clean(volume + `\` + rest)
	if windows.GetDriveType(windows.StringToUTF16Ptr(volume+`\`)) != windows.DRIVE_FIXED {
		return "", errRoot
	}
	return clean, nil
}

func within(path, parent string) bool {
	rel, err := filepath.Rel(parent, path)
	return err == nil && (rel == "." || rel != ".." && !strings.HasPrefix(rel, `..\`))
}

func canonicalRoot(clean string) (string, error) {
	volume := filepathVolume(clean)
	path := volume + `\`
	canonical := clean
	names := strings.Split(strings.TrimPrefix(clean, volume+`\`), `\`)
	for index, name := range names {
		path += name
		item, err := openTarget(path, false, true, true, false)
		if err != nil {
			return "", errRoot
		}
		if item == nil {
			break
		}
		if !item.directory() {
			item.close()
			return "", errRoot
		}
		if index == len(names)-1 {
			canonical = item.final
		}
		item.close()
		path += `\`
	}
	return canonical, nil
}

func privateRoot(clean string) bool {
	for _, name := range strings.Split(clean[len(filepath.VolumeName(clean))+1:], `\`) {
		lower := strings.ToLower(name)
		if private[lower] || strings.HasPrefix(lower, ".env") {
			return true
		}
	}
	return strings.EqualFold(filepath.Base(clean), "appdata")
}

var private = map[string]bool{
	".git": true, ".hg": true, ".svn": true, ".ssh": true, ".aws": true,
	".gnupg": true, ".azure": true, ".kube": true, ".codex": true,
	".gemini": true, ".config": true, ".claude": true, ".docker": true,
	".git-credentials": true, ".state": true, ".mcpignore": true,
	".npmrc": true, ".pypirc": true, ".netrc": true, ".venv": true,
	"node_modules": true, "__pycache__": true, "id_rsa": true, "id_ed25519": true,
	"servers.json": true, "servers.json.tmp": true, "credentials.json": true,
	"desktop.ini": true, "ntuser.dat": true,
}

// Validate returns a cleaned drive-absolute root which cannot intersect a forbidden tree.
func Validate(root string, forbidden []string) (string, error) {
	clean, err := absolute(root)
	if err != nil || len(clean) <= len(filepath.VolumeName(clean))+1 {
		return "", errRoot
	}
	if privateRoot(clean) {
		return "", errRoot
	}
	if home, e := os.UserHomeDir(); e == nil {
		if home, e = filepath.Abs(home); e == nil && within(home, clean) {
			return "", errRoot
		}
	}
	for _, key := range []string{"SystemRoot", "ProgramFiles", "ProgramFiles(x86)"} {
		if value := os.Getenv(key); value != "" {
			if value, e := filepath.Abs(value); e == nil && within(clean, value) {
				return "", errRoot
			}
		}
	}
	clean, err = canonicalRoot(clean)
	if err != nil {
		return "", err
	}
	for _, value := range forbidden {
		other, e := absolute(value)
		if e != nil {
			return "", errRoot
		}
		other, e = canonicalRoot(other)
		if e != nil {
			// An unresolved or reparse-containing forbidden tree is not safe to
			// approximate: its missing leaf could later appear inside the root.
			return "", errRoot
		}
		if within(clean, other) || within(other, clean) {
			return "", errRoot
		}
	}
	return clean, nil
}
