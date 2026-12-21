//go:build windows

package native

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"deskpier.local/core/internal/bridge"
	"github.com/modelcontextprotocol/go-sdk/mcp"
	"golang.org/x/sys/windows"
)

// Version identifies the native gateway in the panel, tray and MCP handshake.
const Version = "1.9.0-preview.2"

type Options struct {
	Dir       string
	Forbidden []string

	PanelPort, LocalPort, EdgePort int
}
type scope struct {
	ctx    context.Context
	cancel context.CancelFunc
}

func newScope() scope {
	ctx, cancel := context.WithCancel(context.Background())
	return scope{ctx, cancel}
}

type serviceRun struct {
	scope
	access  scope
	catalog []*mcp.Tool
	remote  *bridge.Bridge

	ready   bool
	failure string
	serial  chan struct{}
	pages   map[string]bool
}
type review struct {
	ID, ServiceID, Service, Tool, Detail string
	Remote                               bool
	answer                               chan bool
	ctx                                  context.Context
}
type App struct {
	Panel, Local, Edge, Key string
	options                 Options
	localSkills             localSkills
	picker                  sync.Mutex
	previews                map[[32]byte]importPreview
	netctl                  network
	tunnel                  scope
	networkState            string
	path                    string
	lock                    windows.Handle
	mu                      sync.Mutex
	config                  config
	revision                uint64
	runs                    map[string]*serviceRun
	routes                  map[string]routeGrant
	modes                   map[string]string
	pending                 map[string]*review
	notes                   map[owner]*checkpoint
	drafts                  map[owner]*draft
	files                   map[string]historyEntry
	calls                   map[string]*pendingCall
	pollAfter               time.Duration
	history                 []*callEntry
	historyVersion          uint64
	clients                 map[string]time.Time
	tickets                 map[string]time.Time
	servers                 []*http.Server
	done                    chan struct{}
	once                    sync.Once
	workers                 sync.WaitGroup
	slots                   chan struct{}
}

func (a *App) Done() <-chan struct{} { return a.done }
func (a *App) persist(c config) error {
	// While the gateway is running, the on-disk state cannot restore any
	// public routes. Only an orderly close re-arms explicitly selected ones.
	disk := c.clone()
	for i := range disk.Addresses {
		disk.Addresses[i].Paused = true
	}
	if err := save(a.path, disk); err != nil {
		return err
	}
	a.config = c
	a.revision++
	return nil
}
func Start(o Options) (*App, error) {
	if !filepath.IsAbs(o.Dir) || os.MkdirAll(o.Dir, 0700) != nil {
		return nil, errStorage
	}
	lockName, e := windows.UTF16PtrFromString(filepath.Join(o.Dir, "instance.lock"))
	if e != nil {
		return nil, errStorage
	}
	lock, e := windows.CreateFile(lockName, windows.GENERIC_WRITE, 0, nil, windows.OPEN_ALWAYS, windows.FILE_ATTRIBUTE_NORMAL, 0)
	if e != nil {
		return nil, errors.New("原生版已启动或配置目录不可用。")
	}
	a := &App{
		netctl: tailscale{}, networkState: "idle", options: o,
		path: filepath.Join(o.Dir, "config.dpapi"), Key: secret(), lock: lock,
		done: make(chan struct{}), slots: make(chan struct{}, 64),
		runs: map[string]*serviceRun{}, modes: map[string]string{},
		routes: map[string]routeGrant{}, pending: map[string]*review{},
		tickets: map[string]time.Time{}, clients: map[string]time.Time{},
	}
	a.options.Forbidden = append(slices.Clone(o.Forbidden), o.Dir)
	var listeners []net.Listener
	ok := false
	defer func() {
		if !ok {
			for _, l := range listeners {
				l.Close()
			}
			windows.CloseHandle(lock)
		}
	}()
	for _, p := range []int{o.PanelPort, o.LocalPort, o.EdgePort} {
		l, e := net.Listen("tcp4", fmt.Sprintf("127.0.0.1:%d", p))
		if e != nil {
			return nil, errors.New("本机端口被占用，请关闭另一份网关或更换端口。")
		}
		listeners = append(listeners, l)
	}
	a.Panel = "http://" + listeners[0].Addr().String()
	a.Local = "http://" + listeners[1].Addr().String()
	a.Edge = "http://" + listeners[2].Addr().String()
	c, e := load(a.path)
	if e != nil {
		return nil, e
	}
	for i := range c.Addresses {
		if !c.Addresses[i].Auto {
			c.Addresses[i].Paused = true
		}
	}
	if err := a.persist(c); err != nil {
		return nil, err
	}
	if err := a.readJournal(); err != nil {
		return nil, err
	}
	if err := save(filepath.Join(o.Dir, "control.dpapi"), control{a.Panel, a.Key}); err != nil {
		return nil, err
	}
	a.mu.Lock()
	for _, s := range c.Servers {
		if s.Auto {
			a.start(s)
		}
	}
	a.restore()
	a.mu.Unlock()
	handlers := []http.Handler{http.HandlerFunc(a.panel), a.transport(false), a.transport(true)}
	for _, h := range handlers {
		a.servers = append(a.servers, &http.Server{Handler: h, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 15 * time.Second, WriteTimeout: 245 * time.Second, IdleTimeout: 30 * time.Second, MaxHeaderBytes: 16 << 10, ErrorLog: log.New(io.Discard, "", 0)})
	}
	ok = true
	for i, s := range a.servers {
		go func() {
			if err := s.Serve(listeners[i]); !errors.Is(err, http.ErrServerClosed) {
				a.Close()
			}
		}()
	}
	return a, nil
}
func (a *App) Close() {
	a.once.Do(func() {
		a.mu.Lock()
		close(a.done)
		a.clearHistory()
		a.endTunnel(false)
		for id := range a.routes {
			a.revoke(id)
		}
		for id := range a.runs {
			a.stop(id)
		}
		for id := range a.calls {
			a.dropCall(id)
		}
		a.mu.Unlock()
		ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
		defer cancel()
		for _, s := range a.servers {
			if s.Shutdown(ctx) != nil {
				s.Close()
			}
		}
		a.workers.Wait()
		a.localSkills.mu.Lock()
		a.localSkills.clear()
		a.localSkills.mu.Unlock()
		a.mu.Lock()
		defer a.mu.Unlock()
		defer windows.CloseHandle(a.lock)
		os.Remove(filepath.Join(a.options.Dir, "control.dpapi"))
		if save(a.path, a.config) != nil {
			fmt.Fprintln(os.Stderr, "固定地址未保存自动恢复状态，下次需手动启用。")
		}
	})
}
func (a *App) start(s Service) {
	a.stop(s.ID)
	r := &serviceRun{scope: newScope(), access: newScope(), serial: make(chan struct{}, 1), pages: map[string]bool{}}
	a.runs[s.ID] = r
	if s.Kind != "stdio" {
		var err error
		r.catalog, err = a.builtins(s)
		r.ready = err == nil
		if err != nil {
			r.failure = err.Error()
		}
		return
	}
	a.workers.Add(1)
	go a.connect(s, r)
}

