//go:build windows

package native

import (
	"io"
	"net/http/httptest"
	"strings"
	"testing"
)

type afterRead struct {
	io.Reader
	done func()
}

func (r *afterRead) Close() error {
	if f := r.done; f != nil {
		r.done = nil
		f()
	}
	return nil
}

func TestSlowRequestCannotListRevokedTools(t *testing.T) {
	a := boot(t, t.TempDir())
	id, _ := workspaceID(t, a, "sample")
	cred := do(t, a, "copy", M{"id": id})
	req := httptest.NewRequest("POST", cred["url"].(string), strings.NewReader(`{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}`))
	req.Header.Set("Authorization", "Bearer "+cred["token"].(string))
	req.Header.Set("Content-Type", "application/json")
	req.Body = &afterRead{req.Body, func() { do(t, a, "rotate", M{"id": id}) }}
	w := httptest.NewRecorder()
	a.transport(false).ServeHTTP(w, req)
	if w.Code < 400 || strings.Contains(w.Body.String(), "read_file") {
		t.Fatal("stale catalog delivered")
	}
}
func TestStatusBufferBound(t *testing.T) {
	var data statusBuffer
	_, err := io.Copy(&data, io.LimitReader(strings.NewReader(strings.Repeat("x", 5<<20)), 5<<20))
	if err == nil {
		t.Fatal("limit bypass")
	}
}
