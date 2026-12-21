package winjob

import (
	"bytes"
	"testing"
)

func TestPrefixDrain(t *testing.T) {
	var w prefix
	src := bytes.Repeat([]byte("\xff"), OutputLimit)
	for i := 0; i < 128; i++ {
		n, err := w.Write(src)
		if n != len(src) || err != nil || !bytes.Equal(w.data, src) || w.truncated != (i > 0) {
			t.Fatal("bad prefix or stopped drain")
		}
	}
}
