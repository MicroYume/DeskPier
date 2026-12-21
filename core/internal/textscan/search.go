// Package textscan processes bounded byte windows supplied by the trusted host.
// It never resolves a path, opens a file or sees the workspace credentials.
package textscan

import (
	"bytes"
	"unicode/utf8"
)

type hit struct {
	Line int    `json:"line"`
	Text string `json:"text"`
}

// The two tools have different Unicode semantics (str.casefold and re.I).
// Fold ASCII in a byte-aligned copy. Outside known uncased ranges let the
// host apply its exact Unicode rules to the same in-memory snapshot.
func fold(src []byte) ([]byte, bool) {
	dst := src
	copied := false
	for i := 0; i < len(dst); {
		c := dst[i]
		if c < utf8.RuneSelf {
			if 'A' <= c && c <= 'Z' {
				if !copied {
					dst = bytes.Clone(src)
					copied = true
				}
				dst[i] += 'a' - 'A'
			}
			i++
			continue
		}
		r, n := utf8.DecodeRune(dst[i:])
		switch {
		case r >= 0x3000 && r <= 0x9fff, r >= 0xac00 && r <= 0xd7a3,
			r >= 0x2000 && r <= 0x206f, r >= 0x1f300 && r <= 0x1faff,
			r >= 0xff01 && r <= 0xff20, r >= 0xff5b && r <= 0xff65,
			r == 0xfeff, r == 0x85, r == 0xfe0f, r == 0xa0:
			i += n
		default:
			return nil, false
		}
	}
	return dst, true
}

// Move from a known character boundary without turning a huge line into a
// second, potentially much larger, []rune allocation.
func move(line []byte, pos, count int) int {
	for ; count < 0 && pos > 0; count++ {
		_, n := utf8.DecodeLastRune(line[:pos])
		pos -= n
	}
	for ; count > 0 && pos < len(line); count-- {
		_, n := utf8.DecodeRune(line[pos:])
		pos += n
	}
	return pos
}

func search(raw, query []byte, limit int) ([]hit, bool) {
	word, ok := fold(query)
	if !ok {
		return nil, false
	}
	lower, ok := fold(raw)
	if !ok {
		return nil, false
	}
	hits := []hit{}
	if !bytes.Contains(lower, word) {
		return hits, true
	}
	start, line := 0, 1
	add := func(stop int) {
		if at := bytes.Index(lower[start:stop], word); at >= 0 {
			// The legacy snippet is measured in characters, not UTF-8 bytes.
			row := raw[start:stop]
			hits = append(hits, hit{line, string(row[move(row, at, -70):move(row, at, 180)])})
		}
	}
	// Python splitlines() includes the C0 record separators and three
	// Unicode boundaries. CRLF counts once, with no phantom final line.
	for i := 0; i < len(raw); {
		c := raw[i]
		width := 1
		switch c {
		case '\r':
			if i+1 < len(raw) && raw[i+1] == '\n' {
				width = 2
			}
		case '\n', '\v', '\f', 0x1c, 0x1d, 0x1e:
		case 0xc2, 0xe2:
			r, n := utf8.DecodeRune(raw[i:])
			if r != 0x85 && r != 0x2028 && r != 0x2029 {
				i += n
				continue
			}
			width = n
		default:
			i++
			continue
		}
		add(i)
		if len(hits) == limit {
			return hits, true
		}
		line++
		i += width
		start = i
	}
	if start < len(raw) {
		add(len(raw))
	}
	return hits, true
}
