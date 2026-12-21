//go:build windows

// Package native is the standalone Windows gateway. Its local state is
// separate from the legacy gateway, even after an explicit snapshot import.
package native

import (
	"bytes"
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"
	"unsafe"

	"golang.org/x/sys/windows"
)

type M = map[string]any

const maxConfig = 8 << 20

var (
	errInvalid     = errors.New("请检查名称、所选资源和参数。")
	errStorage     = errors.New("无法读写原生版配置。请检查目录权限、磁盘空间和 Windows 账户。")
	errStale       = errors.New("状态已变化，请刷新后重新确认。")
	errUnavailable = errors.New("服务未启动或已断开。")
	slugRE         = regexp.MustCompile(`^[a-zA-Z0-9_][a-zA-Z0-9_-]{0,63}$`)
	hostLabelRE    = regexp.MustCompile(`^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$`)
)

func secret() string {
	var b [32]byte
	rand.Read(b[:])
	return base64.RawURLEncoding.EncodeToString(b[:])
}
func equal(a, b string) bool { return b != "" && subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1 }
func label(v string) bool {
	return strings.TrimSpace(v) != "" && utf8.RuneCountInString(v) <= 80 && !strings.ContainsAny(v, "\r\n\x00\u202d\u202e")
}
func publicBase(s string) (string, error) {
	if s == "" {
		return "", nil
	}
	u, e := url.Parse(s)
	if e != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || s != "https://"+u.Host && s != "https://"+u.Host+"/" || strings.ContainsAny(u.Host, "%\\ ") {
		return "", errInvalid
	}
	if strings.HasSuffix(u.Host, ":") || len(u.Hostname()) > 253 {
		return "", errInvalid
	}
	if p := u.Port(); p != "" {
		if n, err := strconv.ParseUint(p, 10, 16); err != nil || n == 0 {
			return "", errInvalid
		}
	}
	if addr, err := netip.ParseAddr(u.Hostname()); err != nil {
		if strings.ContainsAny(u.Host, "[]") {
			return "", errInvalid
		}
		for _, label := range strings.Split(u.Hostname(), ".") {
			if !hostLabelRE.MatchString(label) {
				return "", errInvalid
			}
		}
	} else if addr.Is6() != strings.HasPrefix(u.Host, "[") {
		return "", errInvalid
	}
	return "https://" + strings.ToLower(u.Host), nil
}

