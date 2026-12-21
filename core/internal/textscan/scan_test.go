package textscan

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"io"
	"reflect"
	"strings"
	"testing"
)

func TestSearchLineNumbersAndCharacterOffsets(t *testing.T) {
	rows := []string{"one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven"}
	endings := []string{"\r\n", "\r", "\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\u0085", "\u2028", "\u2029"}
	var buf bytes.Buffer
	for i, r := range rows {
		buf.WriteString(r + endings[i])
	}
	buf.WriteString(strings.Repeat("🌼", 100) + "错AbC" + strings.Repeat("后", 300) + "\r\n错abc\n错abc")
	hits, ok := search(buf.Bytes(), []byte("错ABC"), 2)
	want := []hit{{12, strings.Repeat("🌼", 70) + "错AbC" + strings.Repeat("后", 176)}, {13, "错abc"}}
	if !ok || !reflect.DeepEqual(hits, want) {
		t.Fatal(hits)
	}
	if hits, ok = search(buf.Bytes(), []byte("one\r"), 100); !ok || len(hits) != 0 {
		t.Fatal("crossed line")
	}
}

func TestLogLatestRowFirstOccurrenceAndBudget(t *testing.T) {
	raw := []byte("\ufefffirst\r\nError old\n\n错误ERROR" + strings.Repeat("过", 6000) + "error\r\nend\n")
	got, status := logPage(raw, request{N: len(raw), End: int64(len(raw)), Size: int64(len(raw)), Query: "eRRoR", Context: 1})
	if status != "ok" || !got.Clipped || got.Match == nil || *got.Match != 1 || got.Next != int64(bytes.Index(raw, []byte("错误"))) || !reflect.DeepEqual(got.Lines, []string{"", "错误ERROR" + strings.Repeat("过", 4089), "end"}) {
		t.Fatal("wrong focus or cursor")
	}
	raw = []byte(strings.Repeat(strings.Repeat("甲", 4100)+"X\n", 10))
	got, status = logPage(raw, request{End: int64(len(raw)), Lines: 200})
	if status != "ok" || !got.Clipped || len(got.Lines) != 7 || got.Next != 3*(4100*3+2) || got.Lines[0] != strings.Repeat("甲", 4095)+"X" {
		t.Fatal("tail clipping")
	}
}

func TestLogOverlapAndInvalidUTF8(t *testing.T) {
	for _, tc := range []struct {
		raw      string
		end      int64
		expected []string
		status   string
	}{
		{"\ufeffAbc\r\n", 3, []string{}, "ok"}, {"\ufeffAbc\r\n", 4, []string{"Abc"}, "ok"},
		{"abc\nabc", 4, []string{"abc"}, "ok"}, {"abc\n\xe4\xb8", 1, []string{"abc"}, "ok"},
		{"abc\n\xff", 1, nil, "encoding"}, {"abc\n\xe0\x80", 1, nil, "encoding"}, {"abc\n\xff\xe4", 1, nil, "encoding"},
		{"İı", 1, nil, "compat"},
	} {
		got, status := logPage([]byte(tc.raw), request{Query: "abc", End: tc.end, N: len(tc.raw), Size: 100})
		if status != tc.status || (status == "ok" && (!reflect.DeepEqual(got.Lines, tc.expected) || got.Next >= tc.end)) {
			t.Fatalf("%q: %s %+v", tc.raw, status, got)
		}
	}
	raw := []byte("abc\xe4")
	if _, status := logPage(raw, request{Query: "abc", End: 1, N: 4, Size: 4}); status != "encoding" {
		t.Fatal("discarded invalid EOF")
	}
}

func TestScanProtocolOrderingAndIsolation(t *testing.T) {
	input := `{"id":1,"op":"search","query":"abc","limit":2,"n":10}` + "\nsecret Abc" + `{"id":2,"op":"log","n":3,"lines":2,"end":3,"size":3}` + "\ntwo"
	var out bytes.Buffer
	if err := Serve(strings.NewReader(input), &out); err != nil {
		t.Fatal(err)
	}
	for i := 1; i <= 2; i++ {
		var n uint32
		if binary.Read(&out, binary.BigEndian, &n) != nil || n > 256<<10 {
			t.Fatal("size")
		}
		r := reply{}
		if json.Unmarshal(out.Next(int(n)), &r) != nil || r.ID != uint64(i) || r.Status != "ok" {
			t.Fatal(i, r)
		}
		if i == 1 && (r.Hits == nil || (*r.Hits)[0].Text != "secret Abc" || r.Page != nil) {
			t.Fatal("search reply")
		}
		if i == 2 && (r.Hits != nil || !reflect.DeepEqual(r.Page.Lines, []string{"two"})) {
			t.Fatal("second reply")
		}
	}
	if out.Len() != 0 {
		t.Fatal("extra output")
	}
	if err := Serve(strings.NewReader(input+input), io.Discard); err == nil {
		t.Fatal("accepted reused id")
	}
}

func TestRejectMalformedFramesWithoutPayload(t *testing.T) {
	for _, frame := range []string{
		`{"id":1,"op":"shell"}` + "\n", `{"id":1,"op":"search","query":"abc","n":-1,"limit":1}` + "\n",
		`{"id":1,"op":"search","query":"a","n":262145,"limit":1}` + "\n", `{"id":1,"op":"search","query":"a","limit":101}` + "\n",
		`{"id":1,"op":"search","query":"a","n":2,"limit":1}` + "\nx", `{"id":1,"op":"search","query":"a","n":2,"limit":1}` + "\nx\x00",
		`{"id":1,"op":"search","query":"a","limit":2,"path":"private"}` + "\n", `{"id":1,"op":"log","size":100,"end":101,"lines":1}` + "\n",
		`{"id":1,"op":"log","n":1,"size":1,"end":1,"lines":1,"base":1}` + "\nx", strings.Repeat("x", 16384),
	} {
		var out bytes.Buffer
		if err := Serve(strings.NewReader(frame), &out); err == nil || out.Len() != 0 {
			t.Fatalf("invalid frame accepted (%d bytes)", len(frame))
		}
	}
}
