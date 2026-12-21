//go:build windows

package native

import (
	"context"
	"crypto/sha256"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"deskpier.local/core/internal/localfs"
)

type scanRoot struct{ label, dir string }

func skillRoots(path string) []scanRoot {
	if path != "" {
		return []scanRoot{{"自定义目录", path}}
	}
	home, e := os.UserHomeDir()
	if e != nil {
		return nil
	}
	base := func(variable, folder string) string {
		if variable != "" {
			if v := os.Getenv(variable); v != "" {
				return v
			}
		}
		return filepath.Join(home, folder)
	}
	return []scanRoot{
		{"Codex", filepath.Join(base("CODEX_HOME", ".codex"), "skills")},
		{"Agents", filepath.Join(home, `.agents\skills`)},
		{"Claude Code", filepath.Join(base("CLAUDE_CONFIG_DIR", ".claude"), "skills")},
		{"Gemini", filepath.Join(home, `.gemini\skills`)},
		{"Antigravity", filepath.Join(home, `.gemini\antigravity\skills`)},
		{"OpenCode", filepath.Join(base("XDG_CONFIG_HOME", ".config"), `opencode\skills`)},
		{"CC Switch", filepath.Join(home, `.cc-switch\skills`)},
		{"Cursor", filepath.Join(home, `.cursor\skills`)},
		{"Kimi", filepath.Join(home, `.kimi\skills`)},
	}
}

type candidate struct {
	path string
	hash [32]byte
}
type skillTicket struct {
	key     string
	client  [32]byte
	rev     uint64
	expires time.Time
	entries map[string]candidate
}
type localSkills struct {
	mu      sync.Mutex
	current *skillTicket
	expiry  *time.Timer
}

func (l *localSkills) clear() {
	if l.expiry != nil {
		l.expiry.Stop()
		l.expiry = nil
	}
	l.current = nil
}

// Scan outside the policy lock. Keep only candidate paths and fingerprints for
// five minutes; import re-reads the selected files before a single commit.
func (a *App) scanSkills(ctx context.Context, client string, x action) (M, error) {
	l := &a.localSkills
	if !l.mu.TryLock() {
		return nil, errors.New("正在扫描或导入 Skill，请稍后再试。")
	}
	defer l.mu.Unlock()
	ctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	a.mu.Lock()
	valid := func() bool {
		select {
		case <-a.done:
			return false
		default:
		}
		return a.revision == x.Revision && ctx.Err() == nil
	}
	if !valid() {
		a.mu.Unlock()
		return nil, errStale
	}
	c := a.config.clone()
	a.mu.Unlock()
	used := map[string]bool{}
	for _, s := range c.Servers {
		used[strings.ToLower(s.Name)] = true
	}
	scan := localfs.SkillScan{Forbidden: a.options.Forbidden}
	owner := sha256.Sum256([]byte(client))
	if x.Action == "scan-local" {
		l.clear()
		ticket := &skillTicket{key: secret(), client: owner, rev: x.Revision, entries: map[string]candidate{}}
		items, skipped, e := discoverSkills(ctx, x.Path, used, &scan, ticket)
		if e != nil {
			return nil, e
		}
		a.mu.Lock()
		defer a.mu.Unlock()
		if !valid() {
			return nil, errStale
		}
		ticket.expires = time.Now().Add(5 * time.Minute)
		l.current = ticket
		l.expiry = time.AfterFunc(5*time.Minute, func() {
			l.mu.Lock()
			defer l.mu.Unlock()
			if l.current == ticket {
				l.clear()
			}
		})
		return M{"items": items, "ticket": ticket.key, "skipped": skipped, "truncated": scan.Truncated}, nil
	}
	ticket := l.current
	if ticket == nil || ticket.client != owner || !equal(x.Ticket, ticket.key) || ticket.rev != x.Revision || !time.Now().Before(ticket.expires) {
		return nil, errStale
	}
	l.clear()
	if len(x.IDs) == 0 || len(c.Servers)+len(x.IDs) > 128 {
		return nil, errInvalid
	}
	ids := []string{}
	for _, id := range x.IDs {
		item, ok := ticket.entries[id]
		if !ok {
			return nil, errStale
		}
		delete(ticket.entries, id)
		files, e := scan.Snapshot(ctx, item.path)
		if e != nil || sha256.Sum256([]byte(asJSON(files))) != item.hash {
			return nil, errStale
		}
		skill, e := packageService(files)
		if e != nil || used[strings.ToLower(skill.Name)] {
			return nil, errors.New("Skill 名称重复或无效，请重新扫描。")
		}
		used[strings.ToLower(skill.Name)] = true
		skill.ID = "s" + secret()[:10]
		skill.Key = secret()
		ids = append(ids, skill.ID)
		c.Servers = append(c.Servers, skill)
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if !valid() || !time.Now().Before(ticket.expires) {
		return nil, errStale
	}
	if len(asJSON(c)) > maxConfig-1024 {
		return nil, errors.New("原生配置容量不足，请减少选择后重新扫描。")
	}
	if e := a.persist(c); e != nil {
		return nil, e
	}
	return M{"ids": ids}, nil
}

func discoverSkills(ctx context.Context, path string, used map[string]bool, scan *localfs.SkillScan, ticket *skillTicket) ([]M, int, error) {
	items, skipped, seen := []M{}, 0, map[string]bool{}
	for _, src := range skillRoots(path) {
		dirs, e := scan.Folders(ctx, src.dir)
		if scan.Truncated || ctx.Err() != nil {
			break
		}
		if e != nil && path != "" {
			return nil, 0, errors.New("请选择本机固定磁盘上的 Skill 文件夹或其上一级目录。")
		}
		for _, dir := range dirs {
			if seen[strings.ToLower(dir)] {
				continue
			}
			seen[strings.ToLower(dir)] = true
			if len(items) >= 200 {
				scan.Truncated = true
				break
			}
			files, e := scan.Snapshot(ctx, dir)
			if scan.Truncated || ctx.Err() != nil {
				break
			}
			if e != nil {
				skipped++
				continue
			}
			svc, e := packageService(files)
			if e != nil {
				skipped++
				continue
			}
			id := secret()
			ticket.entries[id] = candidate{dir, sha256.Sum256([]byte(asJSON(files)))}
			item := indexSkill(svc)
			item["description"] = skillDescription(svc.Content)
			item["id"], item["installed"], item["source"] = id, used[strings.ToLower(svc.Name)], src.label+" · "+filepath.Base(dir)
			size := 0
			for _, raw := range files {
				size += len(raw)
			}
			item["bytes"] = size
			items = append(items, item)
		}
		if scan.Truncated || ctx.Err() != nil {
			break
		}
	}
	slices.SortStableFunc(items, func(a, b M) int { return strings.Compare(a["name"].(string), b["name"].(string)) })
	return items, skipped, nil
}
