//go:build windows

package native

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"slices"
	"strings"

	"deskpier.local/core/internal/localfs"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

var drafting = []string{"read_text", "write_text", "edit_text", "draft_status", "draft_batch"}
var draftConflict = errors.New("文件在预览后发生了变化，请检查工作区并重新准备草稿。")
var invalidDraft = errors.New("请核对操作、版本和路径。每批最多 16 项，草稿最多 16 个文件，每个文本不超过 256 KiB。")

type fileChange struct {
	Path   string          `json:"path"`
	Before localfs.Version `json:"before"`
	After  localfs.Version `json:"after"`
}
type draft struct {
	ID, Service, Source string
	rev                 int64
	changes             map[string]fileChange
	clear               func()
}

func draftTools() []*mcp.Tool {
	status := tool("draft_status", "无参数读取当前连接的草稿 revision 和改动文件清单。草稿须在面板预览和应用后才会写入。", "", false)
	out := []*mcp.Tool{status, tool("read_text", "读取当前连接的草稿文本，未改动时读取磁盘。", "path", true)}
	rev := M{"type": "integer", "minimum": 0}
	text := M{"type": "string", "maxLength": 262144}
	var options []M
	for _, op := range []string{"write_text", "edit_text"} {
		keys := []string{"path", "text"}
		desc := "在内存草稿中新建或覆盖文本。"
		if op == "edit_text" {
			keys = []string{"path", "find", "replacement"}
			desc = "在内存草稿中替换唯一匹配的文本。"
		}
		props := M{}
		for _, k := range keys {
			props[k] = text
		}
		batch := maps.Clone(props)
		batch["op"] = M{"type": "string", "const": op}
		options = append(options, objectSchema(batch, append(slices.Clone(keys), "op")))
		props["expected_revision"] = rev
		out = append(out, &mcp.Tool{Name: op, Description: desc + "先读取 draft_status，传入 expected_revision。", InputSchema: objectSchema(props, append(keys, "expected_revision"))})
	}
	return append(out, &mcp.Tool{Name: "draft_batch", Description: "按顺序在草稿中执行 1–16 条 write_text / edit_text。全部成功后才更新草稿。", InputSchema: objectSchema(M{"expected_revision": rev, "operations": M{"type": "array", "minItems": 1, "maxItems": 16, "items": M{"oneOf": options}}}, []string{"expected_revision", "operations"})})
}
func objectSchema(props M, required []string) M {
	return M{"type": "object", "properties": props, "required": required, "additionalProperties": false}
}
func sortedChanges(items map[string]fileChange) []fileChange {
	out := []fileChange{}
	for _, k := range slices.Sorted(maps.Keys(items)) {
		out = append(out, items[k])
	}
	return out
}
func (a *App) checkFiles(s Service, changes map[string]fileChange) error {
	total := 0
	for _, item := range changes {
		total += len(item.Before.Text) + len(item.After.Text)
		if total > 2<<20 || len(changes) > 16 {
			return invalidDraft
		}
		current, e := localfs.Snapshot(s.Root, a.options.Forbidden, item.Path)
		if e != nil || current != item.Before {
			return draftConflict
		}
	}
	return nil
}
func (a *App) draftCall(ctx context.Context, b binding, args M) (any, error) {
	o := b.owner()
	a.mu.Lock()
	d := a.drafts[o]
	if d == nil {
		d = &draft{ID: secret(), Service: b.svc.ID, Source: b.source, changes: map[string]fileChange{}}
	}
	base := d.rev
	items := maps.Clone(d.changes)
	a.mu.Unlock()
	if e := a.checkFiles(b.svc, items); e != nil {
		return nil, e
	}
	if b.name == "draft_status" && len(args) == 0 {
		files := []M{}
		for _, item := range sortedChanges(items) {
			kind := "modified"
			if !item.Before.Exists {
				kind = "created"
			}
			files = append(files, M{"path": item.Path, "kind": kind})
		}
		return M{"revision": base, "files": files, "changed_files": len(files)}, nil
	}
	if b.name == "read_text" && len(args) == 1 {
		path, _ := args["path"].(string)
		v, e := localfs.Snapshot(b.svc.Root, a.options.Forbidden, path)
		if e != nil {
			return nil, e
		}
		if item, ok := items[normalizePath(path)]; ok {
			v = item.After
		}
		if !v.Exists {
			return nil, errInvalid
		}
		return M{"text": v.Text}, nil
	}
	n, ok := args["expected_revision"].(json.Number)
	expected, e := n.Int64()
	if !ok || e != nil || base != expected {
		return nil, errors.New("草稿版本已变化，请调用 draft_status 后再提交。")
	}
	var ops []any
	if b.name == "draft_batch" {
		ops, _ = args["operations"].([]any)
		if len(ops) == 0 || len(ops) > 16 || len(args) != 2 {
			return nil, invalidDraft
		}
	} else {
		if _, exists := args["op"]; exists {
			return nil, invalidDraft
		}
		single := maps.Clone(args)
		delete(single, "expected_revision")
		single["op"] = b.name
		ops = []any{single}
	}
	for _, raw := range ops {
		op, _ := raw.(M)
		name, _ := op["op"].(string)
		path, _ := op["path"].(string)
		key := normalizePath(path)
		if !slices.Contains(b.svc.Enabled, name) {
			return nil, errInvalid
		}
		original, e := localfs.Snapshot(b.svc.Root, a.options.Forbidden, path)
		if e != nil {
			return nil, e
		}
		item, known := items[key]
		if !known {
			item = fileChange{path, original, original}
		} else if item.Before != original {
			return nil, draftConflict
		}
		text, has := op["text"].(string)
		switch name {
		case "write_text":
			if !has || len(op) != 3 {
				return nil, invalidDraft
			}
		case "edit_text":
			find, f := op["find"].(string)
			replacement, r := op["replacement"].(string)
			if !f || !r || len(op) != 4 || find == "" || !item.After.Exists || strings.Count(item.After.Text, find) != 1 {
				return nil, errors.New("要替换的原文必须恰好匹配一次。")
			}
			text = strings.Replace(item.After.Text, find, replacement, 1)
		default:
			return nil, invalidDraft
		}
		if len(text) > 256<<10 || strings.ContainsRune(text, 0) {
			return nil, invalidDraft
		}
		item.After = localfs.Version{Exists: true, Text: text}
		if item.Before == item.After {
			delete(items, key)
		} else {
			items[key] = item
		}
	}
	if e := a.checkFiles(b.svc, items); e != nil {
		return nil, e
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if ctx.Err() != nil || revoked(b) || base != d.rev || a.recovery(b.svc.ID) {
		return nil, errStale
	}
	if a.drafts == nil {
		a.drafts = map[owner]*draft{}
	}
	// Keep empty entries for replay protection, not as occupied slots.
	if len(d.changes) == 0 && len(items) != 0 && len(a.drafts) >= 32 {
		active := 0
		for owner, existing := range a.drafts {
			if len(existing.changes) != 0 && owner.route.Err() == nil && owner.access.Err() == nil {
				active++
			}
		}
		if active >= 32 {
			return nil, errors.New("请先应用或丢弃未处理的草稿。")
		}
	}
	if d.clear == nil {
		d.clear = o.watch(func() {
			a.mu.Lock()
			defer a.mu.Unlock()
			if a.drafts[o] == d {
				delete(a.drafts, o)
				d.clear()
				a.revision++
			}
		})
		a.drafts[o] = d
	}
	d.rev++
	d.ID = secret()
	d.changes = items
	a.revision++
	return M{"status": "drafted", "revision": d.rev, "operations": len(ops), "changed_files": len(items)}, nil
}
func normalizePath(path string) string { return strings.ToLower(strings.ReplaceAll(path, `\`, "/")) }
