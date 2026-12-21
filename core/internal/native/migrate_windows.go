//go:build windows

package native

// Migration is explicit: the operator selects a file in the authenticated
// local panel. Never search disk for configuration or open a path from it as
// a launch instruction. Only validated snapshots are added; never merge
// with an existing service by its title or resurrect its authorization.
import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"deskpier.local/core/internal/localfs"
)

type legacySettings struct {
	Servers   map[string]json.RawMessage
	Addresses map[string]string
	Library   struct {
		Skills    map[string]struct{ Name, Description, Sealed string }
		Enabled   []string
		Overrides map[string]map[string]string
	}
}
type legacyService struct {
	Launch
	Title, Adapter, Codex, Sealed, Fixed, Fingerprint string
	Aggregate, Enabled, Public                        bool
	PublicID                                          string   `json:"public_id"`
	Handshake                                         *bool    `json:"public_handshake"`
	Allowed                                           []string `json:"allowed_tools"`
	Workspace                                         *struct{ Path, Identity string }
}
type legacyAddress struct {
	ID, Name, Slug, Key, Mode, Policy, Scope, Base string
	Remember, Paused                               bool
	Workspaces, Services, Skills, Bindings         []string
}

func unseal(value string) ([]byte, error) {
	data, e := base64.StdEncoding.Strict().DecodeString(value)
	if e != nil {
		return nil, errInvalid
	}
	return protect(data, false)
}
func compatibleRoot(dir, identity string, forbidden []string) (Service, error) {
	root, e := localfs.Validate(dir, forbidden)
	if e != nil {
		return Service{}, errInvalid
	}
	id, unlock, e := pin(root, "")
	if e != nil {
		return Service{}, e
	}
	defer unlock()
	var serial, hi, lo uint32
	if _, e = fmt.Sscanf(id, "%08x:%08x%08x", &serial, &hi, &lo); e != nil || identity != fmt.Sprintf("%d-%d-%d", serial, hi, lo) {
		return Service{}, errInvalid
	}
	s := Service{Root: root, Identity: id, Kind: "workspace"}
	for _, entry := range localfs.Tools() {
		if name, _ := entry["name"].(string); isRead(name) {
			s.Enabled = append(s.Enabled, name)
		}
	}
	return s, nil
}

var legacyFingerprint = regexp.MustCompile(`^[a-f0-9]{64}$`)
var legacyInteger = regexp.MustCompile(`^-?(0|[1-9][0-9]*)$`)

// Python's original digest uses json.dumps(sort_keys=True) with its default
// ensure_ascii and separators. Accept only JSON/TOML values whose representation
// is unambiguous; floats and other implementation-specific values are skipped.
func legacyJSONString(out *strings.Builder, value string) {
	out.WriteByte('"')
	for _, r := range value {
		switch r {
		case '"', '\\':
			out.WriteByte('\\')
			out.WriteRune(r)
		case '\b':
			out.WriteString(`\b`)
		case '\f':
			out.WriteString(`\f`)
		case '\n':
			out.WriteString(`\n`)
		case '\r':
			out.WriteString(`\r`)
		case '\t':
			out.WriteString(`\t`)
		default:
			switch {
			case r >= 0x20 && r <= 0x7e:
				out.WriteRune(r)
			case r <= 0xffff:
				fmt.Fprintf(out, `\u%04x`, r)
			default:
				r -= 0x10000
				fmt.Fprintf(out, `\u%04x\u%04x`, 0xd800+(r>>10), 0xdc00+(r&0x3ff))
			}
		}
	}
	out.WriteByte('"')
}

func legacyJSONValue(out *strings.Builder, value any) bool {
	switch v := value.(type) {
	case map[string]any:
		out.WriteByte('{')
		for i, key := range slices.Sorted(maps.Keys(v)) {
			if i != 0 {
				out.WriteString(", ")
			}
			legacyJSONString(out, key)
			out.WriteString(": ")
			if !legacyJSONValue(out, v[key]) {
				return false
			}
		}
		out.WriteByte('}')
	case []any:
		out.WriteByte('[')
		for i, item := range v {
			if i != 0 {
				out.WriteString(", ")
			}
			if !legacyJSONValue(out, item) {
				return false
			}
		}
		out.WriteByte(']')
	case string:
		legacyJSONString(out, v)
	case bool:
		if v {
			out.WriteString("true")
		} else {
			out.WriteString("false")
		}
	case json.Number:
		if !legacyInteger.MatchString(v.String()) {
			return false
		}
		out.WriteString(v.String())
	case nil:
		out.WriteString("null")
	default:
		return false
	}
	return true
}

func legacyDigest(raw json.RawMessage) (string, bool) {
	var value any
	if strict(raw, &value) != nil {
		return "", false
	}
	var canonical strings.Builder
	canonical.Grow(len(raw) + 64)
	if !legacyJSONValue(&canonical, value) {
		return "", false
	}
	return sourceDigest([]byte(canonical.String())), true
}

var legacyLoadCodex = func() (map[string]json.RawMessage, error) {
	return sourceEntries("codex", "")
}

