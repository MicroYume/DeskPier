package textscan

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"unicode/utf8"
)

var invalid = errors.New("invalid scan frame")

type request struct {
	ID      uint64 `json:"id"`
	Op      string `json:"op"`
	N       int    `json:"n"`
	Query   string `json:"query"`
	Limit   int    `json:"limit"`
	Base    int64  `json:"base"`
	End     int64  `json:"end"`
	Size    int64  `json:"size"`
	Lines   int    `json:"lines"`
	Context int    `json:"context"`
}

type reply struct {
	ID     uint64 `json:"id"`
	Status string `json:"status"`
	Hits   *[]hit `json:"hits,omitempty"`
	Page   *page  `json:"page,omitempty"`
}

func (q request) valid() bool {
	if q.N < 0 || q.N > window {
		return false
	}
	chars := utf8.RuneCountInString(q.Query)
	switch q.Op {
	case "search":
		return chars >= 1 && chars <= 2048 && q.N <= window/2 && q.Limit >= 1 && q.Limit <= 100 &&
			q.Base == 0 && q.End == 0 && q.Size == 0 && q.Lines == 0 && q.Context == 0
	case "log":
		if chars > 128 || strings.ContainsAny(q.Query, "\r\n\x00") || q.Limit != 0 ||
			q.Lines < 1 || q.Lines > 200 || q.Context < 0 || q.Context > 20 || q.End < 0 || q.End > q.Size {
			return false
		}
		extra := int64(0)
		if chars > 1 {
			extra = min(q.Size-q.End, int64(chars*4+2))
		}
		end := q.End + extra
		return q.Base == max(0, end-window) && int64(q.N) == end-q.Base
	}
	return false
}

func perform(q request, raw []byte) reply {
	r := reply{ID: q.ID, Status: "ok"}
	if q.Op == "log" {
		r.Page, r.Status = logPage(raw, q)
	} else if !utf8.Valid(raw) {
		r.Status = "encoding"
	} else if hits, ok := search(raw, []byte(q.Query), q.Limit); ok {
		r.Hits = &hits
	} else {
		r.Status = "compat"
	}
	return r
}

// Serve accepts only ordered frames on the parent pipe: one small JSON
// header, then exactly n bytes. No file names, subprocesses or RPC methods.
func Serve(in io.Reader, out io.Writer) error {
	src := bufio.NewReaderSize(in, 16<<10)
	for id := uint64(1); ; id++ {
		line, err := src.ReadSlice('\n')
		if err == io.EOF && len(line) == 0 {
			return nil
		}
		if err != nil || !utf8.Valid(line) || !json.Valid(line) {
			return invalid
		}
		var q request
		d := json.NewDecoder(bytes.NewReader(line))
		d.DisallowUnknownFields()
		if d.Decode(&q) != nil || q.ID != id || !q.valid() {
			return invalid
		}
		clear(line)
		raw := make([]byte, q.N)
		if _, err = io.ReadFull(src, raw); err != nil || bytes.IndexByte(raw, 0) >= 0 {
			return invalid
		}
		r := perform(q, raw)
		clear(raw)
		data, err := json.Marshal(r)
		if err != nil || len(data) > 256<<10 {
			return invalid
		}
		if err = binary.Write(out, binary.BigEndian, uint32(len(data))); err != nil {
			return err
		}
		if n, err := out.Write(data); err != nil || n != len(data) {
			return io.ErrShortWrite
		}
		clear(data)
	}
}
