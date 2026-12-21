package textscan

import (
	"bytes"
	"slices"
	"unicode/utf8"
)

const (
	window    = 512 << 10
	lineLimit = 4096
	budget    = 32000
)

type page struct {
	Next    int64    `json:"next"`
	Lines   []string `json:"lines"`
	Match   *int     `json:"match_index"`
	Clipped bool     `json:"clipped"`
}

func clip(line []byte, pos int) (string, int, bool) {
	n := utf8.RuneCount(line)
	if n <= lineLimit {
		return string(line), n, false
	}
	if pos < 0 {
		return string(line[move(line, len(line), -lineLimit):]), lineLimit, true
	}
	start := move(line, pos, -lineLimit/2)
	end := move(line, start, lineLimit)
	if end == len(line) {
		start = move(line, end, -lineLimit)
	}
	return string(line[start:end]), lineLimit, true
}

func lineAt(raw []byte, start int, base int64) ([]byte, int) {
	stop := bytes.IndexByte(raw[start:], '\n')
	if stop < 0 {
		stop = len(raw)
	} else {
		stop += start
	}
	line := bytes.TrimSuffix(raw[start:stop], []byte{'\r'})
	if base == 0 && start == 0 {
		line = bytes.TrimPrefix(line, []byte("\ufeff"))
	}
	return line, min(stop+1, len(raw))
}

// A query window may extend beyond the logical cursor. Only the start
// of a hit belongs to a page; multiple occurrences in a row count once.
func logPage(raw []byte, q request) (*page, string) {
	base := q.Base
	partial := false
	if base != 0 {
		skip := bytes.IndexByte(raw[:min(len(raw), 8192)], '\n') + 1
		if q.Query != "" && base+int64(skip) >= q.End {
			skip = 0
		}
		if skip == 0 {
			partial = true
			for skip < 3 && skip < len(raw) && !utf8.RuneStart(raw[skip]) {
				skip++
			}
		}
		base += int64(skip)
		raw = raw[skip:]
	}
	if !utf8.Valid(raw) {
		// Trim only an unfinished final rune in a bounded look-ahead.
		i := len(raw) - 1
		for i > 0 && i > len(raw)-utf8.UTFMax && !utf8.RuneStart(raw[i]) {
			i--
		}
		if utf8.RuneCountInString(q.Query) < 2 || q.Base+int64(q.N) >= q.Size || utf8.FullRune(raw[i:]) || !utf8.Valid(raw[:i]) {
			return nil, "encoding"
		}
		raw = raw[:i]
	}
	result := &page{Next: base, Lines: []string{}}
	remaining, stop, count := budget, len(raw), q.Lines
	var tail []string
	if q.Query != "" {
		query, ok := fold([]byte(q.Query))
		if !ok {
			return nil, "compat"
		}
		lower, ok := fold(raw)
		if !ok {
			return nil, "compat"
		}
		upper := min(len(raw), int(q.End-base)+len(query)-1)
		origin := 0
		if base == 0 && bytes.HasPrefix(raw, []byte("\ufeff")) {
			origin = 3
		}
		at := -1
		if upper > origin {
			at = bytes.LastIndex(lower[origin:upper], query)
		}
		if at < 0 {
			result.Clipped = partial
			return result, "ok"
		}
		at += origin
		stop = bytes.LastIndexByte(raw[:at], '\n') + 1
		result.Next = base + int64(stop)
		focus, next := lineAt(raw, stop, base)
		first := max(origin, stop)
		pos := bytes.Index(lower[first:at+len(query)], query)
		text, n, short := clip(focus, pos)
		tail = append(tail, text)
		remaining -= n
		result.Clipped = short
		for i := 0; i < q.Context && next < len(raw); i++ {
			var line []byte
			line, next = lineAt(raw, next, base)
			text, n, short = clip(line, 0)
			if n > remaining/2 {
				result.Clipped = true
				break
			}
			result.Clipped = result.Clipped || short
			remaining -= n
			tail = append(tail, text)
		}
		count = q.Context
	}
	for stop > 0 && len(result.Lines) < count {
		end := stop
		if raw[end-1] == '\n' {
			end--
		}
		start := bytes.LastIndexByte(raw[:end], '\n') + 1
		line, _ := lineAt(raw[:stop], start, base)
		pos := -1
		if q.Query != "" {
			pos = 0
		}
		text, n, short := clip(line, pos)
		if n > remaining {
			result.Clipped = true
			break
		}
		result.Clipped = result.Clipped || short
		result.Lines = append(result.Lines, text)
		remaining -= n
		stop = start
		if q.Query == "" {
			result.Next = base + int64(start)
		}
	}
	slices.Reverse(result.Lines)
	if len(tail) > 0 {
		index := len(result.Lines)
		result.Match = &index
		result.Lines = append(result.Lines, tail...)
	}
	result.Clipped = result.Clipped || (partial && result.Next == base)
	return result, "ok"
}
