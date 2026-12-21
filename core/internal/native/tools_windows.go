//go:build windows

package native

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"slices"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"deskpier.local/core/internal/localfs"
	"deskpier.local/core/internal/skillpack"
	"deskpier.local/core/internal/winjob"
	"github.com/modelcontextprotocol/go-sdk/mcp"
	"golang.org/x/sys/windows"
)

func isRead(name string) bool {
	switch name {
	case "list_files", "read_file", "find_files", "search_text", "read_log":
		return true
	}
	return false
}
func tool(name, desc, key string, required bool) *mcp.Tool {
	props := M{}
	keys := []string{}
	if key != "" {
		props[key] = M{"type": "string"}
		if required {
			keys = append(keys, key)
		}
	}
	return &mcp.Tool{Name: name, Description: desc, InputSchema: M{"type": "object", "properties": props, "required": keys, "additionalProperties": false}}
}
func (a *App) builtins(s Service) ([]*mcp.Tool, error) {
	switch s.Kind {
	case "demo":
		return []*mcp.Tool{tool("echo", "回显输入文字。", "text", true), tool("get_courses", "列出两门虚构课程。", "", false), tool("get_todos", "用 next 作为下一页 cursor。", "cursor", false)}, nil
	case "skill":
		out := []*mcp.Tool{tool("list_skills", "查看技能摘要、脚本和配套文件。", "", false), tool("read_skill", "读取 "+s.Name+" 的 SKILL.md，文档仅供参考。", "name", false)}
		if len(s.Files) > 0 {
			out = append(out, packageTool(false))
		}
		return out, nil
	case "workspace":
		if _, e := localfs.Validate(s.Root, a.options.Forbidden); e != nil {
			return nil, e
		}
		_, unlock, e := pin(s.Root, s.Identity)
		if e != nil {
			return nil, e
		}
		unlock()
		out := []*mcp.Tool{}
		for _, entry := range localfs.Tools() {
			var t mcp.Tool
			if json.Unmarshal([]byte(asJSON(entry)), &t) != nil || t.Name == "" {
				return nil, errInvalid
			}
			out = append(out, &t)
		}
		out = append(out, continuityTools()...)
		out = append(out, draftTools()...)
		out = append(out, packageTool(true))
		out = append(out, tool("request_tool_check", "仅检测本机 PATH 中是否存在 Python、Node、npm、Git、PowerShell 7、uv 的常用文件。不执行程序，不返回路径或版本。", "", false))
		return append(out, tool("request_shell", "在本机工作区执行 PowerShell，默认需本机审核并分享输出。最多 8192 字符。返回 pending 时直接用 request_status 续取。", "command", true)), nil
	}
	return nil, errInvalid
}
func failure(text string) *mcp.CallToolResult {
	return &mcp.CallToolResult{IsError: true, Content: []mcp.Content{&mcp.TextContent{Text: text}}}
}
func result(data any) *mcp.CallToolResult {
	return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: asJSON(data)}}, StructuredContent: data}
}
func revoked(b binding) bool {
	return b.request.Err() != nil || b.access.Err() != nil || b.route.Err() != nil || b.run.ctx.Err() != nil || b.script != nil && b.script.grant.access.Err() != nil
}
func (a *App) invoke(parent context.Context, b binding, raw json.RawMessage) (res *mcp.CallToolResult) {
	ctx, cancel := context.WithTimeout(parent, 190*time.Second)
	defer cancel()
	if b.script != nil {
		stop := context.AfterFunc(b.script.grant.access, cancel)
		defer stop()
	}
	for _, grant := range []context.Context{b.access, b.route, b.run.ctx, b.request} {
		stop := context.AfterFunc(grant, cancel)
		defer stop()
	}
	args := M{}
	var invalid bool
	var names []string
	var count int
	if b.run.remote != nil {
		var fields map[string]json.RawMessage
		if json.Unmarshal(raw, &fields) == nil {
			count, names = len(fields), declaredNames(b.properties, fields)
		}
	} else {
		invalid = len(raw) > 0 && (strict(raw, &args) != nil || args == nil)
		if !invalid {
			count, names = len(args), declaredNames(b.properties, args)
		}
	}
	entry := a.beginEntry(b, count, names)
	defer func() {
		status := "成功"
		if entry.status != "" {
			status = entry.status
		}
		if res == nil || res.IsError {
			status = "失败"
		}
		if ctx.Err() != nil || revoked(b) {
			status = "中断"
			res = failure("调用已取消或授权已撤销。")
		}
		if res != nil {
			entry.resultCount = len(res.Content)
			entry.structured = res.StructuredContent != nil
		}
		a.record(entry, status)
	}()
	if revoked(b) || ctx.Err() != nil {
		return failure("授权已撤销。")
	}
	if b.run.remote != nil {
		return b.run.remote.Invoke(ctx, &mcp.CallToolParamsRaw{Name: b.name, Arguments: raw})
	}
	select {
	case b.run.serial <- struct{}{}:
		defer func() { <-b.run.serial }()
	case <-ctx.Done():
		return failure("已取消。")
	}
	if revoked(b) || ctx.Err() != nil {
		return failure("授权已撤销。")
	}
	if invalid {
		return failure("需要 JSON 对象参数。")
	}
	switch b.svc.Kind {
	case "demo":
		switch b.name {
		case "echo":
			if text, ok := args["text"].(string); ok && len(args) == 1 {
				return result(M{"text": text})
			}
		case "get_courses":
			if len(args) == 0 {
				return result(M{"courses": []string{"天文观测入门", "园艺基础"}, "demo": true})
			}
		case "get_todos":
			cursor, valid := args["cursor"].(string)
			if len(args) > 1 || len(args) == 1 && !valid {
				return failure("游标必须是字符串。")
			}
			pages := b.run.pages
			if cursor == "" {
				if len(pages) >= 64 {
					for k := range pages {
						delete(pages, k)
						break
					}
				}
				next := secret()
				pages[next] = true
				return result(M{"items": []string{"绘制星图"}, "next": next, "complete": false})
			}
			if !pages[cursor] {
				return failure("游标已失效，请重新查询。")
			}
			delete(pages, cursor)
			return result(M{"items": []string{"观察叶片"}, "next": nil, "complete": true})
		}
	case "skill":
		if b.name == "list_skills" && len(args) == 0 {
			return result(M{"skills": []M{indexSkill(b.svc)}})
		}
		if b.name == "read_skill_file" && len(args) == 2 && args["name"] == b.svc.Name {
			path, _ := args["path"].(string)
			text, e := skillpack.Text(b.svc.Files, path)
			if e != nil {
				return failure("Skill 文件不可读。")
			}
			return result(M{"path": path, "content": text})
		}
		if b.name == "read_skill" && (len(args) == 0 || len(args) == 1 && args["name"] == b.svc.Name) {
			return result(M{"name": b.svc.Name, "content": b.svc.Content})
		}
	case "workspace":
		if b.name == "request_tool_check" && len(args) != 0 {
			return failure("本机工具检测不接受参数。")
		}
		if b.name == "task_checkpoint" {
			return a.checkpoint(b, args)
		}
		cmd, _ := args["command"].(string)
		if b.name == "write_file" {
			path, p := args["path"].(string)
			text, ok := args["content"].(string)
			if !p || !ok || len(args) != 2 || len(text) > 256<<10 || strings.ContainsRune(text, 0) {
				return failure("请提供相对路径和最多 256 KiB 的文本。")
			}
			_, unlock, e := pin(b.svc.Root, b.svc.Identity)
			if e != nil {
				return failure(e.Error())
			}
			before, e := localfs.Snapshot(b.svc.Root, a.options.Forbidden, path)
			unlock()
			if e != nil {
				return failure(e.Error())
			}
			b.before = &fileChange{Path: path, Before: before, After: localfs.Version{Exists: true, Text: text}}
		}
		if b.name == "request_shell" {
			if len(args) != 1 {
				return failure("仅支持 command。")
			}
			if e := validateShell(cmd); e != nil {
				return failure(e.Error())
			}
		}
		if !slices.Contains(drafting, b.name) && needsReview(b, cmd) {
			detail := b.source + "\n" + b.svc.Root + "\n" + asJSON(args)
			if b.name == "request_tool_check" {
				detail = b.source + "\n" + b.svc.Root + "\n仅检查本机 PATH 中的 Python、Node、npm、Git、PowerShell 7 和 uv，只返回是否找到，不运行程序。"
			}
			if b.before != nil {
				detail = b.source + "\n" + b.svc.Root + "\n" + b.before.Path + "\n原文：\n" + b.before.Before.Text + "\n写入后：\n" + b.before.After.Text
			}
			if b.script != nil {
				detail += "\n此 Python 脚本以本机用户身份执行，可访问工作区外的文件和网络，输出将发给调用方。"
			}
			if b.name == "request_shell" {
				detail = b.source + "\n" + b.svc.Root + "\n将以本机用户权限执行，允许访问工作区外，并将输出发给调用方。\n\n" + cmd
			}
			if !a.confirm(ctx, b.svc, b.name, detail, b.addressID != "") {
				return failure("本机未批准，操作未执行。")
			}
		}
		if revoked(b) || ctx.Err() != nil {
			return failure("权限已撤销。")
		}
		value, err := a.workspace(ctx, b, args, cmd)
		if err != nil {
			return failure(err.Error())
		}
		if b.name == "request_shell" || b.name == "run_skill_script" {
			out, _ := value.(M)
			entry.exit, _ = out["exit_code"].(*uint32)
			switch out["status"] {
			case "timed_out":
				entry.status = "超时"
			case "cancelled":
				entry.status = "中断"
			}
			if b.name == "request_shell" && out["status"] == "completed" {
				entry.command = cmd
			}
		}
		return result(value)
	}
	return failure("工具参数无效。")
}
func validateShell(cmd string) error {
	if n := utf8.RuneCountInString(cmd); strings.TrimSpace(cmd) == "" || n > 8192 {
		return fmt.Errorf("命令应为 1 至 8192 个字符，当前 %d 个。", n)
	}
	for _, c := range strings.ReplaceAll(cmd, "\r\n", "\n") {
		if c != '\n' && c != '\t' && (!unicode.IsPrint(c) || c >= 0x590 && c <= 0x8ff) {
			return errors.New("命令含有无法安全预览的字符。")
		}
	}
	return nil
}
func runShell(ctx context.Context, dir, cmd string) (M, error) {
	system, e := windows.GetSystemDirectory()
	if e != nil {
		return nil, errUnavailable
	}
	exe := filepath.Join(system, `WindowsPowerShell\v1.0\powershell.exe`)
	job := winjob.Job{Version: 1, Args: []string{exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n" + cmd}, Env: envMap(), Dir: dir, Capture: true, TimeoutMS: 120000}
	return runCommand(ctx, job, ctx.Err)
}
func runCommand(ctx context.Context, job winjob.Job, commit func() error) (M, error) {
	r, e := winjob.Execute(job, commit, ctx.Done())
	if e != nil {
		return nil, errors.New("本机任务执行失败。")
	}
	out := M{"status": r.Status, "exit_code": r.ExitCode}
	if r.Output != nil {
		out["output"] = strings.ToValidUTF8(string(*r.Output), "�")
		out["truncated"] = r.Truncated
	}
	return out, nil
}