func pureLegacyCodex(raw json.RawMessage, item legacyService) bool {
	if !slugRE.MatchString(item.Codex) || !legacyFingerprint.MatchString(item.Fingerprint) || item.Title != "" && !label(item.Title) {
		return false
	}
	var fields map[string]json.RawMessage
	if strict(raw, &fields) != nil {
		return false
	}
	for key := range fields {
		for _, launch := range []string{"type", "command", "args", "env", "env_vars", "cwd", "sealed", "workspace", "aggregate"} {
			if strings.EqualFold(key, launch) {
				return false
			}
		}
	}
	return true
}

func legacySource(id string, raw json.RawMessage, forbidden []string) (Service, error) {
	return legacySourceWithLoader(id, raw, forbidden, nil)
}

func legacySourceWithLoader(id string, raw json.RawMessage, forbidden []string, load func() (map[string]json.RawMessage, error)) (Service, error) {
	var item legacyService
	if !slugRE.MatchString(id) || strict(raw, &item) != nil || item.Adapter != "" && item.Adapter != "standard" || item.Aggregate || item.Public {
		return Service{}, errInvalid
	}
	var s Service
	if item.Codex != "" {
		// Do not even open the user's current Codex file for malformed or mixed
		// legacy entries. The loader is cached by migrate for a multi-item batch.
		if load == nil || !pureLegacyCodex(raw, item) {
			return Service{}, errInvalid
		}
		entries, e := load()
		if e != nil {
			return Service{}, errInvalid
		}
		entry, ok := entries[item.Codex]
		if !ok {
			return Service{}, errInvalid
		}
		digest, ok := legacyDigest(entry)
		if !ok || !equal(digest, item.Fingerprint) {
			return Service{}, errInvalid
		}
		parsed, reason := sourceService("codex", item.Codex, entry)
		if reason != "" {
			return Service{}, errInvalid
		}
		// Keep only a live reference and the new native digest. Launch settings
		// are resolved afresh by Service.launchCommand, never copied to storage.
		parsed.Launch = Launch{}
		s = parsed
	} else if item.Workspace != nil {
		if item.Command != "" || item.Sealed != "" {
			return Service{}, errInvalid
		}
		var e error
		s, e = compatibleRoot(item.Workspace.Path, item.Workspace.Identity, forbidden)
		if e != nil {
			return Service{}, e
		}
	} else {
		l := item.Launch
		if item.Sealed != "" {
			value, e := unseal(item.Sealed)
			if e != nil || item.Command != "" {
				return Service{}, errInvalid
			}
			defer clear(value)
			l = Launch{}
			if strict(value, &l) != nil {
				return Service{}, errInvalid
			}
		}
		// Relative launches depended on the previous program directory.
		if strings.Contains(l.Command, "{python}") || !filepath.IsAbs(l.Command) && filepath.Base(l.Command) != l.Command {
			return Service{}, errInvalid
		}
		parsed, e := parseServices(asJSON(M{"mcpServers": M{id: l}}))
		if e != nil {
			return Service{}, errInvalid
		}
		s = parsed[0]
	}
	s.Name = item.Title
	if s.Name == "" {
		s.Name = id
	}
	return s, nil
}

