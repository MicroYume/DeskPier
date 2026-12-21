//go:build windows

package native

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"
)

func TestTunnelRules(t *testing.T) {
	host := "example.invalid:8443"
	target := "http://127.0.0.1:9999"
	good := M{"TCP": M{"8443": M{"HTTPS": true}}, "AllowFunnel": M{host: true}, "Web": M{host: M{"Handlers": M{"/": M{"Proxy": target}}}}}
	for _, tc := range []struct {
		v    M
		want string
	}{{M{}, "free"}, {M{"TCP": M{"8443": M{}}}, "busy"}, {good, "ours"}, {M{"Foreground": M{"1": good}}, "ours"}, {M{"Foreground": M{"1": good, "2": good}}, "busy"}, {M{"Web": M{"others.invalid:8443": true}}, "busy"}, {M{"AllowFunnel": []string{}}, "busy"}} {
		if got := classify(tc.v, host, target); got != tc.want {
			t.Fatalf("got %s want %s", got, tc.want)
		}
	}
}
func TestTunnelLifecycle(t *testing.T) {
	a := boot(t, t.TempDir())
	a.mu.Lock()
	a.netctl = &stubTunnel{make(chan struct{})}
	stub := a.netctl.(*stubTunnel)
	a.mu.Unlock()
	do(t, a, "public", M{"url": "https://example.invalid:8443"})
	do(t, a, "save-address", M{"name": "test", "services": []string{"demo"}})
	id := state(t, a)["addresses"].([]any)[0].(M)["id"]
	do(t, a, "resume-address", M{"id": id})
	do(t, a, "tunnel-start", M{})
	waitState(t, a, func(v M) bool { return v["tunnel"] == "running" })
	close(stub.fail)
	snap := waitState(t, a, func(v M) bool { return v["tunnel"] == "failed" })
	if snap["addresses"].([]any)[0].(M)["active"] == true || strings.Contains(asJSON(snap), "private details") {
		t.Fatal("failed tunnel retained access or leaked diagnostics")
	}
}

type stubTunnel struct{ fail chan struct{} }

func (s *stubTunnel) detect(context.Context) (string, error) {
	return "https://example.invalid:8443", nil
}
func (s *stubTunnel) run(ctx context.Context, _, _ string, ready func()) error {
	ready()
	select {
	case <-s.fail:
		return errors.New("private details")
	case <-ctx.Done():
		return nil
	case <-time.After(6 * time.Second):
		return errors.New("test timeout")
	}
}
