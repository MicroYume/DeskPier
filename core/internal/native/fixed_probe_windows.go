//go:build windows

package native

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// Keep only a timestamp and a fixed stage label for the current grant. Never
// retain client identity, headers, URL, method text, arguments or results.
type routeGrant struct {
	scope
	last string
}

func (a *App) observeContact(v *view, stage string) {
	if v.contactID == "" {
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	grant, ok := a.routes[v.contactID]
	if ok && grant.ctx == v.route {
		grant.last = time.Now().Format("15:04:05") + " · " + stage
		a.routes[v.contactID] = grant
	}
}

// Only the endpoint shape produced by tailscale.detect uses DeskPier's
// managed Funnel. Custom reverse proxies have no observable lifecycle here.
func managedBase(base string) bool {
	return strings.HasPrefix(base, "https://") && strings.HasSuffix(base, ":8443") && dnsName.MatchString(strings.TrimSuffix(strings.TrimPrefix(base, "https://"), ":8443"))
}

// Exercise the actual capability listener, not the per-service bearer URL.
// Dial our own loopback listener only. The public name is just a Host header;
// no DNS, redirect, proxy, clipboard, tool execution or credential export.
func (a *App) probeAddress(parent context.Context, x action) (M, error) {
	a.mu.Lock()
	if x.Revision != a.revision {
		a.mu.Unlock()
		return nil, errStale
	}
	r := a.config.address(x.ID)
	if r == nil {
		a.mu.Unlock()
		return nil, errInvalid
	}
	if r.Paused {
		a.mu.Unlock()
		return nil, errors.New("固定地址已暂停，请先启用。")
	}
	grant, ok := a.routes[r.ID]
	if !ok || r.Primary != "" && !a.running(r.Primary) {
		a.mu.Unlock()
		return nil, errors.New("固定地址未就绪，请先启动主要工作区并核对授权。")
	}
	endpoint := a.Edge + "/" + r.Slug + "/" + r.Key
	base := a.config.Public
	forward := "external"
	if base == "" {
		forward = "local"
	} else if managedBase(base) {
		forward = a.networkState
	}
	a.mu.Unlock()
	ctx, cancel := context.WithTimeout(parent, 5*time.Second)
	defer cancel()
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	var count int
	for _, step := range []struct {
		label, body  string
		expected, id int
	}{
		{"地址探测", "", 200, 0},
		{"初始化", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"DeskPier check","version":"1"}}}`, 200, 1},
		{"初始化确认", `{"jsonrpc":"2.0","method":"notifications/initialized"}`, 202, 0},
		{"读取工具清单", `{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}`, 200, 2},
	} {
		method := http.MethodPost
		if step.body == "" {
			method = http.MethodHead
		}
		req, err := http.NewRequestWithContext(ctx, method, endpoint, strings.NewReader(step.body))
		if err != nil {
			return nil, errInvalid
		}
		if base != "" {
			req.Host = strings.TrimPrefix(base, "https://")
			req.Header.Set("Origin", "https://gemini.google.com")
		}
		req.Header.Set("X-DeskPier-Probe", "1")
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
		res, err := client.Do(req)
		if err != nil {
			return nil, fmt.Errorf("%s失败，请检查网关的固定地址端口。", step.label)
		}
		if res.StatusCode != step.expected {
			res.Body.Close()
			return nil, fmt.Errorf("%s失败（HTTP %d），请检查地址和服务状态。", step.label, res.StatusCode)
		}
		var reply struct {
			ID      int             `json:"id"`
			Version string          `json:"jsonrpc"`
			Error   json.RawMessage `json:"error"`
			Result  *struct {
				ProtocolVersion string     `json:"protocolVersion"`
				Tools           []struct{} `json:"tools"`
			} `json:"result"`
		}
		if step.id != 0 {
			err = json.NewDecoder(io.LimitReader(res.Body, 16<<20)).Decode(&reply)
		}
		res.Body.Close()
		if step.id != 0 {
			if err != nil || reply.Version != "2.0" || reply.ID != step.id || reply.Error != nil || reply.Result == nil ||
				(step.id == 1 && reply.Result.ProtocolVersion == "") || (step.id == 2 && reply.Result.Tools == nil) {
				return nil, fmt.Errorf("%s失败，MCP 响应无效。", step.label)
			}
			count = len(reply.Result.Tools)
		}
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.revision != x.Revision || grant.ctx.Err() != nil {
		return nil, errStale
	}
	result := M{"forward": forward, "count": count}
	if last := a.routes[x.ID].last; last != "" {
		result["last"] = last
	}
	return result, nil
}
