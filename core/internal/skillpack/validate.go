//go:build windows

// Package skillpack validates and materializes bounded, in-memory Skill snapshots.
package skillpack

import (
	"bytes"
	"errors"
	"path"
	"strconv"
	"strings"
	"unicode/utf8"
)

const (
	fileLimit     = 512 * 1024
	packageLimit  = 2 * 1024 * 1024
	fileCount     = 128
	documentLimit = 48 * 1024
)

var (
	errPackage = errors.New("Skill 包无效，请检查文件、路径、类型和大小。")
	errText    = errors.New("仅支持读取包内指定的 UTF-8 文本文件。")
)

var textExtensions = makeExtensionSet("py pyi md markdown txt json jsonl yaml yml toml ini csv tsv xml html css js mjs ts tsx jsx sh ps1 bat cmd sql j2 jinja jinja2 svg rst tex lua rs go rb java c cpp h hpp vue example jinja-template template tmpl conf cfg properties lock")
var binaryExtensions = makeExtensionSet("png jpeg jpg gif webp ico woff woff2 ttf otf")

var skippedNames = makeNameSet(`.git .hg .svn .ssh .aws .gnupg .azure .kube .codex .gemini .config .claude .docker .git-credentials .state .mcpignore .npmrc .pypirc .netrc .venv node_modules __pycache__ id_rsa id_ed25519 servers.json servers.json.tmp credentials.json desktop.ini ntuser.dat venv env dist build target vendor secrets credentials secrets.json secrets.yaml secrets.yml auth.json token.json tokens.json config.local.json service-account.json credentials.yaml credentials.yml secrets.toml credentials.toml secrets.ini credentials.ini access_token.json`)

func makeExtensionSet(value string) map[string]bool {
	return makeNameSet(value)
}

func makeNameSet(value string) map[string]bool {
	result := map[string]bool{}
	for _, name := range strings.Fields(value) {
		result[name] = true
	}
	return result
}

func validComponent(name string) bool {
	if name == "" || !utf8.ValidString(name) || utf8.RuneCountInString(name) > 255 ||
		strings.HasSuffix(name, " ") || strings.HasSuffix(name, ".") ||
		strings.ContainsAny(name, `/\<>:"|?*`) {
		return false
	}
	for _, r := range name {
		if r <= 0x1f || r == 0x7f || r >= 0xd800 && r <= 0xdfff ||
			r >= 0x202a && r <= 0x202e || r >= 0x2066 && r <= 0x2069 || !strconv.IsPrint(r) {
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
		if len(suffix) == 1 && suffix[0] >= '0' && suffix[0] <= '9' || suffix == "¹" || suffix == "²" || suffix == "³" {
			return false
		}
	}
	return true
}

// AllowedName filters individual components before discovery descends into them.
func AllowedName(name string) bool {
	return validComponent(name) && !strings.HasPrefix(name, ".") && !skippedNames[strings.ToLower(name)]
}

func extension(name string) string {
	return strings.ToLower(strings.TrimPrefix(path.Ext(name), "."))
}

// Supported reports whether a regular file has a supported name or extension.
func Supported(name string) bool {
	ext := extension(name)
	if textExtensions[ext] || binaryExtensions[ext] {
		return true
	}
	switch strings.ToLower(path.Base(name)) {
	case "license", "readme", "notice", "makefile", "dockerfile":
		return true
	}
	return false
}

// Validate checks the complete in-memory package without parsing or granting
// frontmatter metadata. The caller remains responsible for the Skill name.
func Validate(files map[string][]byte) error {
	if len(files) == 0 || len(files) > fileCount {
		return errPackage
	}
	seen := map[string]bool{}
	total := 0
	for name, raw := range files {
		if !utf8.ValidString(name) || utf8.RuneCountInString(name) > 200 || len(raw) > fileLimit || len(raw) > packageLimit-total {
			return errPackage
		}
		parts := strings.Split(name, "/")
		if len(parts) > 10 {
			return errPackage
		}
		for _, part := range parts {
			if !AllowedName(part) {
				return errPackage
			}
		}
		folded := strings.ToLower(name)
		if seen[folded] || !Supported(name) {
			return errPackage
		}
		seen[folded] = true
		total += len(raw)
		if !binaryExtensions[extension(name)] && (!utf8.Valid(raw) || bytes.IndexByte(raw, 0) >= 0) {
			return errPackage
		}
	}
	document, ok := files["SKILL.md"]
	if !ok || len(document) > documentLimit || !utf8.Valid(document) || bytes.IndexByte(document, 0) >= 0 {
		return errPackage
	}
	return nil
}

// Text returns one exact text member. Binary members and unknown paths are denied.
func Text(files map[string][]byte, name string) (string, error) {
	if err := Validate(files); err != nil {
		return "", errText
	}
	raw, ok := files[name]
	if !ok || binaryExtensions[extension(name)] {
		return "", errText
	}
	return string(raw), nil
}
