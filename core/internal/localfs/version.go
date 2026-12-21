//go:build windows

package localfs

import (
	"context"
	"errors"
	"golang.org/x/sys/windows"
	"strings"
)

// Version distinguishes an absent file from an existing empty file. Text is
// never returned in tool metadata and never persisted outside DPAPI storage.
type Version struct {
	Exists bool   `json:"exists"`
	Text   string `json:"text"`
}

var conflict = errors.New("文件在预览后发生了变化，请重新检查。")

func (t *tree) snapshot(path string) (Version, error) {
	full, _, e := t.locate(path, false)
	if e != nil {
		return Version{}, e
	}
	f, e := openTarget(full, true, true, false, false)
	if e != nil || f == nil {
		return Version{}, e
	}
	defer f.close()
	if f.directory() {
		return Version{}, errPath
	}
	buf, e := readHandle(f.handle, f.size(), textLimit)
	if e != nil {
		return Version{}, e
	}
	return Version{true, string(buf)}, nil
}
func Snapshot(root string, forbidden []string, path string) (Version, error) {
	clean, e := Validate(root, forbidden)
	if e != nil {
		return Version{}, e
	}
	t, e := openTree(clean)
	if e != nil {
		return Version{}, e
	}
	defer t.close()
	return t.snapshot(path)
}

// Replace is used only for a previously inspected text snapshot. Deletion
// is restricted to undo of a newly created file, by verified handle, with
// no path-based delete after closing that handle.
func Replace(ctx context.Context, root string, forbidden []string, path string, before, after Version) error {
	if e := checkContext(ctx); e != nil {
		return e
	}
	clean, e := Validate(root, forbidden)
	if e != nil {
		return e
	}
	t, e := openTree(clean)
	if e != nil {
		return e
	}
	defer t.close()
	if after.Exists {
		_, e := writeChecked(ctx, t, map[string]any{"path": path, "content": after.Text}, &before)
		return e
	}
	if !before.Exists || strings.TrimSpace(path) == "" {
		return errPath
	}
	full, _, e := t.locate(path, false)
	if e != nil {
		return e
	}
	item, e := openWithAccess(full, windows.GENERIC_READ|windows.DELETE, false, false, false)
	if e != nil {
		return e
	}
	defer item.close()
	if item.directory() {
		return errPath
	}
	raw, e := readHandle(item.handle, item.size(), textLimit)
	if e != nil || string(raw) != before.Text {
		return conflict
	}
	if e := checkContext(ctx); e != nil {
		return e
	}
	flag := byte(1)
	if windows.SetFileInformationByHandle(item.handle, windows.FileDispositionInfo, &flag, 1) != nil {
		return errWrite
	}
	return nil
}