// Discovery runs without holding the policy lock. A stopped or replaced run
// cannot publish its catalog, even if its handshake finishes much later.
func (a *App) connect(s Service, r *serviceRun) {
	defer a.workers.Done()
	cmd, e := s.launchCommand()
	var b *bridge.Bridge
	var release func()
	timer := time.AfterFunc(20*time.Second, r.cancel)
	if e == nil {
		var t mcp.Transport
		t, release, e = bridge.OpenChild(r.ctx, cmd)
		if e == nil {
			b, e = bridge.Connect(r.ctx, t)
		}
	}
	if release != nil {
		defer release()
	}
	if b != nil {
		defer b.Close()
	}
	alive := timer.Stop() && r.ctx.Err() == nil
	a.mu.Lock()
	if a.runs[s.ID] != r {
		a.mu.Unlock()
		return
	}
	a.revision++
	if !alive || e != nil || b == nil || len(b.Catalog()) > 1000 {
		r.failure = "启动失败或工具清单已变化，请检查程序和授权。"
		if errors.Is(e, errCodexChanged) {
			r.failure = errCodexChanged.Error()
		}
		r.cancel()
		a.mu.Unlock()
		return
	}
	// Reconcile the latest configuration, not the snapshot at handshake
	// start. Missing tools lose their grant even if they reappear later.
	c := a.config.clone()
	current := c.service(s.ID)
	seen := make(map[string]bool)
	for _, tool := range b.Catalog() {
		seen[tool.Name] = true
	}
	allowed := slices.DeleteFunc(slices.Clone(current.Enabled), func(name string) bool { return !seen[name] })
	if len(allowed) != len(current.Enabled) {
		current.Enabled = allowed
		if e = a.persist(c); e != nil {
			r.failure = errStorage.Error()
			r.cancel()
			a.mu.Unlock()
			return
		}
	}
	if b.Allow(allowed) != nil {
		r.failure = "MCP 进程已断开，请重新启动。"
		r.cancel()
		a.mu.Unlock()
		return
	}
	r.remote = b
	r.catalog = b.Catalog()
	r.ready = true
	a.restore()
	a.mu.Unlock()
	select {
	case <-b.Done():
	case <-r.ctx.Done():
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.runs[s.ID] == r {
		r.ready = false
		r.failure = "MCP 进程已断开，请重新启动。"
		r.cancel()
		r.access.cancel()
		a.revision++
	}
}
func (a *App) stop(id string) {
	delete(a.modes, id)
	for _, addr := range a.config.Addresses {
		if addr.Primary == id {
			a.revoke(addr.ID)
		}
	}
	if r := a.runs[id]; r != nil {
		delete(a.runs, id)
		r.access.cancel()
		r.cancel()
	}
}
func (a *App) running(id string) bool {
	r := a.runs[id]
	return r != nil && r.ready && r.ctx.Err() == nil
}
func (a *App) revoke(id string) {
	delete(a.modes, id)
	if g, ok := a.routes[id]; ok {
		g.cancel()
		delete(a.routes, id)
	}
}
func (a *App) restore() {
	for _, addr := range a.config.Addresses {
		if !addr.Paused && (addr.Primary == "" || a.running(addr.Primary)) {
			if _, ok := a.routes[addr.ID]; !ok {
				a.routes[addr.ID] = routeGrant{scope: newScope()}
			}
		}
	}
}
func (a *App) snapshot() M {
	a.mu.Lock()
	defer a.mu.Unlock()
	servers, addresses, pending := []M{}, []M{}, []M{}
	for _, s := range a.config.Servers {
		r := a.runs[s.ID]
		tools := []M{}
		msg := ""
		if r != nil {
			msg = r.failure
			for _, t := range r.catalog {
				tools = append(tools, M{"name": t.Name, "description": t.Description, "enabled": slices.Contains(s.Enabled, t.Name)})
			}
		}
		origin := s.Kind
		if s.Codex != "" {
			origin = "codex"
		}
		summary := M{"origin": origin, "id": s.ID, "name": s.Name, "kind": s.Kind, "global": s.Global, "overrides": s.Overrides, "mode": a.mode(s.ID), "auto": s.Auto, "running": a.running(s.ID), "starting": r != nil && msg == "" && !r.ready, "error": msg, "tools": tools}
		if s.Kind == "skill" {
			summary["description"] = skillDescription(s.Content)
			summary["package"] = len(s.Files) > 0
			summary["python"] = len(indexSkill(s)["scripts"].([]string)) > 0
		}
		servers = append(servers, summary)
	}
	for _, r := range a.config.Addresses {
		_, active := a.routes[r.ID]
		addresses = append(addresses, M{"id": r.ID, "name": r.Name, "slug": r.Slug, "mode": a.mode(r.ID), "review": r.Review, "remember": r.Remember, "paused": r.Paused, "suffix": r.Key[len(r.Key)-5:], "services": r.Services, "primary": r.Primary, "active": active && !r.Paused && (r.Primary == "" || a.running(r.Primary)), "auto": r.Auto})
	}
	for _, p := range a.pending {
		if p.ctx.Err() == nil {
			pending = append(pending, M{"id": p.ID, "sid": p.ServiceID, "service": p.Service, "tool": p.Tool, "remote": p.Remote, "detail": p.Detail})
		}
	}
	drafts, files := a.workSummary()
	return M{
		"drafts": drafts, "historyFiles": files, "revision": a.revision,
		"servers": servers, "addresses": addresses, "pending": pending,
		"history": a.historySummary(), "historyVersion": a.historyVersion, "tunnel": a.networkState, "version": Version,
		"managedBase": managedBase(a.config.Public), "publicBase": a.config.Public, "mcpPort": strings.TrimPrefix(a.Edge, "http://127.0.0.1:"),
	}
}
func (a *App) confirm(ctx context.Context, service Service, tool, detail string, remote bool) bool {
	a.mu.Lock()
	if ctx.Err() != nil || len(a.pending) >= 24 {
		a.mu.Unlock()
		return false
	}
	p := &review{ID: secret(), ServiceID: service.ID, Service: service.Name, Tool: tool, Detail: detail, Remote: remote, answer: make(chan bool, 1), ctx: ctx}
	a.pending[p.ID] = p
	a.mu.Unlock()
	defer func() { a.mu.Lock(); delete(a.pending, p.ID); a.mu.Unlock() }()
	select {
	case ok := <-p.answer:
		return ok && ctx.Err() == nil
	case <-time.After(60 * time.Second):
	case <-ctx.Done():
	}
	return false
}
func asJSON(v any) string { data, _ := json.Marshal(v); return string(data) }

// Emergency is also exposed through the local notification area menu.
func (a *App) Emergency() { _, _ = a.apply(action{Action: "emergency"}) }
