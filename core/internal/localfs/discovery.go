//go:build windows

package localfs

import (
	"context"
	"os"
	"sort"
	"strings"
	"unicode"

	"golang.org/x/sys/windows"
)

var projectNames = map[string]bool{
	"build.gradle": true, "build.gradle.kts": true, "cargo.toml": true,
	"cmakelists.txt": true, "composer.json": true, "gemfile": true,
	"go.mod": true, "go.work": true, "makefile": true, "mix.exs": true,
	"package.json": true, "package.swift": true, "pipfile": true,
	"pom.xml": true, "pubspec.yaml": true, "pyproject.toml": true,
	"requirements.txt": true, "setup.cfg": true, "setup.py": true,
}

func isLogName(name string) bool {
	lower := strings.ToLower(name)
	at := strings.LastIndex(lower, ".log")
	if at < 0 {
		return false
	}
	suffix := lower[at+4:]
	if suffix == "" {
		return true
	}
	if suffix[0] != '.' || len(suffix) == 1 {
		return false
	}
	for _, r := range suffix[1:] {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

func foldRune(r rune) rune {
	// Use one canonical member of the complete simple-fold cycle. Mixing a
	// lowercase-only ASCII rule with cycle minima makes even ASCII disagree.
	best := r
	for next := unicode.SimpleFold(r); next != r; next = unicode.SimpleFold(next) {
		if next < best {
			best = next
		}
	}
	return best
}

func foldRunes(text string) []rune {
	folded := []rune{}
	for _, r := range text {
		folded = append(folded, foldRune(r))
	}
	return folded
}

type foldedQuery struct {
	runes  []rune
	prefix []int
}

func newFoldQuery(text string) foldedQuery {
	q := foldedQuery{runes: foldRunes(text)}
	q.prefix = make([]int, len(q.runes))
	for i, j := 1, 0; i < len(q.runes); i++ {
		for j > 0 && q.runes[i] != q.runes[j] {
			j = q.prefix[j-1]
		}
		if q.runes[i] == q.runes[j] {
			j++
		}
		q.prefix[i] = j
	}
	return q
}

func (q foldedQuery) match(text string) int {
	if len(q.runes) == 0 {
		return 0
	}
	line := foldRunes(text)
	for i, j := 0, 0; i < len(line); i++ {
		for j > 0 && line[i] != q.runes[j] {
			j = q.prefix[j-1]
		}
		if line[i] == q.runes[j] {
			j++
		}
		if j == len(q.runes) {
			return i + 1 - j
		}
	}
	return -1
}

func (t *tree) releasePins(mark int) {
	for _, handle := range t.pins[mark:] {
		windowsClose(handle)
	}
	t.pins = t.pins[:mark]
}

// Indirection keeps discovery.go's cleanup independently testable through Call.
func windowsClose(handle windows.Handle) {
	windows.CloseHandle(handle)
}

type visitFunc func(full, relative string, data map[string]any) (bool, error)

func walkTree(ctx context.Context, t *tree, base, relative string, visit visitFunc) (int, bool, error) {
	scanned := 0
	truncated := false
	stopped := false
	var walk func(string, string) error
	walk = func(path, parent string) error {
		if stopped {
			return nil
		}
		mark := len(t.pins)
		defer t.releasePins(mark)
		full, normalized, err := t.locate(parent, true)
		if err != nil {
			truncated = true
			return nil
		}
		entries, err := os.ReadDir(full)
		if err != nil {
			truncated = true
			return nil
		}
		for _, entry := range entries {
			if stopped {
				break
			}
			if scanned >= 2000 {
				truncated, stopped = true, true
				break
			}
			scanned++
			if err := checkContext(ctx); err != nil {
				return err
			}
			rel := joinRelative(normalized, entry.Name())
			fields, err := relativeParts(rel)
			if err != nil {
				truncated = true
				continue
			}
			if t.check(fields) != nil {
				continue
			}
			candidate := full + `\` + entry.Name()
			data, err := describe(t, candidate, rel, isLogName(entry.Name()))
			if err != nil {
				continue
			}
			stop, err := visit(candidate, rel, data)
			if err != nil {
				return err
			}
			if stop {
				truncated, stopped = true, true
				break
			}
			if data["type"] == "directory" {
				if len(fields) > 48 {
					truncated = true
					continue
				}
				if err := walk(candidate, rel); err != nil {
					return err
				}
			}
		}
		return nil
	}
	err := walk(base, relative)
	return scanned, truncated, err
}

func searchText(ctx context.Context, t *tree, args map[string]any) (any, error) {
	path, err := pathArg(args)
	if err != nil {
		return nil, err
	}
	query, _ := stringArg(args, "query")
	base, relative, err := t.locate(path, true)
	if err != nil {
		return nil, err
	}
	folded := newFoldQuery(query)
	items := []map[string]any{}
	total := int64(0)
	_, truncated, err := walkTree(ctx, t, base, relative, func(full, rel string, data map[string]any) (bool, error) {
		if data["type"] != "file" || data["bytes"].(int64) > textLimit {
			return false, nil
		}
		item, err := openTarget(full, true, false, false, false)
		if err != nil {
			return false, nil
		}
		size := item.size()
		total += size
		if total > 8*1024*1024 {
			item.close()
			return true, nil
		}
		raw, err := readHandle(item.handle, size, textLimit)
		item.close()
		if err != nil {
			return false, nil
		}
		for index, line := range splitLines(string(raw)) {
			at := folded.match(line)
			if at < 0 {
				continue
			}
			runes := []rune(line)
			start := max(0, at-70)
			stop := min(len(runes), at+180)
			items = append(items, map[string]any{"path": rel, "line": index + 1, "text": string(runes[start:stop])})
			if len(items) >= 100 {
				return true, nil
			}
		}
		return false, nil
	})
	return map[string]any{"items": items, "truncated": truncated}, err
}

func findFiles(ctx context.Context, t *tree, args map[string]any) (any, error) {
	path, err := pathArg(args)
	if err != nil {
		return nil, err
	}
	query := ""
	if _, ok := args["query"]; ok {
		query, _ = stringArg(args, "query")
	}
	kind := "all"
	if _, ok := args["kind"]; ok {
		kind, _ = stringArg(args, "kind")
	}
	limit := int64(40)
	if value, ok := args["limit"]; ok {
		limit, _ = numberArg(value)
	}
	base, relative, err := t.locate(path, true)
	if err != nil {
		return nil, err
	}
	folded := newFoldQuery(query)
	items := []map[string]any{}
	scanned, truncated, err := walkTree(ctx, t, base, relative, func(full, rel string, data map[string]any) (bool, error) {
		isFile := data["type"] == "file"
		name := strings.ToLower(filepathBase(rel))
		project := isFile && (projectNames[name] || hasProjectSuffix(name))
		selected := kind == "all" || kind == data["type"] || kind == "project" && project || kind == "log" && isFile && isLogName(name)
		if selected && folded.match(rel) >= 0 {
			if kind == "project" {
				root := ""
				if at := strings.LastIndex(rel, "/"); at >= 0 {
					root = rel[:at]
				}
				if root == "" {
					root = "."
				}
				data["project_root"] = root
			}
			items = append(items, data)
		}
		return false, nil
	})
	if err != nil {
		return nil, err
	}
	if kind == "log" {
		sort.Slice(items, func(i, j int) bool {
			left, right := items[i], items[j]
			if left["modified"].(float64) != right["modified"].(float64) {
				return left["modified"].(float64) > right["modified"].(float64)
			}
			li, ri := strings.ToLower(left["path"].(string)), strings.ToLower(right["path"].(string))
			return li < ri || li == ri && left["path"].(string) < right["path"].(string)
		})
	} else {
		sort.Slice(items, func(i, j int) bool {
			left, right := strings.ToLower(items[i]["path"].(string)), strings.ToLower(items[j]["path"].(string))
			return left < right || left == right && items[i]["path"].(string) < items[j]["path"].(string)
		})
	}
	truncated = truncated || int64(len(items)) > limit
	return map[string]any{"items": items[:min(int64(len(items)), limit)], "truncated": truncated, "scanned": scanned}, nil
}

func filepathBase(path string) string {
	if at := strings.LastIndex(path, "/"); at >= 0 {
		return path[at+1:]
	}
	return path
}

func hasProjectSuffix(name string) bool {
	for _, suffix := range []string{".csproj", ".fsproj", ".sln", ".vbproj"} {
		if strings.HasSuffix(name, suffix) {
			return true
		}
	}
	return false
}
