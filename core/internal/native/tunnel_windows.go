//go:build windows

package native

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"

	"deskpier.local/core/internal/winjob"
	"golang.org/x/sys/windows"
)

type network interface {
	detect(context.Context) (string, error)
	run(context.Context, string, string, func()) error
}
type tailscale struct{}

var errTunnel = errors.New("请检查 Tailscale 是否已连接、Funnel 是否获准，并确认 8443 没有其他转发。")
var dnsName = regexp.MustCompile(`^[a-z0-9][a-z0-9.-]*\.ts\.net$`)

func exePath() string { return filepath.Join(os.Getenv("ProgramFiles"), "Tailscale", "tailscale.exe") }

// Embedding bytes.Buffer also promotes ReaderFrom, bypassing the Write limit
// when os/exec drains a pipe via io.Copy.
type statusBuffer struct{ buf bytes.Buffer }

func (b *statusBuffer) Write(p []byte) (int, error) {
	if len(p)+b.buf.Len() > 4<<20 {
		return 0, errTunnel
	}
	return b.buf.Write(p)
}
func query(ctx context.Context, args ...string) (M, error) {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	if !filepath.IsAbs(exePath()) {
		return nil, errTunnel
	}
	cmd := exec.CommandContext(ctx, exePath(), append(args, "--json")...)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: windows.CREATE_NO_WINDOW}
	cmd.WaitDelay = time.Second
	var data statusBuffer
	cmd.Stdout = &data
	var v M
	if cmd.Run() != nil || json.Unmarshal(data.buf.Bytes(), &v) != nil || v == nil {
		return nil, errTunnel
	}
	return v, nil
}
func (tailscale) detect(ctx context.Context) (string, error) {
	status, e := query(ctx, "status")
	if e != nil || status["BackendState"] != "Running" {
		return "", errTunnel
	}
	self, _ := status["Self"].(M)
	name, _ := self["DNSName"].(string)
	name = strings.ToLower(strings.TrimSuffix(name, "."))
	if !dnsName.MatchString(name) || len(name) > 253 || strings.Contains(name, "..") {
		return "", errTunnel
	}
	return "https://" + name + ":8443", nil
}

// Never change another listener or issue a global 'reset' or 'off'.
func classify(rule M, host, target string) string {
	if rule == nil {
		return "busy"
	}
	keys := map[string]M{}
	for _, k := range []string{"TCP", "Web", "AllowFunnel", "Foreground"} {
		v, ok := rule[k].(M)
		if !ok && rule[k] != nil {
			return "busy"
		}
		keys[k] = v
	}
	count := 0
	for _, v := range keys["Foreground"] {
		child, _ := v.(M)
		switch classify(child, host, target) {
		case "busy":
			return "busy"
		case "ours":
			count++
		}
	}
	_, used := keys["TCP"]["8443"]
	for _, k := range []string{"Web", "AllowFunnel"} {
		for n := range keys[k] {
			if strings.HasSuffix(n, ":8443") {
				if n != host {
					return "busy"
				}
				used = true
			}
		}
	}
	if used {
		tcp, _ := keys["TCP"]["8443"].(M)
		web, _ := keys["Web"][host].(M)
		handlers, _ := web["Handlers"].(M)
		root, _ := handlers["/"].(M)
		proxy, _ := root["Proxy"].(string)
		if tcp["HTTPS"] != true || keys["AllowFunnel"][host] != true || len(handlers) != 1 || strings.TrimSuffix(proxy, "/") != target {
			return "busy"
		}
		count++
	}
	if count == 1 {
		return "ours"
	}
	if count > 1 {
		return "busy"
	}
	return "free"
}
func (ts tailscale) inspect(ctx context.Context, base, target string) (string, error) {
	now, e := ts.detect(ctx)
	if e != nil || now != base {
		return "", errTunnel
	}
	host := strings.TrimPrefix(base, "https://")
	for _, mode := range []string{"serve", "funnel"} {
		v, e := query(ctx, mode, "status")
		if e != nil {
			return "", errTunnel
		}
		status := classify(v, host, target)
		if status == "busy" {
			return "", errTunnel
		}
		if mode == "funnel" {
			return status, nil
		}
		if status != "free" { // Only accept this listener while observing our own live process.
			v, e := query(ctx, "funnel", "status")
			if e != nil || classify(v, host, target) != "ours" {
				return "", errTunnel
			}
			return "ours", nil
		}
	}
	return "", errTunnel
}
func (ts tailscale) run(ctx context.Context, base, target string, ready func()) error {
	if state, e := ts.inspect(ctx, base, target); e != nil || state != "free" {
		return errTunnel
	}
	job, e := winjob.New()
	if e != nil {
		return e
	}
	defer windows.CloseHandle(job)
	in, e := os.Open(os.DevNull)
	if e != nil {
		return e
	}
	defer in.Close()
	out, e := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if e != nil {
		return e
	}
	defer out.Close()
	sink := windows.Handle(out.Fd())
	cmd := exec.Command(exePath(), "funnel", "--https=8443", target)
	cmd.Dir = filepath.Dir(cmd.Path)
	cmd.Env = []string{}
	for k, v := range envMap() {
		cmd.Env = append(cmd.Env, k+"="+v)
	}
	child, e := winjob.Start(ctx, cmd, job, [3]windows.Handle{windows.Handle(in.Fd()), sink, sink}, ctx.Err)
	if e != nil {
		return e
	}
	defer windows.CloseHandle(child)
	deadline := time.Now().Add(20 * time.Second)
	online := false
	pause := 300 * time.Millisecond
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(pause):
		}
		if state, e := windows.WaitForSingleObject(child, 0); e != nil || state != uint32(windows.WAIT_TIMEOUT) {
			return errTunnel
		}
		status, e := ts.inspect(ctx, base, target)
		if e != nil {
			return errTunnel
		}
		if status == "ours" {
			if !online {
				ready()
				online = true
				pause = 6 * time.Second
			}
		} else if online || time.Now().After(deadline) {
			return errTunnel
		}
	}
}
func (a *App) endTunnel(pause bool) {
	if a.tunnel.cancel != nil {
		a.tunnel.cancel()
		a.tunnel = scope{}
	}
	a.networkState = "idle"
	if pause {
		for i, r := range a.config.Addresses {
			a.config.Addresses[i].Paused = true
			a.revoke(r.ID)
		}
	}
}
func (a *App) beginTunnel() error {
	if a.tunnel.cancel != nil || a.config.Public == "" {
		return errTunnel
	}
	g := newScope()
	a.tunnel = g
	a.networkState = "starting"
	a.revision++
	base := a.config.Public
	a.workers.Add(1)
	go func() {
		defer a.workers.Done()
		defer g.cancel()
		_ = a.netctl.run(g.ctx, base, a.Edge, func() {
			a.mu.Lock()
			defer a.mu.Unlock()
			if g.ctx == a.tunnel.ctx {
				a.networkState = "running"
				a.revision++
			}
		})
		a.mu.Lock()
		defer a.mu.Unlock()
		if g.ctx == a.tunnel.ctx {
			a.endTunnel(true)
			a.networkState = "failed"
			a.revision++
		}
	}()
	return nil
}
