//go:build windows

package localfs

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"golang.org/x/sys/windows"
)

var (
	errText  = errors.New("只支持不超过 256 KiB 的 UTF-8 文本。")
	errArgs  = errors.New("请核对工具参数。")
	errWrite = errors.New("写入未安全完成，请重新检查目标。")
)

func stringArg(args map[string]any, name string) (string, error) {
	value, ok := args[name].(string)
	if !ok {
		return "", errArgs
	}
	return value, nil
}

func pathArg(args map[string]any) (string, error) {
	if args == nil {
		return ".", nil
	}
	if _, ok := args["path"]; !ok {
		return ".", nil
	}
	return stringArg(args, "path")
}

func checkContext(ctx context.Context) error {
	if ctx == nil || ctx.Err() != nil {
		return errors.New("操作已取消。")
	}
	return nil
}

func readHandle(handle windows.Handle, size int64, limit int) ([]byte, error) {
	if size > int64(limit) {
		return nil, errText
	}
	raw := make([]byte, 0, min(int64(limit)+1, size+1))
	for len(raw) <= limit {
		remaining := limit + 1 - len(raw)
		buffer := make([]byte, remaining)
		var done uint32
		err := windows.ReadFile(handle, buffer, &done, nil)
		if errors.Is(err, windows.ERROR_HANDLE_EOF) || err == nil && done == 0 {
			break
		}
		if err != nil {
			return nil, errText
		}
		raw = append(raw, buffer[:done]...)
	}
	if len(raw) > limit || bytes.IndexByte(raw, 0) >= 0 || !utf8.Valid(raw) {
		return nil, errText
	}
	return raw, nil
}

func readFile(ctx context.Context, t *tree, args map[string]any) (any, error) {
	path, err := pathArg(args)
	if err != nil {
		return nil, err
	}
	full, _, err := t.locate(path, false)
	if err != nil {
		return nil, err
	}
	item, err := openTarget(full, true, false, false, false)
	if err != nil {
		return nil, err
	}
	defer item.close()
	if item.directory() {
		return nil, errors.New("请选择现有文本文件。")
	}
	raw, err := readHandle(item.handle, item.size(), textLimit)
	if err != nil {
		return nil, err
	}
	return map[string]any{"text": string(raw)}, checkContext(ctx)
}

func joinRelative(base, name string) string {
	if base == "" {
		return name
	}
	return base + "/" + name
}

func describe(t *tree, full, relative string, live bool) (map[string]any, error) {
	item, err := openTarget(full, false, false, false, live)
	if err != nil {
		return nil, err
	}
	defer item.close()
	result := map[string]any{"path": relative, "type": "file", "bytes": item.size()}
	if item.directory() {
		result["type"] = "directory"
		result["bytes"] = int64(0)
	}
	if live && !item.directory() {
		result["modified"] = float64(item.info.LastWriteTime.Nanoseconds()) / 1e9
	}
	return result, nil
}

