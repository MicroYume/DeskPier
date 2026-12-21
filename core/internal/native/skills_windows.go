//go:build windows

package native

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"

	"deskpier.local/core/internal/skillpack"
	"deskpier.local/core/internal/winjob"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

var invalidPack = errors.New("请提供含有效 SKILL.md 的可信目录，去掉隐藏文件、凭据及不支持的格式。最多 128 个文件，共 2 MiB。")

func packageService(files map[string][]byte) (Service, error) {
	if skillpack.Validate(files) != nil {
		return Service{}, invalidPack
	}
	raw := files["SKILL.md"]
	if len(raw) > 48<<10 {
		return Service{}, invalidPack
	}
	text := strings.TrimPrefix(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\ufeff")
	head, body, ok := strings.Cut(text, "\n---\n")
	if !ok || !strings.HasPrefix(head, "---\n") || strings.TrimSpace(body) == "" {
		return Service{}, invalidPack
	}
	var name string
	for _, line := range strings.Split(head, "\n") {
		if key, val, ok := strings.Cut(line, ":"); ok && key == "name" {
			if name != "" {
				return Service{}, invalidPack
			}
			name = strings.Trim(strings.TrimSpace(val), "\"'")
			if !slugRE.MatchString(name) {
				return Service{}, invalidPack
			}
		}
	}
	if name == "" {
		return Service{}, invalidPack
	}
	return Service{Kind: "skill", Name: name, Files: files, Content: string(raw), Enabled: []string{"list_skills", "read_skill", "read_skill_file"}}, nil
}

// Only accept a single quoted scalar and optional trailing comment. A #
// within the quoted description is literal, including one preceded by a space.
var quotedDescription = regexp.MustCompile(`^("(?:[^"\\]|\\.)*"|'(?:[^']|'')*')(?:[ \t]+#.*)?$`)

// Only display the designated top-level metadata. Never fall back to the
// first paragraph of a skill, script contents or arbitrary YAML values.
func skillDescription(raw string) string {
	text := strings.TrimPrefix(strings.ReplaceAll(raw, "\r\n", "\n"), "\ufeff")
	head, _, ok := strings.Cut(text, "\n---\n")
	if !ok || !strings.HasPrefix(head, "---\n") {
		return ""
	}
	lines := strings.Split(head, "\n")
	for i, line := range lines {
		value, found := strings.CutPrefix(line, "description:")
		if !found {
			continue
		}
		value = strings.TrimSpace(value)
		if strings.HasPrefix(value, "#") {
			return ""
		}
		if strings.HasPrefix(value, "\"") || strings.HasPrefix(value, "'") {
			parts := quotedDescription.FindStringSubmatch(value)
			if parts == nil {
				return ""
			}
			value = parts[1]
		} else {
			for pos, ch := range value {
				if ch == '#' && pos > 0 && (value[pos-1] == ' ' || value[pos-1] == '\t') {
					value = strings.TrimSpace(value[:pos])
					break
				}
			}
		}
		switch value {
		case "|", "|-", "|+", ">", ">-", ">+":
			chunks := []string{}
			for _, next := range lines[i+1:] {
				if next != "" && !strings.HasPrefix(next, " ") {
					break
				}
				chunks = append(chunks, strings.TrimSpace(next))
			}
			value = strings.Join(chunks, " ")
		default:
			if strings.HasPrefix(value, "\"") {
				var unquoted string
				if json.Unmarshal([]byte(value), &unquoted) != nil {
					return ""
				}
				value = unquoted
			} else if strings.HasPrefix(value, "'") && strings.HasSuffix(value, "'") && len(value) > 1 {
				value = strings.ReplaceAll(value[1:len(value)-1], "''", "'")
			}
		}
		runes := []rune(strings.Join(strings.Fields(value), " "))
		if len(runes) > 512 {
			return string(runes[:511]) + "…"
		}
		return string(runes)
	}
	return ""
}

func indexSkill(s Service) M {
	files, scripts := []string{}, []string{}
	for path := range s.Files {
		if strings.EqualFold(filepath.Ext(path), ".py") {
			scripts = append(scripts, path)
		} else if path != "SKILL.md" {
			files = append(files, path)
		}
	}
	slices.Sort(files)
	slices.Sort(scripts)
	return M{"name": s.Name, "files": files, "scripts": scripts}
}
func packageTool(script bool) *mcp.Tool {
	name, desc, key := "read_skill_file", "读取该 Skill 快照内的 UTF-8 配套文件。先用 list_skills 查询路径。", "path"
	if script {
		name, desc, key = "run_skill_script", "用本机外部 python.exe 运行已绑定 Skill 的 .py 脚本。需要工作区终端权限，默认逐次审批，args 为独立字符串。", "script"
	}
	props := M{"name": M{"type": "string"}, key: M{"type": "string"}}
	if script {
		props["args"] = M{"type": "array", "maxItems": 64, "items": M{"type": "string"}}
	}
	return &mcp.Tool{Name: name, Description: desc, InputSchema: M{"type": "object", "properties": props, "required": []string{"name", key}, "additionalProperties": false}}
}

// A script needs the file grant on the Skill AND both execution tools on the
// workspace. Hold the original grant throughout approval, execution and pickup.
type scriptGrant struct {
	files  map[string][]byte
	access context.Context
}

func (a *App) scriptGrants(ids []string) map[string]scriptGrant {
	out := map[string]scriptGrant{}
	for _, id := range ids {
		if !a.running(id) {
			continue
		}
		s := a.config.service(id)
		if s.Kind != "skill" || !slices.Contains(s.Enabled, "read_skill_file") {
			continue
		}
		for path := range s.Files {
			if strings.EqualFold(filepath.Ext(path), ".py") {
				out[s.Name] = scriptGrant{s.Files, a.runs[id].access.ctx}
				break
			}
		}
	}
	return out
}

type invocation struct {
	Name, Script string
	Args         []string
	grant        scriptGrant
}

func (b binding) scriptCall(raw json.RawMessage) *invocation {
	// encoding/json silently turns a null argument in []string into "".
	var input M
	if strict(raw, &input) != nil {
		return nil
	}
	var v invocation
	v.Name, _ = input["name"].(string)
	v.Script, _ = input["script"].(string)
	if v.Name == "" || !strings.EqualFold(filepath.Ext(v.Script), ".py") {
		return nil
	}
	if rawArgs, present := input["args"]; present {
		args, ok := rawArgs.([]any)
		if !ok || len(args) > 64 || len(input) != 3 {
			return nil
		}
		for _, arg := range args {
			text, ok := arg.(string)
			if !ok {
				return nil
			}
			v.Args = append(v.Args, text)
		}
	} else if len(input) != 2 {
		return nil
	}
	v.grant = b.scripts[v.Name]
	if _, ok := v.grant.files[v.Script]; !ok || v.grant.access.Err() != nil {
		return nil
	}
	total := 0
	for _, arg := range v.Args {
		total += utf8.RuneCountInString(arg)
		if total > 4096 || strings.IndexFunc(arg, func(r rune) bool { return !unicode.IsPrint(r) }) >= 0 {
			return nil
		}
	}
	return &v
}
func (v *invocation) execute(ctx context.Context, root, parent string) (M, error) {
	cmd, e := command(Launch{Command: "python.exe", Cwd: root})
	if e != nil {
		return nil, errors.New("该 Skill 需要外部 python.exe。请将 Python 3 加入 PATH 后重新启动网关，或只使用文本工具。")
	}
	if ctx.Err() != nil || v.grant.access.Err() != nil {
		return nil, errStale
	}
	base, clean, e := skillpack.Materialize(v.grant.files, parent)
	if e != nil {
		return nil, invalidPack
	}
	defer clean()
	args := []string{cmd.Path, "-s", "-B", "-X", "utf8", filepath.Join(base, filepath.FromSlash(v.Script))}
	args = append(args, v.Args...)
	env := envMap()
	env["DESKPIER_SKILL_DIR"] = base
	env["DESKPIER_WORKSPACE"] = root
	env["PYTHONPATH"] = base
	job := winjob.Job{Version: 1, Args: args, Dir: root, Env: env, Capture: true, TimeoutMS: 120000}
	return runCommand(ctx, job, func() error {
		if v.grant.access.Err() != nil {
			return errStale
		}
		return ctx.Err()
	})
}
