//go:build windows

package localfs

import (
	"context"
	"path/filepath"
	"strings"
	"unicode/utf8"

	"golang.org/x/sys/windows"
)

// ToolCheck reports presence only. Never consult PATHEXT, the current directory,
// workspace ignore files or a shell; never run a program to check its version.
func ToolCheck(ctx context.Context, path string) (map[string]bool, error) {
	files := map[string]string{
		"python": "python.exe", "node": "node.exe", "npm": "npm.cmd",
		"git": "git.exe", "pwsh": "pwsh.exe", "uv": "uv.exe",
	}
	found := make(map[string]bool, len(files))
	for key := range files {
		found[key] = false
	}
	if !utf8.ValidString(path) || utf8.RuneCountInString(path) > 32767 {
		return nil, errPath
	}
	seen := map[string]bool{}
	for i, value := range filepath.SplitList(path) {
		if i >= 256 || len(seen) >= 64 {
			break
		}
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		dir, err := absolute(value)
		if err != nil || len(dir) <= 3 || strings.Count(dir, `\`) > 48 || seen[strings.ToLower(dir)] {
			continue
		}
		seen[strings.ToLower(dir)] = true
		pins, err := pinDirectory(dir)
		if err != nil {
			continue
		}
		for key, name := range files {
			if found[key] {
				continue
			}
			item, err := openTarget(filepath.Join(dir, name), false, false, true, true)
			if err == nil {
				found[key] = !item.directory() && item.info.FileAttributes&windows.FILE_ATTRIBUTE_DEVICE == 0
				item.close()
			}
		}
		pins.close()
	}
	return found, ctx.Err()
}
