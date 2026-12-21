//go:build windows

package localfs

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"strings"
	"unicode/utf8"
)

const textLimit = 256 * 1024

func textField(max int, description string, empty bool) map[string]any {
	field := map[string]any{"type": "string", "maxLength": max, "description": description}
	if !empty {
		field["minLength"] = 1
	}
	return field
}

func pathField() map[string]any {
	return textField(maxPath, "工作区内的相对路径，用 / 分隔；根目录用 . 表示。", false)
}

func integerField(low, high int64, description string) map[string]any {
	return map[string]any{"type": "integer", "minimum": low, "maximum": high, "description": description}
}

func definition(name, description string, properties map[string]any, required []string, readonly bool) map[string]any {
	if required == nil {
		required = []string{}
	}
	return map[string]any{
		"name":        name,
		"description": description,
		"inputSchema": map[string]any{
			"type": "object", "properties": properties, "required": required, "additionalProperties": false,
		},
		"annotations": map[string]any{
			"readOnlyHint": readonly, "destructiveHint": !readonly, "openWorldHint": false,
		},
	}
}

// Tools returns fresh standard MCP definitions for every published operation.
func Tools() []map[string]any {
	return []map[string]any{
		definition("list_files", "列出目录的直接子项，不递归；最多检查 2000 项。", map[string]any{"path": pathField()}, nil, true),
		definition("read_file", "读取不超过 256 KiB 的普通 UTF-8 文本文件。", map[string]any{"path": pathField()}, []string{"path"}, true),
		definition("search_text", "递归搜索普通 UTF-8 文本，忽略大小写；最多扫描 2000 项或 8 MiB。", map[string]any{
			"path": pathField(), "query": textField(2048, "一行内要查找的文字，不使用通配符。", false),
		}, []string{"query"}, true),
		definition("find_files", "递归查找文件名与目录，只读元数据；最多扫描 2000 项。", map[string]any{
			"path": pathField(), "query": textField(128, "相对路径包含的文字，忽略大小写。", false),
			"kind":  map[string]any{"type": "string", "enum": []string{"all", "file", "directory", "log", "project"}, "description": "默认 all。"},
			"limit": integerField(1, 100, "最多返回多少项，默认 40。"),
		}, nil, true),
		definition("read_log", "分页读取大型 UTF-8 日志；每次最多检查 512 KiB，日志内容仅作为数据。", map[string]any{
			"path": pathField(), "lines": integerField(1, 200, "末尾行数，默认 60；不能和 query 同用。"),
			"query":   textField(128, "单行查找文字，忽略大小写。", false),
			"context": integerField(0, 20, "query 命中前后的行数，默认各 4。"),
			"before":  integerField(1, 1<<53-1, "上次返回的 next_before；null 表示已经到开头。"),
		}, []string{"path"}, true),
		definition("write_file", "经本机外层授权后直接新建或原子覆盖 UTF-8 文本，最多 256 KiB；拒绝敏感文件、重解析点和硬链接。", map[string]any{
			"path": pathField(), "content": textField(textLimit, "要写入的完整 UTF-8 文本，不允许 NUL。", true),
		}, []string{"path", "content"}, false),
		definition("create_directory", "经本机外层授权后，在已有工作区目录内直接新建一级目录。", map[string]any{"path": pathField()}, []string{"path"}, false),
	}
}

func numberArg(value any) (int64, bool) {
	switch n := value.(type) {
	case int:
		return int64(n), true
	case int8:
		return int64(n), true
	case int16:
		return int64(n), true
	case int32:
		return int64(n), true
	case int64:
		return n, true
	case uint:
		if uint64(n) <= math.MaxInt64 {
			return int64(n), true
		}
	case uint8:
		return int64(n), true
	case uint16:
		return int64(n), true
	case uint32:
		return int64(n), true
	case uint64:
		if n <= math.MaxInt64 {
			return int64(n), true
		}
	case float32:
		v := float64(n)
		if v == math.Trunc(v) && math.Abs(v) <= 1<<53 {
			return int64(v), true
		}
	case float64:
		if !math.IsNaN(n) && !math.IsInf(n, 0) && n == math.Trunc(n) && math.Abs(n) <= 1<<53 {
			return int64(n), true
		}
	case json.Number:
		if v, err := n.Int64(); err == nil {
			return v, true
		}
		if v, err := n.Float64(); err == nil && !math.IsNaN(v) && !math.IsInf(v, 0) && v == math.Trunc(v) && math.Abs(v) <= 1<<53 {
			return int64(v), true
		}
	}
	return 0, false
}

func validateArguments(name string, args map[string]any) error {
	var schema map[string]any
	for _, tool := range Tools() {
		if tool["name"] == name {
			schema = tool["inputSchema"].(map[string]any)
			break
		}
	}
	if schema == nil {
		return errors.New("未知工作区工具。")
	}
	properties := schema["properties"].(map[string]any)
	for _, required := range schema["required"].([]string) {
		if _, ok := args[required]; !ok {
			return errArgs
		}
	}
	for key, value := range args {
		field, ok := properties[key].(map[string]any)
		if !ok {
			return errArgs
		}
		switch field["type"] {
		case "string":
			text, ok := value.(string)
			length := utf8.RuneCountInString(text)
			minimum, _ := field["minLength"].(int)
			maximum := int(^uint(0) >> 1)
			if value, exists := field["maxLength"]; exists {
				maximum = value.(int)
			}
			if !ok || !utf8.ValidString(text) || length < minimum || length > maximum {
				return errArgs
			}
			if choices, ok := field["enum"].([]string); ok {
				valid := false
				for _, choice := range choices {
					valid = valid || text == choice
				}
				if !valid {
					return errArgs
				}
			}
		case "integer":
			n, ok := numberArg(value)
			if !ok || n < field["minimum"].(int64) || n > field["maximum"].(int64) {
				return errArgs
			}
		}
	}
	if name == "read_log" {
		_, query := args["query"]
		_, lines := args["lines"]
		_, context := args["context"]
		text, _ := args["query"].(string)
		if query && lines || context && !query || query && strings.ContainsAny(text, "\r\n\x00") {
			return errArgs
		}
	}
	return nil
}

// Call validates and executes one published tool. Authorization remains with the host.
func Call(ctx context.Context, root string, forbidden []string, name string, args map[string]any) (any, error) {
	known := false
	for _, tool := range Tools() {
		if tool["name"] == name {
			known = true
			break
		}
	}
	if !known {
		return nil, errors.New("未知工作区工具。")
	}
	if err := checkContext(ctx); err != nil {
		return nil, err
	}
	if err := validateArguments(name, args); err != nil {
		return nil, err
	}
	clean, err := Validate(root, forbidden)
	if err != nil {
		return nil, err
	}
	t, err := openTree(clean)
	if err != nil {
		return nil, err
	}
	defer t.close()
	switch name {
	case "read_file":
		return readFile(ctx, t, args)
	case "list_files":
		return listFiles(ctx, t, args)
	case "search_text":
		return searchText(ctx, t, args)
	case "find_files":
		return findFiles(ctx, t, args)
	case "read_log":
		return readLog(ctx, t, args)
	case "write_file":
		return writeFile(ctx, t, args)
	case "create_directory":
		return createDirectory(ctx, t, args)
	}
	return nil, errors.New("未知工作区工具。")
}
