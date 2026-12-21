//go:build windows

package localfs

import (
	"errors"
	"regexp"
	"strings"
	"unicode/utf8"

	"golang.org/x/sys/windows"
)

type target struct {
	handle windows.Handle
	info   windows.ByHandleFileInformation
	final  string
}

func (t *target) close() {
	if t != nil && t.handle != 0 {
		windows.CloseHandle(t.handle)
		t.handle = 0
	}
}

func (t *target) directory() bool {
	return t.info.FileAttributes&windows.FILE_ATTRIBUTE_DIRECTORY != 0
}

func (t *target) size() int64 {
	return int64(t.info.FileSizeHigh)<<32 | int64(t.info.FileSizeLow)
}

func openTarget(path string, read, optional, ancestor, live bool) (*target, error) {
	access := uint32(windows.FILE_READ_ATTRIBUTES)
	if read {
		access = windows.GENERIC_READ
	}
	return openWithAccess(path, access, optional, ancestor, live)
}
func openWithAccess(path string, access uint32, optional, ancestor, live bool) (*target, error) {
	name, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return nil, errPath
	}
	share := uint32(windows.FILE_SHARE_READ)
	if live {
		share |= windows.FILE_SHARE_WRITE
	}
	handle, err := windows.CreateFile(name, access, share, nil, windows.OPEN_EXISTING,
		windows.FILE_FLAG_OPEN_REPARSE_POINT|windows.FILE_FLAG_BACKUP_SEMANTICS, 0)
	if err != nil {
		if optional && errors.Is(err, windows.ERROR_FILE_NOT_FOUND) {
			return nil, nil
		}
		return nil, errPath
	}
	item := &target{handle: handle}
	succeeded := false
	defer func() {
		if !succeeded {
			item.close()
		}
	}()
	if err = windows.GetFileInformationByHandle(handle, &item.info); err != nil {
		return nil, errPath
	}
	if item.info.FileAttributes&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0 ||
		!item.directory() && item.info.NumberOfLinks != 1 ||
		!ancestor && item.info.FileAttributes&(windows.FILE_ATTRIBUTE_HIDDEN|windows.FILE_ATTRIBUTE_SYSTEM) != 0 {
		return nil, errPath
	}
	buffer := make([]uint16, 32768)
	n, err := windows.GetFinalPathNameByHandle(handle, &buffer[0], uint32(len(buffer)), 0)
	final := windows.UTF16ToString(buffer[:min(int(n), len(buffer))])
	if err != nil || n == 0 || int(n) >= len(buffer) || !strings.EqualFold(final, `\\?\`+path) {
		return nil, errPath
	}
	item.final = strings.TrimPrefix(final, `\\?\`)
	succeeded = true
	return item, nil
}

type tree struct {
	root     string
	pins     []windows.Handle
	patterns []*regexp.Regexp
	rules    []string
}

func (t *tree) close() {
	for _, handle := range t.pins {
		windows.CloseHandle(handle)
	}
	t.pins = nil
}

func splitLines(text string) []string {
	var rows []string
	start := 0
	for i, r := range text {
		if r == '\n' && i > 0 && text[i-1] == '\r' {
			continue
		}
		width := 0
		switch r {
		case '\n', '\v', '\f', 0x1c, 0x1d, 0x1e, 0x85, 0x2028, 0x2029:
			width = utf8.RuneLen(r)
		case '\r':
			width = 1
		}
		if width != 0 {
			rows = append(rows, text[start:i])
			if r == '\r' && i+1 < len(text) && text[i+1] == '\n' {
				width++
			}
			start = i + width
		}
	}
	if start < len(text) {
		rows = append(rows, text[start:])
	}
	return rows
}

func compileGlob(rule string) (*regexp.Regexp, error) {
	var out strings.Builder
	out.WriteByte('^')
	for i := 0; i < len(rule); {
		switch rule[i] {
		case '*':
			out.WriteString(".*")
			i++
		case '?':
			out.WriteByte('.')
			i++
		case '[':
			end := i + 1
			if end < len(rule) && rule[end] == '!' {
				end++
			}
			if end < len(rule) && rule[end] == ']' {
				end++
			}
			for end < len(rule) && rule[end] != ']' {
				end++
			}
			if end >= len(rule) {
				return nil, errPath
			}
			class := rule[i+1 : end]
			if strings.HasPrefix(class, "!") {
				class = "^" + class[1:]
			}
			out.WriteByte('[')
			out.WriteString(class)
			out.WriteByte(']')
			i = end + 1
		default:
			r, size := utf8.DecodeRuneInString(rule[i:])
			out.WriteString(regexp.QuoteMeta(string(r)))
			i += size
		}
	}
	out.WriteByte('$')
	return regexp.Compile(out.String())
}

func loadRules(root string) ([]string, []*regexp.Regexp, error) {
	item, err := openTarget(root+`\.mcpignore`, true, true, true, false)
	if item == nil && err == nil {
		return nil, nil, nil
	}
	if err != nil {
		return nil, nil, errors.New("请检查根目录的 .mcpignore 文件。")
	}
	defer item.close()
	if item.directory() {
		return nil, nil, errors.New("请检查根目录的 .mcpignore 文件。")
	}
	raw, err := readHandle(item.handle, item.size(), 16384)
	if err != nil || !utf8.Valid(raw) {
		return nil, nil, errors.New("请检查根目录的 .mcpignore 文件。")
	}
	text := strings.TrimLeft(string(raw), "\ufeff")
	var rules []string
	var patterns []*regexp.Regexp
	for _, line := range splitLines(text) {
		rule := strings.Trim(strings.ToLower(strings.ReplaceAll(strings.TrimSpace(line), `\`, "/")), "/")
		if rule == "" || strings.HasPrefix(rule, "#") {
			continue
		}
		if len(rules) >= 128 || utf8.RuneCountInString(rule) > 256 || strings.HasPrefix(rule, "!") {
			return nil, nil, errors.New("请检查根目录的 .mcpignore 文件。")
		}
		pattern, e := compileGlob(rule)
		if e != nil {
			return nil, nil, errors.New("请检查根目录的 .mcpignore 文件。")
		}
		rules = append(rules, rule)
		patterns = append(patterns, pattern)
	}
	return rules, patterns, nil
}

// pinDirectory verifies each ancestor without reading any files in it.
func pinDirectory(root string) (*tree, error) {
	t := &tree{root: root}
	volume := filepathVolume(root)
	path := volume + `\`
	rest := strings.TrimPrefix(root, volume+`\`)
	for _, name := range strings.Split(rest, `\`) {
		path += name
		item, err := openTarget(path, false, false, true, false)
		if err != nil || !item.directory() {
			if item != nil {
				item.close()
			}
			t.close()
			return nil, errPath
		}
		t.pins = append(t.pins, item.handle)
		item.handle = 0 // the tree now owns it
		path += `\`
	}
	return t, nil
}

func openTree(root string) (*tree, error) {
	t, err := pinDirectory(root)
	if err != nil {
		return nil, err
	}
	rules, patterns, err := loadRules(root)
	if err != nil {
		t.close()
		return nil, err
	}
	t.rules, t.patterns = rules, patterns
	return t, nil
}

func filepathVolume(path string) string {
	if len(path) >= 2 && path[1] == ':' {
		return strings.ToUpper(path[:2])
	}
	return ""
}

func relativeParts(value string) ([]string, error) {
	if value == "." || value == "" {
		return []string{}, nil
	}
	if value == "" || !utf8.ValidString(value) || utf8.RuneCountInString(value) > maxPath {
		return nil, errPath
	}
	fields := strings.Split(strings.ReplaceAll(value, `\`, "/"), "/")
	if len(fields) > 48 {
		return nil, errPath
	}
	for _, name := range fields {
		if !validComponent(name) {
			return nil, errPath
		}
	}
	return fields, nil
}

func (t *tree) check(fields []string) error {
	name := strings.ToLower(fields[len(fields)-1])
	relative := strings.ToLower(strings.Join(fields, "/"))
	if private[name] || name == "appdata" || strings.HasPrefix(name, ".env") ||
		strings.HasPrefix(name, ".gateway-tmp-") || strings.HasPrefix(name, "id_ecdsa") ||
		strings.HasPrefix(name, "id_ed25519") || strings.HasPrefix(name, "id_rsa") {
		return errPath
	}
	for _, suffix := range []string{".key", ".pem", ".pfx", ".p12", ".kdbx"} {
		if strings.HasSuffix(name, suffix) {
			return errPath
		}
	}
	for i, rule := range t.rules {
		candidate := name
		if strings.Contains(rule, "/") {
			candidate = relative
		}
		if t.patterns[i].MatchString(candidate) {
			return errPath
		}
	}
	return nil
}

// locate validates and pins every required directory, returning a normalized slash path.
func (t *tree) locate(relative string, folder bool) (string, string, error) {
	fields, err := relativeParts(relative)
	if err != nil || len(fields) == 0 && !folder {
		return "", "", errPath
	}
	path := t.root
	for i, name := range fields {
		if err := t.check(fields[:i+1]); err != nil {
			return "", "", err
		}
		path += `\` + name
		if folder || i+1 < len(fields) {
			item, err := openTarget(path, false, false, false, false)
			if err != nil || !item.directory() {
				if item != nil {
					item.close()
				}
				return "", "", errPath
			}
			t.pins = append(t.pins, item.handle)
			item.handle = 0
		}
	}
	return path, strings.Join(fields, "/"), nil
}
