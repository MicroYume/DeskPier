//go:build windows

package native

import (
	"errors"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"

	"deskpier.local/core/internal/localfs"
)

type action struct {
	HistoryVersion                                            uint64            `json:"historyVersion"`
	Key                                                       string            `json:"key"`
	Ticket                                                    string            `json:"ticket"`
	IDs                                                       []string          `json:"ids"`
	Files                                                     map[string][]byte `json:"files"`
	Action                                                    string            `json:"action"`
	Revision                                                  uint64            `json:"revision"`
	Mode, ID, Name, Path, Content, Config, Slug, URL, Primary string
	Names, Services, Startup, StartSkills                     []string
	Auto, Remember, Activate                                  bool
}

func (a *App) apply(x action) (M, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	select {
	case <-a.done:
		return nil, errUnavailable
	default:
	}
	if x.Action == "shutdown" {
		go a.Close()
		return M{}, nil
	}
	if x.Action == "emergency" {
		a.endTunnel(true)
		c := a.config.clone()
		for i, r := range c.Addresses {
			a.revoke(r.ID)
			c.Addresses[i].Paused = true
		}
		for i, s := range c.Servers {
			a.stop(s.ID)
			c.Servers[i].Auto = false
		}
		a.config = c
		a.revision++
		return M{}, a.persist(c)
	}
	if x.Revision != a.revision {
		return nil, errStale
	}
	if x.Action == "approve" || x.Action == "reject" {
		p := a.pending[x.ID]
		if p == nil || p.ctx.Err() != nil {
			return nil, errStale
		}
		delete(a.pending, x.ID)
		p.answer <- x.Action == "approve"
		return M{}, nil
	}
	c := a.config.clone()
	s := c.service(x.ID)
	switch x.Action {
	case "command-detail":
		for _, h := range a.history {
			if h.id == x.ID && h.available() {
				return M{"command": h.command, "exit_code": h.exit}, nil
			}
		}
		return nil, errStale
	case "clear-calls":
		if s == nil || a.historyVersion != x.HistoryVersion {
			return nil, errStale
		}
		a.history = slices.DeleteFunc(a.history, func(h *callEntry) bool {
			if h.serviceID != s.ID {
				return false
			}
			h.forget()
			return true
		})
		a.historyVersion++
		return M{}, nil
	case "clear-history":
		a.clearHistory()
		a.revision++
		return M{}, nil
	case "legacy-import", "legacy-preview":
		return a.migrate(c, x)
	case "draft-preview", "draft-apply", "draft-discard", "undo-write", "forget-undo":
		return a.draftAction(x)
	case "import", "add-workspace", "add-skill", "add-package":
		var entries []Service
		switch x.Action {
		case "add-package":
			svc, e := packageService(x.Files)
			if e != nil {
				return nil, e
			}
			entries = []Service{svc}
		case "import":
			var e error
			entries, e = parseServices(x.Config)
			if e != nil {
				return nil, e
			}
		case "add-workspace":
			if !label(x.Name) {
				return nil, errInvalid
			}
			root, e := localfs.Validate(x.Path, a.options.Forbidden)
			if e != nil {
				return nil, e
			}
			for _, other := range c.Servers {
				if strings.EqualFold(other.Root, root) {
					return nil, errors.New("这个工作区已经添加。")
				}
			}
			identity, unlock, e := pin(root, "")
			if e != nil {
				return nil, e
			}
			unlock()
			svc := Service{Kind: "workspace", Name: x.Name, Root: root, Identity: identity}
			for _, tool := range localfs.Tools() {
				name, _ := tool["name"].(string)
				if isRead(name) {
					svc.Enabled = append(svc.Enabled, name)
				}
			}
			entries = []Service{svc}
		case "add-skill":
			if !label(x.Name) || len(x.Content) > 48<<10 || strings.TrimSpace(x.Content) == "" || strings.ContainsRune(x.Content, 0) {
				return nil, errors.New("请提供名称和不超过 48 KiB 的 Skill 文本。")
			}
			entries = []Service{{Kind: "skill", Name: x.Name, Content: x.Content, Enabled: []string{"list_skills", "read_skill"}}}
		}
		if len(c.Servers)+len(entries) > 128 {
			return nil, errInvalid
		}
		ids := []string{}
		for _, item := range entries {
			for _, other := range c.Servers {
				if strings.EqualFold(other.Name, item.Name) {
					return nil, errors.New("服务名称已存在。")
				}
			}
			item.ID = "s" + secret()[:10]
			item.Key = secret()
			ids = append(ids, item.ID)
			c.Servers = append(c.Servers, item)
		}
		if e := a.persist(c); e != nil {
			return nil, e
		}
		if x.Action != "import" {
			a.start(*c.service(ids[0]))
		}
		return M{"ids": ids, "revision": a.revision}, nil
	case "global", "override":
		if s == nil {
			return nil, errInvalid
		}
		target := s
		if x.Action == "global" {
			if !s.extension() || x.Mode != "on" && x.Mode != "off" {
				return nil, errInvalid
			}
			s.Global = x.Mode == "on"
		} else {
			other := c.service(x.Primary)
			target = other
			if s.Kind != "workspace" || other == nil || !other.extension() {
				return nil, errInvalid
			}
			s.Overrides = maps.Clone(s.Overrides)
			if s.Overrides == nil {
				s.Overrides = map[string]string{}
			}
			switch x.Mode {
			case "inherit":
				delete(s.Overrides, x.Primary)
			case "on", "off":
				s.Overrides[x.Primary] = x.Mode
			default:
				return nil, errInvalid
			}
		}
		// A scanned Skill is inert until explicitly enabled. Never launch
		// external MCPs here, or reverse a manual stop on a repeated request.
		startSkill := target.Kind == "skill" && x.Mode == "on" && !a.running(target.ID)
		if x.Action == "global" {
			startSkill = startSkill && !a.config.service(s.ID).Global
		} else {
			startSkill = startSkill && !a.config.service(s.ID).includes(*target)
		}
		var affected []string
		for _, w := range c.Servers {
			if w.Kind != "workspace" {
				continue
			}
			before := a.config.service(w.ID)
			for _, item := range c.Servers {
				if w.includes(item) != before.includes(*a.config.service(item.ID)) {
					affected = append(affected, w.ID)
					break
				}
			}
		}
		if err := a.persist(c); err != nil {
			return nil, err
		}
		if startSkill {
			a.start(*target)
		}
		for _, id := range affected {
			if r := a.runs[id]; r != nil {
				r.access.cancel()
				r.access = newScope()
				delete(a.modes, id)
			}
		}
		return M{}, nil
	case "mode":
		return M{}, a.setMode(x.ID, x.Mode)
	case "tunnel-start":
		return M{}, a.beginTunnel()
	case "tunnel-stop":
		a.endTunnel(true)
		a.revision++
		return M{}, nil
	case "public":
		if a.tunnel.cancel != nil {
			return nil, errors.New("请先断开网关管理的 Tailscale 转发。")
		}
		base, e := publicBase(strings.TrimSpace(x.URL))
		if e != nil {
			return nil, e
		}
		if base == c.Public {
			return M{}, nil
		}
		c.Public = base
		for i := range c.Addresses {
			c.Addresses[i].Key = secret()
			c.Addresses[i].Paused = true
		}
		if e = a.persist(c); e != nil {
			return nil, e
		}
		for id := range a.routes {
			a.revoke(id)
		}
		return M{}, nil
	case "save-address", "pause-address", "resume-address", "copy-address", "reset-address", "delete-address":
		return a.addressAction(c, x)
	}
	if s == nil {
		return nil, errInvalid
	}
	switch x.Action {
	case "copy":
		return M{"url": a.Local + "/mcp/" + s.ID, "token": s.Key}, nil
	case "start", "restart":
		if x.Action == "start" && a.running(s.ID) {
			return M{}, nil
		}
		a.start(*s)
		a.restore()
		a.revision++
		return M{}, nil
	case "stop":
		a.stop(s.ID)
		a.revision++
		return M{}, nil
	case "auto":
		s.Auto = !s.Auto
		return M{}, a.persist(c)
	case "tools":
		if !a.running(s.ID) || x.Names == nil {
			return nil, errInvalid
		}
		r := a.runs[s.ID]
		names := []string{}
		for _, t := range r.catalog {
			if slices.Contains(x.Names, t.Name) {
				names = append(names, t.Name)
			}
		}
		if len(names) != len(x.Names) {
			return nil, errInvalid
		}
		if slices.Equal(names, s.Enabled) {
			return M{}, nil
		}
		s.Enabled = names
	case "rotate":
		s.Key = secret()
	case "remove":
		if _, ok := a.files[x.ID]; ok {
			return nil, errors.New("请先撤销或清除工作区中的上次写入记录。")
		}
		for i := range c.Servers {
			w := &c.Servers[i]
			if w.Overrides[x.ID] != "" {
				w.Overrides = maps.Clone(w.Overrides)
				delete(w.Overrides, x.ID)
			}
		}
		c.Servers = slices.DeleteFunc(c.Servers, func(v Service) bool { return v.ID == x.ID })
	default:
		return nil, errInvalid
	}
	// A fixed URL never silently inherits a changed tool allowlist. Removing
	// a secondary resource keeps unrelated resources and their IDs intact.
	var changed []string
	for i := range c.Addresses {
		r := &c.Addresses[i]
		if !slices.Contains(r.Services, x.ID) {
			continue
		}
		changed = append(changed, r.ID)
		if x.Action == "remove" {
			r.Services = slices.DeleteFunc(slices.Clone(r.Services), func(id string) bool { return id == x.ID })
			if r.Primary == x.ID {
				r.Primary = ""
				r.Paused = true
			}
			if len(r.Services) == 0 {
				r.Paused = true
			}
		} else if x.Action == "tools" {
			r.Paused = true
		}
	}
	if e := a.persist(c); e != nil {
		return nil, e
	}
	delete(a.modes, x.ID)
	for _, id := range changed {
		a.revoke(id)
	}
	if x.Action == "remove" {
		a.stop(x.ID)
	} else if r := a.runs[x.ID]; r != nil {
		r.access.cancel()
		r.access = newScope()
		if r.remote != nil && r.remote.Allow(s.Enabled) != nil {
			a.stop(x.ID)
		}
	}
	a.restore()
	return M{}, nil
}
func (a *App) addressAction(c config, x action) (M, error) {
	r := c.address(x.ID)
	if r == nil && !(x.Action == "save-address" && x.ID == "") {
		return nil, errInvalid
	}
	activate := false
	switch x.Action {
	case "save-address":
		if x.Key != "" {
			if r != nil || !usableKey(x.Key) {
				return nil, errors.New("请使用新生成的 43 位随机密钥。只能在创建时指定密钥。")
			}
			for _, addr := range c.Addresses {
				if equal(x.Key, addr.Key) {
					return nil, errors.New("请为每条地址使用独立的密钥。")
				}
			}
			for _, svc := range c.Servers {
				if equal(x.Key, svc.Key) {
					return nil, errInvalid
				}
			}
		}
		if !label(x.Name) || len(x.Services) == 0 || !validGroup(c, x.Services, x.Primary) {
			return nil, errInvalid
		}
		if x.Mode != "" {
			if x.Mode != "ask" && x.Mode != "auto" && x.Mode != "full" {
				return nil, errInvalid
			}
			workspace := false
			for _, id := range x.Services {
				if c.service(id).Kind == "workspace" {
					workspace = true
					break
				}
			}
			if !workspace && x.Mode != "ask" {
				return nil, errInvalid
			}
			activate = x.Activate
			if activate && x.Primary != "" && !a.running(x.Primary) {
				return nil, errors.New("请先启动主要工作区。")
			}
		}
		// Only the newly attached built-in file services named in the
		// confirmation may start. An edit never revives stopped members.
		seenSkills := make(map[string]bool)
		for _, id := range x.StartSkills {
			if !activate || seenSkills[id] || !slices.Contains(x.Services, id) || c.service(id).Kind != "skill" ||
				(r != nil && slices.Contains(r.Services, id)) {
				return nil, errInvalid
			}
			seenSkills[id] = true
		}
		// Ask the panel to name exactly the resources that will newly launch.
		// Editing/renaming a group never overrides a previous manual opt-out.
		var startup []string
		for _, id := range x.Services {
			if x.Auto && !c.service(id).Auto && (r == nil || !r.Auto || !slices.Contains(r.Services, id)) {
				startup = append(startup, id)
			}
		}
		if !slices.Equal(startup, x.Startup) {
			return nil, errors.New("请重新核对随网关启动的服务。")
		}
		for _, id := range startup {
			c.service(id).Auto = true
		}
		preserveSlug := r != nil && x.Slug == ""
		if x.Slug == "" {
			if r != nil {
				x.Slug = r.Slug
			} else {
				x.Slug = newFixedSlug()
			}
		}
		if !preserveSlug && (!fixedSlugRE.MatchString(x.Slug) || reserved(x.Slug)) {
			return nil, errInvalid
		}
		for _, other := range c.Addresses {
			if other.ID != x.ID && strings.EqualFold(other.Slug, x.Slug) {
				return nil, errors.New("短路径已被占用。")
			}
		}
		if r == nil {
			if len(c.Addresses) >= 128 {
				return nil, errInvalid
			}
			x.ID = "a" + secret()[:12]
			if x.Key == "" {
				x.Key = secret()
			}
			c.Addresses = append(c.Addresses, Address{ID: x.ID, Key: x.Key})
			r = c.address(x.ID)
		} else if r.Slug != x.Slug {
			r.Key = secret()
		}
		r.Name = x.Name
		r.Slug = x.Slug
		r.Primary = x.Primary
		r.Services = x.Services
		r.Auto = x.Auto
		if x.Mode != "" {
			r.Review = x.Mode
			r.Remember = x.Mode == "full" && x.Remember
			if x.Mode == "full" && !r.Remember {
				r.Review = "ask"
			}
		}
		r.Paused = !activate
	case "copy-address":
		base := c.Public
		if base == "" {
			base = a.Edge
		}
		return M{"url": base + "/" + r.Slug + "/" + r.Key}, nil
	case "pause-address":
		r.Paused = true
	case "resume-address":
		if len(r.Services) == 0 || !validGroup(c, r.Services, r.Primary) {
			return nil, errors.New("请重新选择资源和主要工作区。")
		}
		if r.Primary != "" && !a.running(r.Primary) {
			return nil, errors.New("请先启动主要工作区。")
		}
		// Resuming a route alone must not launch previously stopped services.
		// The panel can explicitly opt into starting bound Skill readers.
		for _, id := range x.StartSkills {
			if !slices.Contains(r.Services, id) || c.service(id).Kind != "skill" {
				return nil, errInvalid
			}
		}
		r.Paused = false
	case "delete-address":
		c.Addresses = slices.DeleteFunc(c.Addresses, func(v Address) bool { return v.ID == x.ID })
	case "reset-address":
		r.Key = secret()
		r.Paused = true
	}
	if e := a.persist(c); e != nil {
		return nil, e
	}
	a.revoke(x.ID)
	if activate || x.Action == "resume-address" {
		for _, id := range x.StartSkills {
			if !a.running(id) {
				a.start(*c.service(id))
			}
		}
	}
	a.restore()
	if activate {
		// This is the panel-confirmed grant for the current route generation.
		// Review alone never restores full access after a revoke or restart.
		a.modes[x.ID] = x.Mode
	}
	return M{"id": x.ID}, nil
}
func validGroup(c config, ids []string, primary string) bool {
	found, workspace := false, false
	seen := map[string]bool{}
	for _, id := range ids {
		s := c.service(id)
		if s == nil || seen[id] {
			return false
		}
		seen[id] = true
		if s.Kind == "workspace" {
			workspace = true
			if id == primary {
				found = true
			}
		}
	}
	return found || !workspace && primary == ""
}
func parseServices(raw string) ([]Service, error) {
	var root map[string]map[string]Launch
	if len(raw) > 192000 || strict([]byte(strings.TrimPrefix(raw, "\ufeff")), &root) != nil || len(root) != 1 {
		return nil, errors.New("请粘贴标准 mcpServers JSON，检查重复字段和参数。")
	}
	var out []Service
	for key, items := range root {
		if !slices.Contains([]string{"mcpServers", "servers", "mcp_servers"}, key) || len(items) == 0 || len(items) > 64 {
			return nil, errInvalid
		}
		for name, l := range items {
			if !slugRE.MatchString(name) || l.Type != "" && l.Type != "stdio" || strings.TrimSpace(l.Command) == "" || strings.Contains(asJSON(l), "${") || strings.Contains(asJSON(l), `\u0000`) || l.Cwd != "" && !filepath.IsAbs(l.Cwd) {
				return nil, errInvalid
			}
			for _, k := range l.Vars {
				if k == "" || strings.Contains(k, "=") {
					return nil, errInvalid
				}
			}
			for k := range l.Env {
				if k == "" || strings.Contains(k, "=") {
					return nil, errInvalid
				}
			}
			out = append(out, Service{Name: name, Kind: "stdio", Launch: l})
		}
	}
	return out, nil
}
func envMap() map[string]string {
	out := map[string]string{}
	for _, k := range strings.Fields("APPDATA HOMEDRIVE HOMEPATH LOCALAPPDATA PATH PATHEXT PROGRAMDATA PROGRAMFILES SYSTEMDRIVE SYSTEMROOT TEMP TMP USERNAME USERPROFILE WINDIR COMSPEC") {
		if v := os.Getenv(k); v != "" {
			out[k] = v
		}
	}
	return out
}
func command(l Launch) (*exec.Cmd, error) {
	dir := l.Cwd
	if dir == "" {
		dir, _ = os.Getwd()
	}
	if !filepath.IsAbs(dir) {
		return nil, errInvalid
	}
	cmd := l.Command
	args := l.Args
	base := strings.TrimSuffix(strings.ToLower(filepath.Base(cmd)), ".cmd")
	npm := base == "npm" || base == "npx"
	if !filepath.IsAbs(cmd) {
		if filepath.Base(cmd) != cmd {
			cmd = filepath.Join(dir, cmd)
		} else {
			resolved := ""
			for _, p := range filepath.SplitList(os.Getenv("PATH")) {
				if !filepath.IsAbs(p) {
					continue
				}
				name := cmd
				if npm {
					name = base + ".cmd"
				} else if filepath.Ext(name) == "" {
					name += ".exe"
				}
				f := filepath.Join(p, name)
				if st, e := os.Stat(f); e == nil && st.Mode().IsRegular() {
					resolved = f
					break
				}
			}
			cmd = resolved
		}
	}
	if !filepath.IsAbs(cmd) {
		return nil, errInvalid
	}
	if npm {
		home := filepath.Dir(cmd)
		cli := filepath.Join(home, "node_modules", "npm", "bin", base+"-cli.js")
		if st, e := os.Stat(cli); e != nil || !st.Mode().IsRegular() {
			return nil, errInvalid
		}
		cmd = filepath.Join(home, "node.exe")
		args = append([]string{cli}, args...)
	}
	if !strings.EqualFold(filepath.Ext(cmd), ".exe") {
		return nil, errInvalid
	}
	env := envMap()
	for _, k := range l.Vars {
		value, ok := os.LookupEnv(k)
		if !ok {
			return nil, errInvalid
		}
		env[strings.ToUpper(k)] = value
	}
	for k, v := range l.Env {
		env[strings.ToUpper(k)] = v
	}
	child := exec.Command(cmd, args...)
	child.Dir = dir
	child.Env = []string{}
	for k, v := range env {
		child.Env = append(child.Env, k+"="+v)
	}
	return child, nil
}

func (s Service) extension() bool { return s.Kind == "skill" || s.Kind == "stdio" }
func (s Service) includes(other Service) bool {
	if !other.extension() || s.Kind != "workspace" {
		return false
	}
	switch s.Overrides[other.ID] {
	case "on":
		return true
	case "off":
		return false
	}
	return other.Global
}
