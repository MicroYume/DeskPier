//go:build windows

package native

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"maps"
	"os/exec"
	"slices"
	"strings"
	"time"

	"deskpier.local/core/internal/localfs"
	"github.com/pelletier/go-toml/v2"
)

// Each local panel gets a one-use preview. Only names and digests stay in
// memory. The browser never sees environment variables or launch arguments.
type importPreview struct {
	ticket   string
	source   string
	revision uint64
	expires  time.Time
	entries  map[string]importRef
}
type importRef struct{ name, digest string }

var errCodex = errors.New("无法读取 Codex 的 config.toml。请检查当前用户的 .codex 目录、CODEX_HOME 和 TOML 格式。")
var errCodexChanged = errors.New("Codex 配置已更改或不可用。请核对后删除旧引用，再从 Codex 导入。")

func sourceEntries(source, raw string) (map[string]json.RawMessage, error) {
	if source == "codex" {
		buf, e := localfs.ReadCodexConfig()
		if e != nil {
			return nil, errCodex
		}
		defer clear(buf)
		var doc struct {
			Servers map[string]any `toml:"mcp_servers"`
		}
		if toml.Unmarshal(bytes.TrimPrefix(buf, []byte("\ufeff")), &doc) != nil || len(doc.Servers) > 512 {
			return nil, errCodex
		}
		out := map[string]json.RawMessage{}
		for name, fields := range doc.Servers {
			if slugRE.MatchString(name) {
				out[name], _ = json.Marshal(fields)
			}
		}
		return out, nil
	}
	var doc map[string]map[string]json.RawMessage
	if len(raw) > 192000 || strict([]byte(strings.TrimPrefix(raw, "\ufeff")), &doc) != nil || len(doc) != 1 {
		return nil, errors.New("请检查 MCP JSON 格式和重复字段。")
	}
	for k, m := range doc {
		if slices.Contains([]string{"mcpServers", "servers", "mcp_servers"}, k) && len(m) > 0 && len(m) <= 64 {
			return m, nil
		}
	}
	return nil, errors.New("请粘贴包含 mcpServers、servers 或 mcp_servers 的 JSON，最多 64 个服务。")
}
func sourceService(source, name string, raw json.RawMessage) (Service, string) {
	if !slugRE.MatchString(name) {
		return Service{}, "服务名无效"
	}
	var fields map[string]json.RawMessage
	if strict(raw, &fields) != nil || fields == nil {
		return Service{}, "配置格式无效"
	}
	if fields["url"] != nil || fields["type"] != nil && string(fields["type"]) != `"stdio"` {
		return Service{}, "仅支持本机 stdio 服务"
	}
	if source == "codex" {
		// Never inherit editor tool permissions, approval mode or auto-start.
		allowed := map[string]json.RawMessage{}
		for _, k := range []string{"command", "args", "env", "env_vars", "cwd"} {
			if v := fields[k]; v != nil {
				allowed[k] = v
			}
		}
		fields = allowed
	}
	for k, v := range fields {
		if !slices.Contains([]string{"command", "args", "env", "env_vars", "cwd", "type"}, k) || string(v) == "null" {
			return Service{}, "配置包含不支持的字段"
		}
	}
	list, e := parseServices(asJSON(M{"mcpServers": M{name: fields}}))
	if e != nil || len(list) != 1 {
		return Service{}, "请检查程序、目录、参数和环境变量"
	}
	s := list[0]
	if source == "codex" {
		s.Codex = name
		s.Fingerprint = sourceDigest(raw)
	}
	return s, ""
}
func sourceDigest(raw []byte) string { h := sha256.Sum256(raw); return hex.EncodeToString(h[:]) }
func (s Service) launchCommand() (*exec.Cmd, error) {
	if s.Codex == "" {
		return command(s.Launch)
	}
	entries, e := sourceEntries("codex", "")
	if e != nil {
		return nil, errCodexChanged
	}
	item, reason := sourceService("codex", s.Codex, entries[s.Codex])
	if reason != "" || !equal(item.Fingerprint, s.Fingerprint) {
		return nil, errCodexChanged
	}
	return command(item.Launch)
}
func (a *App) importServices(ctx context.Context, client string, x action) (M, error) {
	op, source, _ := strings.Cut(x.Action, "-")
	if x.Path != "" || source == "codex" && x.Config != "" {
		return nil, errInvalid
	}
	// Disk reads and TOML parsing must not block an approval or emergency stop.
	entries, err := sourceEntries(source, x.Config)
	if err != nil {
		return nil, err
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	select {
	case <-a.done:
		return nil, errUnavailable
	default:
	}
	if a.revision != x.Revision || ctx.Err() != nil {
		return nil, errStale
	}
	c := a.config.clone()
	owner := sha256.Sum256([]byte(client))
	if a.previews == nil {
		a.previews = make(map[[32]byte]importPreview)
	}
	for k, v := range a.previews {
		if v.revision != a.revision || !time.Now().Before(v.expires) {
			delete(a.previews, k)
		}
	}
	taken := func(name string) bool {
		for _, s := range c.Servers {
			if strings.EqualFold(name, s.Name) || strings.EqualFold(name, s.ID) || strings.EqualFold(name, s.Codex) {
				return true
			}
		}
		return false
	}
	if op == "preview" {
		p := importPreview{secret(), source, x.Revision, time.Now().Add(5 * time.Minute), map[string]importRef{}}
		items := []M{}
		for _, name := range slices.Sorted(maps.Keys(entries)) {
			raw := entries[name]
			s, reason := sourceService(source, name, raw)
			if taken(name) {
				reason = "已添加或同名"
			}
			id := secret()
			if reason == "" {
				p.entries[id] = importRef{name, sourceDigest(raw)}
			}
			items = append(items, M{"name": safeID(name), "id": id, "reason": reason, "args": len(s.Launch.Args), "env": len(s.Launch.Env) + len(s.Launch.Vars)})
		}
		a.previews[owner] = p
		return M{"ticket": p.ticket, "items": items}, nil
	}
	p, ok := a.previews[owner]
	if !ok || !equal(x.Ticket, p.ticket) || source != p.source {
		return nil, errStale
	}
	delete(a.previews, owner)
	if len(x.IDs) == 0 || len(x.IDs)+len(c.Servers) > 128 {
		return nil, errors.New("请至少选择一个服务，导入后服务总数不能超过 128。")
	}
	ids := []string{}
	for _, id := range x.IDs {
		ref, ok := p.entries[id]
		raw := entries[ref.name]
		if !ok || taken(ref.name) || ref.digest != sourceDigest(raw) {
			return nil, errStale
		}
		s, reason := sourceService(source, ref.name, raw)
		if reason != "" {
			return nil, errStale
		}
		if source == "codex" {
			s.Launch = Launch{}
		}
		s.ID = "s" + secret()[:10]
		s.Key = secret()
		c.Servers = append(c.Servers, s)
		ids = append(ids, s.ID)
	}
	if err := a.persist(c); err != nil {
		return nil, err
	}
	return M{"ids": ids}, nil
}

// The folder picker is only exposed on the authenticated loopback panel. It
// must never hold the gateway mutex while the user is choosing a directory.
func (a *App) chooseFolder(ctx context.Context, x action) (M, error) {
	if !a.picker.TryLock() {
		return nil, errors.New("已有文件夹窗口打开，请先完成选择。")
	}
	defer a.picker.Unlock()
	if x.Path != "" {
		return nil, errInvalid
	}
	select {
	case <-a.done:
		return nil, errUnavailable
	default:
	}
	path, e := pickFolder()
	if e != nil {
		return nil, errPickFolder
	}
	if ctx.Err() != nil {
		return nil, errStale
	}
	select {
	case <-a.done:
		return nil, errUnavailable
	default:
	}
	return M{"path": path}, nil
}
