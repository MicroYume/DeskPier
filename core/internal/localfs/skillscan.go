//go:build windows

package localfs

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"

	"deskpier.local/core/internal/skillpack"
	"golang.org/x/sys/windows"
)

// SkillScan is local panel functionality only. It deliberately permits Skill
// stores such as .agents/skills, which are not valid MCP workspace roots.
type SkillScan struct {
	Forbidden      []string
	entries, bytes int
	Truncated      bool
}

func (s *SkillScan) pin(path string) (*tree, error) {
	root, e := absolute(path)
	if e != nil || len(root) <= 3 || strings.Count(root, `\`) > 48 || !skillpack.AllowedName(filepath.Base(root)) {
		return nil, errRoot
	}
	for _, other := range s.Forbidden {
		if within(root, other) || within(other, root) {
			return nil, errRoot
		}
	}
	return pinDirectory(root)
}

// The caller holds every ancestor, including dir. Read at most one extra
// name to distinguish a full directory from an incomplete listing.
func (s *SkillScan) names(dir string, limit int) ([]string, error) {
	if s.Truncated {
		return nil, errPath
	}
	f, e := os.Open(dir)
	if e != nil {
		return nil, errPath
	}
	defer f.Close()
	names, e := f.Readdirnames(1 + min(limit, 12000-s.entries))
	s.entries += len(names)
	if s.entries > 12000 {
		s.Truncated = true
		return nil, errPath
	}
	if e != nil && e != io.EOF || len(names) > limit {
		return nil, errPath
	}
	return names, nil
}

// Folders considers one Skill root, or the immediate children of a library.
func (s *SkillScan) Folders(ctx context.Context, path string) ([]string, error) {
	t, e := s.pin(path)
	if e != nil {
		return nil, e
	}
	defer t.close()
	doc, e := openTarget(filepath.Join(t.root, "SKILL.md"), false, true, false, false)
	if e != nil {
		return nil, errPath
	}
	if doc != nil {
		doc.close()
		return []string{t.root}, nil
	}
	names, e := s.names(t.root, 12000)
	if e != nil {
		return nil, e
	}
	var dirs []string
	for _, name := range names {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if !skillpack.AllowedName(name) {
			continue
		}
		dir := filepath.Join(t.root, name)
		item, e := openTarget(dir, false, false, false, false)
		if e != nil {
			continue
		}
		if item.directory() {
			doc, e := openTarget(filepath.Join(dir, "SKILL.md"), false, false, false, false)
			if e == nil {
				if !doc.directory() {
					dirs = append(dirs, dir)
				}
				doc.close()
			}
		}
		item.close()
		if len(dirs) > 200 {
			break
		}
	}
	return dirs, nil
}

// Snapshot reads only allowlisted members from pinned, non-reparse handles.
// Every directory has a bounded enumeration, even when most entries are ignored.
func (s *SkillScan) Snapshot(ctx context.Context, path string) (map[string][]byte, error) {
	t, e := s.pin(path)
	if e != nil {
		return nil, e
	}
	defer t.close()
	doc, e := openTarget(filepath.Join(t.root, "SKILL.md"), false, false, false, false)
	if e != nil {
		return nil, errPath
	}
	defer doc.close()
	if doc.directory() || doc.size() > 48<<10 {
		return nil, errPath
	}
	files := map[string][]byte{}
	left, total := 512, 0
	var visit func(string, string, int) error
	visit = func(dir, rel string, depth int) error {
		if depth > 10 {
			return errPath
		}
		names, e := s.names(dir, left)
		if e != nil {
			return e
		}
		left -= len(names)
		for _, name := range names {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if !skillpack.AllowedName(name) {
				continue
			}
			child, member := filepath.Join(dir, name), joinRelative(rel, name)
			item, e := openTarget(child, false, false, false, false)
			if e != nil {
				return errPath
			}
			if item.directory() {
				e = visit(child, member, depth+1)
			} else if skillpack.Supported(name) {
				if strings.EqualFold(member, "SKILL.md") {
					member = "SKILL.md"
				}
				n := item.size()
				if n < 0 || n > 512<<10 || total+int(n) > 2<<20 || len(files) >= 128 {
					item.close()
					return errPath
				}
				total += int(n)
				s.bytes += int(n)
				if s.bytes > 48<<20 {
					s.Truncated = true
					item.close()
					return errPath
				}
				files[member], e = readMember(child, n)
			}
			item.close()
			if e != nil {
				return e
			}
		}
		return nil
	}
	if visit(t.root, "", 1) != nil || skillpack.Validate(files) != nil {
		return nil, errPath
	}
	return files, nil
}

func readMember(path string, n int64) ([]byte, error) {
	item, e := openTarget(path, true, false, false, false)
	if e != nil {
		return nil, e
	}
	defer item.close()
	raw := make([]byte, n+1)
	var got uint32
	if windows.ReadFile(item.handle, raw, &got, nil) != nil || int64(got) != n {
		return nil, errPath
	}
	return raw[:n], nil
}

// ReadCodexConfig is available only to the local importer and pinned launches.
// The browser cannot choose the file. Reject network drives and reparse points.
func ReadCodexConfig() ([]byte, error) {
	dir := os.Getenv("CODEX_HOME")
	if dir == "" {
		home, e := os.UserHomeDir()
		if e != nil {
			return nil, errRoot
		}
		dir = filepath.Join(home, ".codex")
	}
	dir, e := absolute(dir)
	if e != nil || len(dir) <= 3 || strings.Count(dir, `\`) > 48 {
		return nil, errRoot
	}
	t, e := pinDirectory(dir)
	if e != nil {
		return nil, e
	}
	defer t.close()
	path := filepath.Join(dir, "config.toml")
	f, e := openTarget(path, false, false, false, false)
	if e != nil {
		return nil, errPath
	}
	defer f.close()
	if f.directory() || f.size() > 2<<20 || f.size() < 0 {
		return nil, errPath
	}
	return readMember(path, f.size())
}
