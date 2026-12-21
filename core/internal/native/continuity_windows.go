//go:build windows

package native

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// A credential and the service generation must both still be live. Reusing
// the same URL after a pause deliberately creates a new, empty scope.
type owner struct{ access, route context.Context }

func (b binding) owner() owner { return owner{b.access, b.route} }
func (o owner) watch(f func()) func() {
	offA := context.AfterFunc(o.access, f)
	offR := context.AfterFunc(o.route, f)
	return func() { offA(); offR() }
}

type checkpoint struct {
	rev   int64
	note  string
	clear func()
}
type pendingCall struct {
	owner        owner
	scriptAccess context.Context
	done         chan struct{}
	cancel       context.CancelFunc
	release      func()
	expiry       *time.Timer
	result       *mcp.CallToolResult
}

func continuityTools() []*mcp.Tool {
	note := tool("task_checkpoint", "无参读取连接内的任务进度，传 note 和当前 expected_revision 更新，留空清除。仅存内存，权限撤销后清除。", "note", false)
	note.InputSchema.(M)["properties"] = M{"note": M{"type": "string", "maxLength": 2000}, "expected_revision": M{"type": "integer", "minimum": 0}}
	status := tool("request_status", "用 request_id 继续等待同一调用，完成结果仅领取一次。可选 wait_seconds 为 0 到 10，或传 cancel=true 请求取消未完成的操作。不要重复调用原工具。", "request_id", true)
	p := status.InputSchema.(M)["properties"].(M)
	p["wait_seconds"] = M{"type": "integer", "minimum": 0, "maximum": 10}
	p["cancel"] = M{"type": "boolean"}
	return []*mcp.Tool{note, status}
}
func (a *App) checkpoint(b binding, args M) *mcp.CallToolResult {
	a.mu.Lock()
	defer a.mu.Unlock()
	if revoked(b) {
		return failure("授权已撤销。")
	}
	o := b.owner()
	v := a.notes[o]
	if v == nil {
		v = &checkpoint{}
	}
	if len(args) != 0 {
		text, ok := args["note"].(string)
		n, num := args["expected_revision"].(json.Number)
		rev, e := n.Int64()
		if !ok || !num || e != nil || len(args) != 2 || utf8.RuneCountInString(text) > 2000 || strings.ContainsRune(text, 0) {
			return failure("请同时提供不超过 2000 字的 note 和整数 expected_revision。")
		}
		if v.rev != rev {
			return failure("进度已更新，请先无参数读取 task_checkpoint。")
		}
		if v.clear == nil {
			if a.notes == nil {
				a.notes = map[owner]*checkpoint{}
			}
			v.clear = o.watch(func() { a.mu.Lock(); defer a.mu.Unlock(); v.note = ""; delete(a.notes, o); v.clear() })
			a.notes[o] = v
		}
		v.rev++
		v.note = text
	}
	var value any
	if v.note != "" {
		value = v.note
	}
	return result(M{"storage": "memory", "note": value, "revision": v.rev})
}
func (a *App) dropCall(id string) {
	if job := a.calls[id]; job != nil {
		delete(a.calls, id)
		job.cancel()
		job.release()
		if job.expiry != nil {
			job.expiry.Stop()
		}
		job.result = nil
	}
}
func (a *App) discardCall(id string) { a.mu.Lock(); defer a.mu.Unlock(); a.dropCall(id) }
func pendingResult(id string) *mcp.CallToolResult {
	return result(M{"status": "pending", "request_id": id, "message": "请直接调用 request_status 并传入此 request_id 继续等待，无需用户在聊天框回复。不要重复执行。"})
}
func (a *App) waitCall(ctx context.Context, b binding, id string, wait time.Duration, cancel, first bool) *mcp.CallToolResult {
	unavailable := failure("当前连接没有此任务，或结果已被领取。")
	a.mu.Lock()
	job := a.calls[id]
	if job == nil || job.owner != b.owner() || revoked(b) {
		a.mu.Unlock()
		return unavailable
	}
	if job.scriptAccess != nil && job.scriptAccess.Err() != nil {
		a.dropCall(id)
		a.mu.Unlock()
		return unavailable
	}
	if cancel && job.result == nil {
		a.dropCall(id)
		a.mu.Unlock()
		return result(M{"status": "cancelled", "message": "已请求中止，已执行的更改不会回滚。"})
	}
	a.mu.Unlock()
	select {
	case <-job.done:
	case <-ctx.Done():
	case <-b.request.Done():
	case <-b.route.Done():
	case <-b.access.Done():
	case <-time.After(wait):
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.calls[id] != job {
		return unavailable
	}
	// request_status is a new binding. It does not carry the original Skill
	// grant. Do not rely on the cleanup goroutine winning the race to mu.
	if job.scriptAccess != nil && job.scriptAccess.Err() != nil {
		a.dropCall(id)
		return unavailable
	}
	if revoked(b) || ctx.Err() != nil {
		if first {
			a.dropCall(id)
		}
		return unavailable
	}
	if job.result == nil {
		return pendingResult(id)
	}
	res := job.result
	a.dropCall(id)
	return res
}
func (a *App) poll(ctx context.Context, b binding, raw json.RawMessage) *mcp.CallToolResult {
	var args struct {
		ID     string `json:"request_id"`
		Wait   *int   `json:"wait_seconds"`
		Cancel bool   `json:"cancel"`
	}
	if strict(raw, &args) != nil || len(args.ID) != 43 {
		return failure("需要本次调用的 request_id。")
	}
	seconds := 10
	if args.Wait != nil {
		seconds = *args.Wait
	}
	if seconds < 0 || seconds > 10 {
		return failure("wait_seconds 应为 0 至 10 的整数。")
	}
	return a.waitCall(ctx, b, args.ID, time.Duration(seconds)*time.Second, args.Cancel, false)
}

// Start the operation once. Until the first pending acknowledgement the
// originating HTTP disconnect cancels the operation, including its approval.
func (a *App) dispatch(ctx context.Context, b binding, raw json.RawMessage) *mcp.CallToolResult {
	if b.svc.Kind != "workspace" {
		return a.invoke(ctx, b, raw)
	}
	if b.name == "request_status" {
		return a.poll(ctx, b, raw)
	}
	if b.name == "run_skill_script" {
		b.script = b.scriptCall(raw)
		if b.script == nil {
			return failure("请使用已授权 Skill 的 .py 脚本和独立字符串参数。")
		}
	}
	if !slices.Contains(b.svc.Enabled, "request_status") || !slices.Contains([]string{"request_shell", "write_file", "create_directory", "run_skill_script", "request_tool_check"}, b.name) {
		return a.invoke(ctx, b, raw)
	}
	a.mu.Lock()
	if revoked(b) || len(a.calls) >= 32 {
		a.mu.Unlock()
		return failure("任务队列已满或授权已撤销。")
	}
	if a.calls == nil {
		a.calls = map[string]*pendingCall{}
	}
	id := secret()
	task, cancel := context.WithCancel(context.Background())
	j := &pendingCall{owner: b.owner(), done: make(chan struct{}), cancel: cancel}
	j.release = j.owner.watch(func() { a.discardCall(id) })
	if b.script != nil {
		j.scriptAccess = b.script.grant.access
		off := context.AfterFunc(j.scriptAccess, func() { a.discardCall(id) })
		base := j.release
		j.release = func() { off(); base() }
	}
	a.calls[id] = j
	delay := a.pollAfter
	if delay <= 0 {
		delay = 8 * time.Second
	}
	a.workers.Add(1)
	a.mu.Unlock()
	worker := b
	worker.request = task
	go func() {
		defer a.workers.Done()
		defer cancel()
		res := a.invoke(task, worker, raw)
		a.mu.Lock()
		defer a.mu.Unlock()
		defer close(j.done)
		if a.calls[id] != j {
			return
		}
		j.result = res
		j.expiry = time.AfterFunc(2*time.Minute, func() { a.discardCall(id) })
	}()
	return a.waitCall(ctx, b, id, delay, false, true)
}