var legacyID = regexp.MustCompile(`^[a-f0-9]{24}$`)
var legacySlug = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`)
var legacyKey = regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)

func usableKey(k string) bool {
	if !legacyKey.MatchString(k) {
		return false
	}
	counts := map[rune]int{}
	for _, ch := range k {
		counts[ch]++
		if counts[ch] > 14 {
			return false
		}
	}
	if len(counts) < 8 {
		return false
	}
	for i := 0; i+16 <= len(k); i++ {
		if strings.Contains(k[i+1:], k[i:i+16]) {
			return false
		}
	}
	return true
}
func reserved(slug string) bool {
	return slices.Contains([]string{"session", "mcp", "oauth", "api", "static", "vision-probe"}, strings.ToLower(slug))
}
func addLegacyAddress(c *config, uid, cipher string, refs map[string]string) (string, bool) {
	value, e := unseal(cipher)
	if e != nil {
		return "", false
	}
	defer clear(value)
	var old legacyAddress
	if len(c.Addresses) >= 128 || strict(value, &old) != nil || old.ID != uid || !legacyID.MatchString(uid) || !label(old.Name) || !legacySlug.MatchString(old.Slug) || reserved(old.Slug) || !usableKey(old.Key) {
		return "", false
	}
	base, e := publicBase(old.Base)
	if e != nil || base == "" || base != c.Public && (c.Public != "" || len(c.Addresses) != 0) {
		return "", false
	}
	for _, r := range c.Addresses {
		if strings.EqualFold(r.Slug, old.Slug) || equal(r.Key, old.Key) {
			return "", false
		}
	}
	r := Address{ID: "a" + secret()[:12], Name: old.Name, Slug: old.Slug, Key: old.Key, Paused: true}
	for _, group := range []struct {
		kind string
		ids  []string
	}{{"workspace", old.Workspaces}, {"stdio", old.Services}, {"skill", old.Skills}} {
		for _, k := range group.ids {
			id := refs[group.kind+":"+k]
			if id == "" {
				return "", false
			}
			if group.kind == "workspace" && r.Primary == "" {
				r.Primary = id
			}
			r.Services = append(r.Services, id)
		}
	}
	if len(r.Services) == 0 || !validGroup(*c, r.Services, r.Primary) {
		return "", false
	}
	c.Public = base
	c.Addresses = append(c.Addresses, r)
	return r.Name, true
}
func legacySkill(name, sealed string) (Service, error) {
	if !slugRE.MatchString(name) {
		return Service{}, errInvalid
	}
	if strings.HasPrefix(sealed, "pkg1p:") || strings.HasPrefix(sealed, "pkg1d:") {
		raw, e := unseal(sealed[6:])
		if e != nil {
			return Service{}, errInvalid
		}
		defer clear(raw)
		var files map[string][]byte
		if strict(raw, &files) != nil {
			return Service{}, errInvalid
		}
		s, e := packageService(files)
		if e != nil || s.Name != name || (len(indexSkill(s)["scripts"].([]string)) > 0) != strings.HasPrefix(sealed, "pkg1p:") {
			return Service{}, errInvalid
		}
		return s, nil
	}
	raw, e := unseal(sealed)
	if e != nil {
		return Service{}, errInvalid
	}
	defer clear(raw)
	if !utf8.Valid(raw) || len(raw) > 48<<10 || strings.TrimSpace(string(raw)) == "" || strings.ContainsRune(string(raw), 0) {
		return Service{}, errInvalid
	}
	return Service{Kind: "skill", Name: name, Content: string(raw), Enabled: []string{"list_skills", "read_skill"}}, nil
}
func (a *App) migrate(c config, x action) (M, error) {
	var old legacySettings
	if len(x.Config) > maxConfig || strict([]byte(strings.TrimPrefix(x.Config, "\ufeff")), &old) != nil || old.Servers == nil || len(old.Servers)+len(old.Library.Skills)+len(old.Addresses) > 384 {
		return nil, errors.New("请选择旧版 DeskPier 的 servers.json，最大 8 MiB。")
	}
	added, skipped := []string{}, []string{}
	refs := map[string]string{}
	add := func(k string, s Service, err error) bool {
		if err != nil || !label(s.Name) || len(c.Servers) >= 128 {
			return false
		}
		for _, v := range c.Servers {
			duplicate := strings.EqualFold(s.Name, v.Name) || s.Root != "" && strings.EqualFold(v.Root, s.Root)
			if s.Codex != "" {
				duplicate = duplicate || strings.EqualFold(s.Codex, v.Codex) || strings.EqualFold(s.Codex, v.Name) || strings.EqualFold(s.Codex, v.ID) || strings.EqualFold(s.Name, v.Codex)
			}
			if duplicate {
				return false
			}
		}
		s.ID = "s" + secret()[:10]
		s.Key = secret()
		refs[s.Kind+":"+k] = s.ID
		c.Servers = append(c.Servers, s)
		added = append(added, map[string]string{"workspace": "工作区", "stdio": "MCP", "skill": "Skill"}[s.Kind]+" · "+s.Name)
		return true
	}
	var codexEntries map[string]json.RawMessage
	var codexErr error
	codexLoaded := false
	loadCodex := func() (map[string]json.RawMessage, error) {
		if !codexLoaded {
			codexEntries, codexErr = legacyLoadCodex()
			codexLoaded = true
		}
		return codexEntries, codexErr
	}
	for _, id := range slices.Sorted(maps.Keys(old.Servers)) {
		s, e := legacySourceWithLoader(id, old.Servers[id], a.options.Forbidden, loadCodex)
		if !add(id, s, e) {
			skipped = append(skipped, "服务 · "+safeID(id)+"（重复、不支持或校验失败）")
		}
	}
	for _, id := range slices.Sorted(maps.Keys(old.Library.Skills)) {
		item := old.Library.Skills[id]
		s, e := legacySkill(id, item.Sealed)
		if item.Name != id || !add(id, s, e) {
			skipped = append(skipped, "Skill · "+safeID(id)+"（重复或校验失败）")
		}
	}
	for _, id := range slices.Sorted(maps.Keys(old.Addresses)) {
		if name, ok := addLegacyAddress(&c, id, old.Addresses[id], refs); ok {
			added = append(added, "固定地址 · "+name)
		} else {
			skipped = append(skipped, "固定地址（域名、资源或密钥不匹配）")
		}
	}
	if x.Action == "legacy-import" {
		if len(added) == 0 {
			return nil, errors.New("没有可导入的资源。")
		}
		if e := a.persist(c); e != nil {
			return nil, e
		}
	}
	return M{"items": added, "skipped": skipped, "base": c.Public}, nil
}
func safeID(id string) string {
	if slugRE.MatchString(id) {
		return id
	}
	return "未知"
}