// Reject duplicate keys (including case variants that encoding/json aliases)
// before accepting imports or local instructions.
func strict(raw []byte, dest any) error {
	if !utf8.Valid(raw) {
		return errInvalid
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	var check func(int) error
	check = func(depth int) error {
		if depth > 64 {
			return errInvalid
		}
		t, e := d.Token()
		if e != nil {
			return errInvalid
		}
		if t != json.Delim('{') && t != json.Delim('[') {
			return nil
		}
		seen := map[string]bool{}
		for d.More() {
			if t == json.Delim('{') {
				key, e := d.Token()
				k, ok := key.(string)
				if !ok || e != nil {
					return errInvalid
				}
				k = strings.ToLower(k)
				if seen[k] {
					return errInvalid
				}
				seen[k] = true
			}
			if check(depth+1) != nil {
				return errInvalid
			}
		}
		_, e = d.Token()
		return e
	}
	if check(0) != nil {
		return errInvalid
	}
	if _, e := d.Token(); e != io.EOF {
		return errInvalid
	}
	d = json.NewDecoder(bytes.NewReader(raw))
	d.DisallowUnknownFields()
	d.UseNumber()
	if d.Decode(dest) != nil {
		return errInvalid
	}
	return nil
}

type Launch struct {
	Type    string            `json:"type,omitempty"`
	Command string            `json:"command"`
	Args    []string          `json:"args,omitempty"`
	Cwd     string            `json:"cwd,omitempty"`
	Env     map[string]string `json:"env,omitempty"`
	Vars    []string          `json:"env_vars,omitempty"`
}
type Service struct {
	Codex, Fingerprint      string `json:",omitempty"`
	Global                  bool
	Overrides               map[string]string
	ID, Name, Kind, Key     string
	Auto                    bool
	Root, Content, Identity string
	Files                   map[string][]byte `json:",omitempty"`
	Launch                  Launch
	Enabled                 []string
}
type Address struct {
	ID, Name, Slug, Key, Primary string
	Review                       string `json:",omitempty"`
	Services                     []string
	Auto, Paused                 bool
	Remember                     bool `json:",omitempty"`
}
type config struct {
	Format    int
	Servers   []Service
	Addresses []Address
	Public    string
}

func (c config) clone() config {
	c.Servers = append([]Service{}, c.Servers...)
	c.Addresses = append([]Address{}, c.Addresses...)
	return c
}
func (c config) service(id string) *Service {
	for i := range c.Servers {
		if c.Servers[i].ID == id {
			return &c.Servers[i]
		}
	}
	return nil
}
func (c config) address(id string) *Address {
	for i := range c.Addresses {
		if c.Addresses[i].ID == id {
			return &c.Addresses[i]
		}
	}
	return nil
}
func protect(data []byte, seal bool) ([]byte, error) {
	if len(data) == 0 || len(data) > maxConfig {
		return nil, errStorage
	}
	in := windows.DataBlob{Size: uint32(len(data)), Data: &data[0]}
	var out windows.DataBlob
	var err error
	if seal {
		err = windows.CryptProtectData(&in, nil, nil, 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out)
	} else {
		err = windows.CryptUnprotectData(&in, nil, nil, 0, nil, windows.CRYPTPROTECT_UI_FORBIDDEN, &out)
	}
	if err != nil {
		return nil, errStorage
	}
	defer windows.LocalFree(windows.Handle(unsafe.Pointer(out.Data)))
	raw := unsafe.Slice(out.Data, out.Size)
	defer clear(raw)
	if len(raw) > maxConfig {
		return nil, errStorage
	}
	return bytes.Clone(raw), nil
}
func save(path string, v any) error {
	raw, e := json.Marshal(v)
	if e != nil {
		return errStorage
	}
	defer clear(raw)
	data, e := protect(raw, true)
	if e != nil {
		return e
	}
	f, e := os.CreateTemp(filepath.Dir(path), ".pending-*")
	if e != nil {
		return errStorage
	}
	defer os.Remove(f.Name())
	if _, e = f.Write(data); e == nil {
		e = f.Sync()
	}
	if f.Close() != nil || e != nil || os.Rename(f.Name(), path) != nil {
		return errStorage
	}
	return nil
}
func read(path string, v any) error {
	f, e := os.Open(path)
	if e != nil {
		return e
	}
	defer f.Close()
	data, e := io.ReadAll(io.LimitReader(f, maxConfig+1))
	if e != nil {
		return errStorage
	}
	raw, e := protect(data, false)
	if e != nil {
		return e
	}
	defer clear(raw)
	if strict(raw, v) != nil {
		return errStorage
	}
	return nil
}
func load(path string) (config, error) {
	var c config
	err := read(path, &c)
	if os.IsNotExist(err) {
		c = config{Format: 1, Servers: []Service{{ID: "demo", Name: "离线示例", Kind: "demo", Key: secret(), Auto: true, Enabled: []string{"echo", "get_courses", "get_todos"}}}}
		return c, save(path, c)
	}
	if err != nil || c.Format != 1 {
		return config{}, errStorage
	}
	for _, s := range c.Servers {
		if len(s.Key) != 43 || !slugRE.MatchString(s.ID) {
			return config{}, errStorage
		}
	}
	for _, r := range c.Addresses {
		if len(r.Key) != 43 || !slugRE.MatchString(r.Slug) {
			return config{}, errStorage
		}
		if r.Review != "" && r.Review != "ask" && r.Review != "auto" && r.Review != "full" {
			return config{}, errStorage
		}
	}
	return c, nil
}
