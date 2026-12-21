//go:build windows

package native

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"deskpier.local/core/internal/localfs"
	"golang.org/x/sys/windows"
)

// Hold every path component without delete sharing while dispatching a
// workspace operation. Match the directory selected at enrollment, including
// across process restarts; a replacement at the same path needs re-enrollment.
func pin(root, want string) (string, func(), error) {
	var handles []windows.Handle
	release := func() {
		for _, h := range handles {
			windows.CloseHandle(h)
		}
	}
	stale := errors.New("工作区目录不存在、不可访问或已被替换，请重新添加。")
	fail := func() (string, func(), error) { release(); return "", nil, stale }
	if !filepath.IsAbs(root) || len(filepath.VolumeName(root)) != 2 || len(root) < 4 {
		return fail()
	}
	path := root[:3]
	id := ""
	buf := make([]uint16, 32768)
	for _, part := range strings.Split(root[3:], `\`) {
		path = filepath.Join(path, part)
		p, e := windows.UTF16PtrFromString(path)
		if e != nil {
			return fail()
		}
		h, e := windows.CreateFile(p, windows.FILE_READ_ATTRIBUTES, windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE, nil, windows.OPEN_EXISTING, windows.FILE_FLAG_BACKUP_SEMANTICS|windows.FILE_FLAG_OPEN_REPARSE_POINT, 0)
		if e != nil {
			return fail()
		}
		handles = append(handles, h)
		var info windows.ByHandleFileInformation
		if windows.GetFileInformationByHandle(h, &info) != nil || info.FileAttributes&windows.FILE_ATTRIBUTE_DIRECTORY == 0 || info.FileAttributes&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
			return fail()
		}
		n, e := windows.GetFinalPathNameByHandle(h, &buf[0], uint32(len(buf)), 0)
		if e != nil || int(n) >= len(buf) || !strings.EqualFold(windows.UTF16ToString(buf[:n]), `\\?\`+path) {
			return fail()
		}
		id = fmt.Sprintf("%08x:%08x%08x", info.VolumeSerialNumber, info.FileIndexHigh, info.FileIndexLow)
	}
	if id == "" || want != "" && id != want {
		return fail()
	}
	return id, release, nil
}
func (a *App) mode(id string) string {
	if r := a.config.address(id); r != nil {
		grant, ok := a.routes[id]
		if r.Paused || !ok || grant.ctx == nil || r.Primary != "" && !a.running(r.Primary) {
			return "ask"
		}
		if mode := a.modes[id]; mode != "" {
			return mode
		}
		if r.Review == "auto" {
			return "auto"
		}
		return "ask"
	}
	if mode := a.modes[id]; mode != "" {
		return mode
	}
	return "ask"
}
func (a *App) setMode(id, mode string) error {
	if mode != "ask" && mode != "auto" && mode != "full" {
		return errInvalid
	}
	if s := a.config.service(id); s != nil && s.Kind == "workspace" && a.running(id) {
		run := a.runs[id]
		run.access.cancel()
		run.access = newScope()
	} else if r := a.config.address(id); r != nil && !r.Paused && r.Primary != "" && a.running(r.Primary) && a.routes[id].ctx != nil {
		a.revoke(id)
		a.restore()
	} else {
		return errUnavailable
	}
	a.modes[id] = mode
	a.revision++
	return nil
}
func needsReview(b binding, cmd string) bool {
	if isRead(b.name) || b.mode == "full" {
		return false
	}
	if b.mode == "auto" && b.name == "request_tool_check" {
		return false
	}
	if b.mode == "auto" && b.name == "request_shell" {
		switch cmd {
		case "$PSVersionTable.PSVersion.ToString()", "[Environment]::Is64BitProcess", "Get-Date -Format o":
			return false
		}
	}
	return true
}
func (a *App) workspace(ctx context.Context, b binding, args M, cmd string) (any, error) {
	root, e := localfs.Validate(b.svc.Root, a.options.Forbidden)
	if e != nil {
		return nil, e
	}
	_, unlock, e := pin(root, b.svc.Identity)
	if e != nil {
		return nil, e
	}
	defer unlock()
	if revoked(b) || ctx.Err() != nil {
		return nil, errStale
	}
	if b.name == "request_tool_check" {
		tools, err := localfs.ToolCheck(ctx, os.Getenv("PATH"))
		if err != nil {
			return nil, errors.New("本机工具检测未完成。")
		}
		return M{"status": "completed", "tools": tools}, nil
	}
	if slices.Contains(drafting, b.name) {
		return a.draftCall(ctx, b, args)
	}
	if !isRead(b.name) {
		a.mu.Lock()
		if a.recovery(b.svc.ID) {
			a.mu.Unlock()
			return nil, errors.New("上次写入未完成，请先在本机处理恢复记录。")
		}
		if b.name == "write_file" {
			defer a.mu.Unlock()
			if revoked(b) || ctx.Err() != nil || b.before == nil {
				return nil, errStale
			}
			if e := a.commitFiles(ctx, b.svc, []fileChange{*b.before}); e != nil {
				return nil, e
			}
			return M{"status": "written", "path": b.before.Path, "bytes": len(b.before.After.Text)}, nil
		}
		a.mu.Unlock()
	}
	if b.name == "request_shell" {
		return runShell(ctx, root, cmd)
	}
	if b.name == "run_skill_script" && b.script != nil {
		return b.script.execute(ctx, root, a.options.Dir)
	}
	return localfs.Call(ctx, root, a.options.Forbidden, b.name, args)
}
