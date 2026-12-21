//go:build windows

package localfs

import (
	"bytes"
	"context"
	"errors"
	"unicode/utf8"

	"golang.org/x/sys/windows"
)

const (
	logWindow  = 512 * 1024
	lineLimit  = 4096
	textBudget = 32000
)

func readAt(handle windows.Handle, base, end int64) ([]byte, error) {
	length := end - base
	if length < 0 || length > logWindow {
		return nil, errors.New("读取日志的范围无效。")
	}
	low, high := int32(base), int32(base>>32)
	if _, err := windows.SetFilePointer(handle, low, &high, windows.FILE_BEGIN); err != nil {
		return nil, errors.New("读取中断，请从末尾重试。")
	}
	raw := make([]byte, int(length))
	read := 0
	for read < len(raw) {
		var done uint32
		err := windows.ReadFile(handle, raw[read:], &done, nil)
		if done > 0 {
			read += int(done)
		}
		if err != nil || done == 0 {
			break
		}
	}
	if read != len(raw) {
		return nil, errors.New("读取期间文件发生变化，请从末尾重试。")
	}
	return raw, nil
}

type logRow struct {
	offset int64
	text   string
}

func logRows(raw []byte, base int64) []logRow {
	rows := []logRow{}
	for start := 0; start < len(raw); {
		stop := bytes.IndexByte(raw[start:], '\n')
		if stop < 0 {
			stop = len(raw)
		} else {
			stop += start
		}
		line := bytes.TrimSuffix(raw[start:stop], []byte{'\r'})
		if base+int64(start) == 0 {
			line = bytes.TrimPrefix(line, []byte("\ufeff"))
		}
		rows = append(rows, logRow{base + int64(start), string(line)})
		if stop == len(raw) {
			break
		}
		start = stop + 1
	}
	return rows
}

func clipLine(text string, position int) (string, int, bool) {
	runes := []rune(text)
	if len(runes) <= lineLimit {
		return text, len(runes), false
	}
	start := 0
	if position < 0 {
		start = len(runes) - lineLimit
	} else {
		start = max(0, min(position-lineLimit/2, len(runes)-lineLimit))
	}
	return string(runes[start : start+lineLimit]), lineLimit, true
}

func readLog(ctx context.Context, t *tree, args map[string]any) (any, error) {
	path, err := pathArg(args)
	if err != nil {
		return nil, err
	}
	full, _, err := t.locate(path, false)
	if err != nil {
		return nil, err
	}
	item, err := openTarget(full, true, false, false, true)
	if err != nil {
		return nil, err
	}
	defer item.close()
	if item.directory() {
		return nil, errors.New("请选择 UTF-8 文本文件。")
	}
	size := item.size()
	end := size
	if value, ok := args["before"]; ok {
		end, _ = numberArg(value)
	}
	if end > size {
		return nil, errors.New("文件已缩短，请从末尾重新读取。")
	}
	query := ""
	if _, ok := args["query"]; ok {
		query, _ = stringArg(args, "query")
	}
	lines := int64(60)
	if value, ok := args["lines"]; ok {
		lines, _ = numberArg(value)
	}
	contextLines := int64(4)
	if value, ok := args["context"]; ok {
		contextLines, _ = numberArg(value)
	}
	overlap := int64(0)
	if count := utf8.RuneCountInString(query); query != "" && count > 1 {
		overlap = min(int64(logWindow-4), int64(4*count+2))
	}
	readEnd := min(size, end+overlap)
	base := max(int64(0), readEnd-logWindow)
	raw, err := readAt(item.handle, base, readEnd)
	if err != nil {
		return nil, err
	}
	if bytes.IndexByte(raw, 0) >= 0 {
		return nil, errors.New("仅支持 UTF-8 文本。")
	}
	scanned := len(raw)
	partial := false
	if base != 0 {
		split := bytes.IndexByte(raw[:min(len(raw), 8192)], '\n') + 1
		if query != "" && base+int64(split) >= end {
			split = 0
		}
		if split == 0 {
			partial = true
			for split < 3 && split < len(raw) && !utf8.RuneStart(raw[split]) {
				split++
			}
		}
		base += int64(split)
		raw = raw[split:]
	}
	if !utf8.Valid(raw) {
		i := len(raw) - 1
		for i > 0 && i > len(raw)-utf8.UTFMax && !utf8.RuneStart(raw[i]) {
			i--
		}
		if overlap == 0 || readEnd >= size || utf8.FullRune(raw[i:]) || !utf8.Valid(raw[:i]) {
			return nil, errors.New("仅支持 UTF-8 文本，请检查编码或从末尾重试。")
		}
		raw = raw[:i]
	}
	if err := checkContext(ctx); err != nil {
		return nil, err
	}
	rows := logRows(raw, base)
	cursor := base
	budget := textBudget
	clipped := false
	following := []logRow{}
	hitIndex := -1
	focus := ""
	if query != "" {
		folded := newFoldQuery(query)
		for i := len(rows) - 1; i >= 0; i-- {
			row := rows[i]
			at := folded.match(row.text)
			if at >= 0 {
				prefix := string([]rune(row.text)[:at])
				hitOffset := row.offset + int64(len([]byte(prefix)))
				if row.offset == 0 && bytes.HasPrefix(raw, []byte("\ufeff")) {
					hitOffset += 3
				}
				if hitOffset < end {
					var n int
					var short bool
					focus, n, short = clipLine(row.text, at)
					clipped = short
					budget -= n
					cursor = row.offset
					hitIndex = i
					break
				}
			}
			if contextLines > 0 {
				if int64(len(following)) >= contextLines {
					following = following[1:]
				}
				following = append(following, row)
			}
		}
		if hitIndex < 0 {
			following = nil
		}
	}
	tail := []string{}
	if hitIndex >= 0 {
		tail = append(tail, focus)
		for i := len(following) - 1; i >= 0; i-- {
			line, n, short := clipLine(following[i].text, 0)
			if n > budget/2 {
				clipped = true
				break
			}
			budget -= n
			clipped = clipped || short
			tail = append(tail, line)
		}
	}
	previous := []string{}
	start := len(rows) - 1
	count := lines
	if query != "" {
		start = hitIndex - 1
		count = contextLines
	}
	for i := start; i >= 0 && int64(len(previous)) < count; i-- {
		position := 0
		if query == "" {
			position = -1
		}
		line, n, short := clipLine(rows[i].text, position)
		if n > budget {
			clipped = true
			break
		}
		clipped = clipped || short
		previous = append(previous, line)
		budget -= n
		if query == "" {
			cursor = rows[i].offset
		}
	}
	for left, right := 0, len(previous)-1; left < right; left, right = left+1, right-1 {
		previous[left], previous[right] = previous[right], previous[left]
	}
	var matchIndex any
	if hitIndex >= 0 {
		matchIndex = len(previous)
	}
	var next any
	if cursor != 0 {
		next = cursor
	}
	result := map[string]any{
		"bytes": size, "scanned_bytes": int64(scanned), "next_before": next,
		"lines": append(previous, tail...), "match_index": matchIndex,
		"clipped": clipped || partial && cursor == base, "view": "disk",
	}
	return result, checkContext(ctx)
}
