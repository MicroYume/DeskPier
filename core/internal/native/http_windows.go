//go:build windows

package native

import (
	"bytes"
	"context"
	"embed"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

//go:embed ui/*
var assets embed.FS

type control struct{ Panel, Key string }

// Control authenticates to the existing process without putting a reusable
// secret in argv, the browser history or an HTTP request URI.
func Control(dir, op string) (string, error) {
	var c control
	if read(filepath.Join(dir, "control.dpapi"), &c) != nil {
		return "", errUnavailable
	}
	u, e := url.Parse(c.Panel)
	if e != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.Port() == "" || u.User != nil || c.Panel != "http://"+u.Host {
		return "", errInvalid
	}
	if op != "ticket" && op != "shutdown" {
		return "", errInvalid
	}
	req, _ := http.NewRequest("POST", c.Panel+"/api/action", strings.NewReader(asJSON(M{"action": op})))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-DeskPier", c.Key)
	tr := &http.Transport{DisableKeepAlives: true}
	defer tr.CloseIdleConnections()
	client := &http.Client{Timeout: 4 * time.Second, Transport: tr, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	res, err := client.Do(req)
	if err != nil {
		return "", errUnavailable
	}
	defer res.Body.Close()
	var out M
	if res.StatusCode != 200 || json.NewDecoder(io.LimitReader(res.Body, 1024)).Decode(&out) != nil {
		return "", errUnavailable
	}
	if op == "shutdown" {
		return "", nil
	}
	ticket, _ := out["ticket"].(string)
	if len(ticket) != 43 || !slugRE.MatchString("k"+ticket) {
		return "", errUnavailable
	}
	return c.Panel + "/#" + ticket, nil
}
func reply(w http.ResponseWriter, status int, data any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(data)
}
func prune(m map[string]time.Time) {
	for k, until := range m {
		if !time.Now().Before(until) {
			delete(m, k)
		}
	}
}
func (a *App) ticket() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	prune(a.tickets)
	if len(a.tickets) >= 32 {
		return ""
	}
	key := secret()
	a.tickets[key] = time.Now().Add(time.Minute)
	return key
}
func (a *App) OpenURL() string { return a.Panel + "/#" + a.ticket() }
func (a *App) authorized(key string, redeem bool) (string, bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	prune(a.tickets)
	prune(a.clients)
	if redeem {
		if _, ok := a.tickets[key]; !ok || len(a.clients) >= 64 {
			return "", false
		}
		delete(a.tickets, key)
		k := secret()
		a.clients[k] = time.Now().Add(12 * time.Hour)
		return k, true
	}
	_, ok := a.clients[key]
	return "", ok || equal(key, a.Key)
}
func safeHeaders(w http.ResponseWriter) {
	h := w.Header()
	h.Set("Cache-Control", "no-store")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("X-Frame-Options", "DENY")
	h.Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
}
func (a *App) panel(w http.ResponseWriter, r *http.Request) {
	safeHeaders(w)
	origin := r.Header.Get("Origin")
	if "http://"+r.Host != a.Panel || r.URL.RawQuery != "" || r.URL.RawPath != "" || origin != "" && origin != a.Panel || len(r.Header.Values("Origin")) > 1 || r.Header.Get("X-Forwarded-For") != "" || r.Header.Get("Forwarded") != "" {
		w.WriteHeader(403)
		return
	}
	path := r.URL.Path
	if r.Method == "GET" && (path == "/" || path == "/panel.js" || path == "/overview.js" || path == "/panel.css") {
		if path == "/" {
			path = "/index.html"
		}
		raw, err := assets.ReadFile("ui" + path)
		if err != nil {
			w.WriteHeader(404)
			return
		}
		w.Header().Set("Content-Type", map[string]string{"/index.html": "text/html; charset=utf-8", "/overview.js": "text/javascript; charset=utf-8", "/panel.js": "text/javascript; charset=utf-8", "/panel.css": "text/css; charset=utf-8"}[path])
		w.Write(raw)
		return
	}
	if path != "/api/session" && path != "/api/state" && path != "/api/action" {
		w.WriteHeader(404)
		return
	}
	key := r.Header.Get("X-DeskPier")
	redeem := path == "/api/session" && r.Method == "POST"
	session, ok := a.authorized(key, redeem)
	if !ok {
		w.WriteHeader(403)
		return
	}
	if redeem {
		reply(w, 200, M{"key": session})
		return
	}
	if path == "/api/state" && r.Method == "GET" {
		reply(w, 200, a.snapshot())
		return
	}
	if path != "/api/action" || r.Method != "POST" {
		w.WriteHeader(404)
		return
	}
	v, _, _ := strings.Cut(r.Header.Get("Content-Type"), ";")
	if v != "application/json" {
		w.WriteHeader(415)
		return
	}
	raw, e := io.ReadAll(http.MaxBytesReader(w, r.Body, 2*maxConfig))
	var x action
	if e != nil || strict(raw, &x) != nil {
		reply(w, 400, M{"error": errInvalid.Error()})
		return
	}
	if x.Action == "ticket" && equal(key, a.Key) {
		reply(w, 200, M{"ticket": a.ticket()})
		return
	}
	if x.Action == "tunnel-detect" {
		base, e := a.netctl.detect(r.Context())
		if e != nil {
			reply(w, 400, M{"error": errTunnel.Error()})
			return
		}
		reply(w, 200, M{"url": base})
		return
	}
	var out M
	switch x.Action {
	case "probe-address":
		out, e = a.probeAddress(r.Context(), x)
	case "probe":
		out, e = a.probeLocal(r.Context(), x)
	case "copy-public-address", "copy-local-address":
		// Reuse the authenticated revision check. Never let an absent public
		// base silently turn a public copy into a loopback credential.
		public := x.Action == "copy-public-address"
		x.Action = "copy-address"
		out, e = a.apply(x)
		if e == nil {
			u, err := url.Parse(out["url"].(string))
			if err != nil || public && u.Scheme != "https" {
				e = errors.New("请先在连接设置中配置公网 HTTPS 域名。")
			} else if !public {
				out = M{"url": a.Edge + u.EscapedPath()}
			}
		}
	case "pick-folder":
		out, e = a.chooseFolder(r.Context(), x)
	case "preview-codex", "import-codex", "preview-json", "import-json":
		out, e = a.importServices(r.Context(), key, x)
	case "scan-local", "import-local":
		out, e = a.scanSkills(r.Context(), key, x)
	default:
		out, e = a.apply(x)
	}
	if e != nil {
		status := 400
		if errors.Is(e, errStale) {
			status = 409
		}
		reply(w, status, M{"error": e.Error()})
		return
	}
	reply(w, 200, out)
}

type binding struct {
	svc                    Service
	run                    *serviceRun
	access, route, request context.Context
	name                   string
	mode                   string
	source, addressID      string
	properties             M
	scripts                map[string]scriptGrant
	script                 *invocation
	before                 *fileChange
}
type view struct {
	contactID string
	tools     []*mcp.Tool
	byName    map[string]binding
	route     context.Context
}

func (v *view) valid() bool {
	if v.route.Err() != nil {
		return false
	}
	for _, b := range v.byName {
		if revoked(b) {
			return false
		}
	}
	return true
}

func (a *App) resolve(r *http.Request, edge bool) (*view, int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	path := r.URL.Path
	if r.URL.RawPath != "" || r.URL.RawQuery != "" || r.URL.ForceQuery {
		return nil, 404
	}
	var ids []string
	primary := ""
	source, addressID := "本机", ""
	mode := "ask"
	route := context.Background()
	if edge {
		p := strings.Split(path, "/")
		if len(p) != 3 || p[0] != "" {
			return nil, 404
		}
		for _, addr := range a.config.Addresses {
			if addr.Slug != p[1] || !equal(p[2], addr.Key) {
				continue
			}
			grant, ok := a.routes[addr.ID]
			if !ok || addr.Paused || addr.Primary != "" && !a.running(addr.Primary) {
				return nil, 404
			}
			primary = addr.Primary
			mode = a.mode(addr.ID)
			ids = addr.Services
			route = grant.ctx
			addressID = addr.ID
			source = "固定地址 · " + addr.Name
			break
		}
		if len(ids) == 0 {
			return nil, 404
		}
	} else {
		if !strings.HasPrefix(path, "/mcp/") {
			return nil, 404
		}
		s := a.config.service(strings.TrimPrefix(path, "/mcp/"))
		if s == nil || !a.running(s.ID) {
			return nil, 404
		}
		if len(r.Header.Values("Authorization")) != 1 || !equal(r.Header.Get("Authorization"), "Bearer "+s.Key) {
			return nil, 401
		}
		ids = []string{s.ID}
		mode = a.mode(s.ID)
		route = a.runs[s.ID].access.ctx
		if s.Kind == "workspace" {
			primary = s.ID
			for _, other := range a.config.Servers {
				if s.includes(other) {
					ids = append(ids, other.ID)
				}
			}
		}
	}
	out := &view{tools: []*mcp.Tool{}, byName: map[string]binding{}, route: route}
	// This marker only suppresses diagnostics, never authentication or checks.
	if edge && r.Header.Get("X-DeskPier-Probe") != "1" {
		out.contactID = addressID
	}
	scripts := a.scriptGrants(ids)
	for _, id := range ids {
		if !a.running(id) {
			continue
		}
		svc := *a.config.service(id)
		run := a.runs[id]
		for _, original := range run.catalog {
			if !slices.Contains(svc.Enabled, original.Name) {
				continue
			}
			t := *original
			if svc.Kind == "workspace" && original.Name == "run_skill_script" && (len(scripts) == 0 || !slices.Contains(svc.Enabled, "request_shell")) {
				continue
			}
			if len(ids) > 1 && primary != id {
				t.Name = id + "__" + original.Name
				t.Description = "[" + svc.Name + "] " + t.Description
			}
			if _, dupe := out.byName[t.Name]; dupe {
				return nil, 409
			}
			out.tools = append(out.tools, &t)
			effective := mode
			if edge && id != primary {
				effective = "ask"
			}
			schema, _ := original.InputSchema.(M)
			properties, _ := schema["properties"].(M)
			out.byName[t.Name] = binding{svc: svc, properties: properties, run: run, access: run.access.ctx, route: route, request: r.Context(), name: original.Name, mode: effective, source: source, addressID: addressID, scripts: scripts}
		}
	}
	return out, 200
}

type grantKey struct{}

func (a *App) transport(edge bool) http.Handler {
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	server := mcp.NewServer(&mcp.Implementation{Name: "DeskPier", Version: Version}, &mcp.ServerOptions{Capabilities: &mcp.ServerCapabilities{Tools: &mcp.ToolCapabilities{}}, Logger: logger})
	server.AddReceivingMiddleware(func(next mcp.MethodHandler) mcp.MethodHandler {
		return func(ctx context.Context, method string, req mcp.Request) (mcp.Result, error) {
			v, ok := ctx.Value(grantKey{}).(*view)
			if !ok {
				return nil, errUnavailable
			}
			if v.contactID != "" {
				switch method {
				case "initialize":
					a.observeContact(v, "收到初始化请求")
				case "notifications/initialized":
					a.observeContact(v, "收到初始化确认")
				case "tools/list":
					a.observeContact(v, "收到工具清单请求")
				case "tools/call":
					a.observeContact(v, "收到工具调用请求")
				}
			}
			switch msg := req.(type) {
			case *mcp.ListToolsRequest:
				if !v.valid() {
					return nil, errUnavailable
				}
				return &mcp.ListToolsResult{Tools: v.tools}, nil
			case *mcp.CallToolRequest:
				if msg.Params == nil {
					return failure("缺少参数。"), nil
				}
				b, ok := v.byName[msg.Params.Name]
				if !ok {
					return failure("工具未获授权或已停止。"), nil
				}
				return a.dispatch(ctx, b, msg.Params.Arguments), nil
			}
			return next(ctx, method, req)
		}
	})
	sdk := mcp.NewStreamableHTTPHandler(func(*http.Request) *mcp.Server { return server }, &mcp.StreamableHTTPOptions{Stateless: true, JSONResponse: true, Logger: logger, PropagateRequestCancellation: true})
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		safeHeaders(w)
		origins := r.Header.Values("Origin")
		host := "http://" + r.Host
		if edge {
			a.mu.Lock()
			base := a.config.Public
			a.mu.Unlock()
			// Match the original connector's two exact HTTPS origins on the
			// public listener only. A capability and valid Host are still required.
			if len(origins) > 0 && (len(origins) != 1 || base == "" || (origins[0] != base && origins[0] != "https://gemini.google.com")) {
				w.WriteHeader(403)
				return
			}
			if host != a.Edge && (base == "" || !strings.EqualFold("https://"+r.Host, base)) {
				w.WriteHeader(404)
				return
			}
		} else if len(origins) != 0 {
			w.WriteHeader(403)
			return
		} else if host != a.Local || r.Header.Get("X-Forwarded-For") != "" || r.Header.Get("Forwarded") != "" {
			w.WriteHeader(404)
			return
		}
		v, status := a.resolve(r, edge)
		if status != 200 {
			w.WriteHeader(status)
			return
		}
		if r.Method == "HEAD" {
			a.observeContact(v, "收到 HEAD 探测")
			w.WriteHeader(200)
			return
		}
		if r.Method != "POST" {
			w.Header().Set("Allow", "POST, HEAD")
			w.WriteHeader(405)
			return
		}
		a.observeContact(v, "收到 POST 请求")
		select {
		case a.slots <- struct{}{}:
			defer func() { <-a.slots }()
		default:
			w.WriteHeader(429)
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
		data, e := io.ReadAll(r.Body)
		r.Body.Close()
		if !v.valid() {
			w.WriteHeader(404)
			return
		}
		if e != nil {
			w.WriteHeader(413)
			return
		}
		if len(bytes.TrimSpace(data)) == 0 || bytes.TrimSpace(data)[0] != '{' || !json.Valid(data) {
			w.WriteHeader(400)
			return
		}
		r.Body = io.NopCloser(bytes.NewReader(data))
		// Do not pass the capability URL, the Authorization header or proxy metadata
		// to the SDK or any connected server. The grant lives only on this request.
		r = r.WithContext(context.WithValue(r.Context(), grantKey{}, v))
		r.URL = &url.URL{Path: "/mcp"}
		r.RequestURI = "/mcp"
		r.Host = strings.TrimPrefix(a.Local, "http://")
		headers := http.Header{}
		for _, k := range []string{"Content-Type", "Mcp-Protocol-Version"} {
			if value := r.Header.Get(k); value != "" {
				headers.Set(k, value)
			}
		}
		headers.Set("Accept", "application/json, text/event-stream")
		r.Header = headers
		sdk.ServeHTTP(w, r)
	})
}

// Exercise the real MCP listener from the panel, without exporting the token
// or tool schemas. The target can only be this process's loopback endpoint.
func (a *App) probeLocal(ctx context.Context, x action) (M, error) {
	x.Action = "copy"
	auth, err := a.apply(x)
	if err != nil {
		return nil, err
	}
	failed := errors.New("本机连接测试失败，请检查服务是否已启动后重试。")
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, auth["url"].(string), strings.NewReader(`{"jsonrpc":"2.0","method":"tools/list","id":1,"params":{}}`))
	if err != nil {
		return nil, failed
	}
	req.Header.Set("Authorization", "Bearer "+auth["token"].(string))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	res, err := client.Do(req)
	if err != nil {
		return nil, failed
	}
	defer res.Body.Close()
	var body struct {
		Result struct {
			Tools []struct{} `json:"tools"`
		} `json:"result"`
	}
	if res.StatusCode != 200 || json.NewDecoder(io.LimitReader(res.Body, 16<<20)).Decode(&body) != nil || body.Result.Tools == nil {
		return nil, failed
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.revision != x.Revision || !a.running(x.ID) {
		return nil, errStale
	}
	return M{"count": len(body.Result.Tools)}, nil
}