func listFiles(ctx context.Context, t *tree, args map[string]any) (any, error) {
	path, err := pathArg(args)
	if err != nil {
		return nil, err
	}
	base, relative, err := t.locate(path, true)
	if err != nil {
		return nil, err
	}
	entries, err := os.ReadDir(base)
	if err != nil {
		return nil, errPath
	}
	items := []map[string]any{}
	truncated := false
	for index, entry := range entries {
		if err := checkContext(ctx); err != nil {
			return nil, err
		}
		if index >= 2000 || len(items) >= 200 {
			truncated = true
			break
		}
		rel := joinRelative(relative, entry.Name())
		fields, e := relativeParts(rel)
		if e != nil || t.check(fields) != nil {
			continue
		}
		data, e := describe(t, base+`\`+entry.Name(), rel, false)
		if e == nil {
			items = append(items, data)
		}
	}
	return map[string]any{"items": items, "truncated": truncated}, checkContext(ctx)
}

type fileIdentity struct {
	volume   uint32
	fileHigh uint32
	fileLow  uint32
}

func identityOf(item *target) fileIdentity {
	return fileIdentity{item.info.VolumeSerialNumber, item.info.FileIndexHigh, item.info.FileIndexLow}
}

func createDirectory(ctx context.Context, t *tree, args map[string]any) (any, error) {
	path, err := pathArg(args)
	if err != nil || args == nil {
		return nil, errArgs
	}
	full, relative, err := t.locate(path, false)
	if err != nil {
		return nil, err
	}
	item, err := openTarget(full, false, true, false, false)
	if err != nil {
		return nil, err
	}
	if item != nil {
		item.close()
		return nil, errors.New("目标已存在。")
	}
	if err := checkContext(ctx); err != nil {
		return nil, err
	}
	name, err := windows.UTF16PtrFromString(full)
	if err != nil || windows.CreateDirectory(name, nil) != nil {
		return nil, errWrite
	}
	item, err = openTarget(full, false, false, false, false)
	if item != nil {
		item.close()
	}
	if err != nil || item == nil || !item.directory() {
		return nil, errWrite
	}
	return map[string]any{"status": "created", "path": relative}, nil
}

func writeFile(ctx context.Context, t *tree, args map[string]any) (any, error) {
	return writeChecked(ctx, t, args, nil)
}
func writeChecked(ctx context.Context, t *tree, args map[string]any, version *Version) (any, error) {
	path, err := pathArg(args)
	if err != nil || args == nil {
		return nil, errArgs
	}
	content, err := stringArg(args, "content")
	if err != nil || !utf8.ValidString(content) || strings.ContainsRune(content, 0) || len([]byte(content)) > textLimit {
		return nil, errText
	}
	full, relative, err := t.locate(path, false)
	if err != nil {
		return nil, err
	}
	before, err := openTarget(full, version != nil, true, false, false)
	if err != nil {
		return nil, err
	}
	var expected fileIdentity
	if version != nil && version.Exists != (before != nil) {
		before.close()
		return nil, conflict
	}
	if before != nil {
		if before.directory() {
			before.close()
			return nil, errPath
		}
		expected = identityOf(before)
		if version != nil {
			raw, e := readHandle(before.handle, before.size(), textLimit)
			if e != nil || string(raw) != version.Text {
				before.close()
				return nil, conflict
			}
		}
		before.close()
	}
	temporary, err := os.CreateTemp(filepath.Dir(full), ".gateway-tmp-")
	if err != nil {
		return nil, errWrite
	}
	tempName := temporary.Name()
	defer func() {
		temporary.Close()
		if tempName != "" {
			os.Remove(tempName)
		}
	}()
	if _, err = temporary.WriteString(content); err == nil {
		err = temporary.Sync()
	}
	if closeErr := temporary.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return nil, errWrite
	}
	item, err := openTarget(tempName, false, false, false, false)
	if item != nil {
		item.close()
	}
	if err != nil || item == nil || item.directory() {
		return nil, errWrite
	}
	current, err := openTarget(full, version != nil, true, false, false)
	if err != nil {
		return nil, err
	}
	if before == nil {
		if current != nil {
			current.close()
			return nil, errors.New("目标已存在，请重新检查后再写入。")
		}
	} else {
		if current == nil || current.directory() || identityOf(current) != expected {
			if current != nil {
				current.close()
			}
			return nil, errors.New("目录或文件已变化，请重新读取后再提交。")
		}
		if version != nil {
			raw, e := readHandle(current.handle, current.size(), textLimit)
			if e != nil || string(raw) != version.Text {
				current.close()
				return nil, conflict
			}
		}
		current.close()
	}
	if err := checkContext(ctx); err != nil {
		return nil, err
	}
	from, e1 := windows.UTF16PtrFromString(tempName)
	to, e2 := windows.UTF16PtrFromString(full)
	flags := uint32(windows.MOVEFILE_WRITE_THROUGH)
	if before != nil {
		flags |= windows.MOVEFILE_REPLACE_EXISTING
	}
	// A new target uses rename-without-replace, closing the last-check race.
	// Only a previously verified identity is eligible for atomic replacement.
	if e1 != nil || e2 != nil || windows.MoveFileEx(from, to, flags) != nil {
		return nil, errWrite
	}
	tempName = ""
	return map[string]any{"status": "written", "path": relative, "bytes": len([]byte(content))}, nil
}
