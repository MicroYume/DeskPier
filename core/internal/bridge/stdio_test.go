package bridge

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func demoCommand(t *testing.T, ctx context.Context) *exec.Cmd {
	t.Helper()
	root, err := filepath.Abs("../../..")
	if err != nil {
		t.Fatal(err)
	}
	python := os.Getenv("DESKPIER_TEST_PYTHON")
	if python == "" {
		python = filepath.Join(root, ".venv", "Scripts", "python.exe")
		if _, err := os.Stat(python); os.IsNotExist(err) {
			t.Skip("set DESKPIER_TEST_PYTHON to a Python with the project dependencies")
		}
	}
	cmd := exec.CommandContext(ctx, python, "-I", "-B", "-X", "utf8", filepath.Join(root, "gateway", "demo.py"))
	cmd.Dir = t.TempDir()
	return cmd
}

// Exercise both transports, not just the methods on Bridge. The demo has a
// process-local, single-use cursor: reconnecting per HTTP request breaks page 2.
func TestHTTPToPythonStdio(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	cmd := demoCommand(t, ctx)
	b, err := Connect(ctx, &mcp.CommandTransport{Command: cmd})
	if err != nil {
		t.Fatal(err)
	}
	defer b.Close()
	path := "/" + rand.Text()
	mux := http.NewServeMux()
	endpoint := b.Server()
	mux.Handle(path, mcp.NewStreamableHTTPHandler(func(*http.Request) *mcp.Server { return endpoint },
		&mcp.StreamableHTTPOptions{Stateless: true, JSONResponse: true}))
	server := httptest.NewServer(mux)
	defer server.Close()
	client := mcp.NewClient(&mcp.Implementation{Name: "fixture", Version: "1"}, nil)
	session, err := client.Connect(ctx, &mcp.StreamableClientTransport{
		Endpoint: server.URL + path, HTTPClient: server.Client(), DisableStandaloneSSE: true, MaxRetries: -1,
	}, &mcp.ClientSessionOptions{ProtocolVersion: "2025-11-25"})
	if err != nil {
		t.Fatal(err)
	}
	defer session.Close()
	list := func(want ...string) {
		t.Helper()
		r, err := session.ListTools(ctx, nil)
		if err != nil {
			t.Fatal(err)
		}
		var got []string
		for _, tool := range r.Tools {
			got = append(got, tool.Name)
		}
		if !slices.Equal(want, got) {
			t.Fatalf("tools = %v, want %v", got, want)
		}
	}
	call := func(name string, args map[string]any, wantError bool) map[string]any {
		t.Helper()
		if args == nil {
			args = map[string]any{}
		}
		r, err := session.CallTool(ctx, &mcp.CallToolParams{Name: name, Arguments: args})
		if err != nil {
			t.Fatal(err)
		}
		if r.IsError != wantError {
			t.Fatalf("%s: unexpected error flag %v, content: %v", name, r.IsError, r.Content)
		}
		if wantError {
			if len(r.Content) != 1 {
				t.Fatalf("%s: missing error details", name)
			}
			message := r.Content[0].(*mcp.TextContent).Text
			if name == "get_todos" {
				if !strings.Contains(message, "游标已失效，请重新查询") {
					t.Fatalf("lost demo tool error: %s", message)
				}
			} else if message != "该工具未获授权或服务已停止。" {
				t.Fatalf("unexpected permission error: %s", message)
			}
			return nil
		}
		data, ok := r.StructuredContent.(map[string]any)
		if !ok || len(r.Content) == 0 {
			t.Fatalf("missing %s result", name)
		}
		return data
	}
	list()
	if err := b.Allow([]string{"get_todos", "get_courses", "get_todos"}); err != nil {
		t.Fatal(err)
	}
	list("get_courses", "get_todos")
	if err := b.Allow([]string{"echo", "unknown"}); err == nil {
		t.Fatal("accepted unknown tool")
	}
	list("get_courses", "get_todos")
	call("echo", map[string]any{"text": "blocked"}, true)
	call("missing", nil, true)
	courses := call("get_courses", nil, false)
	got, _ := json.Marshal(courses["courses"])
	if string(got) != `["天文观测入门","园艺基础"]` || courses["demo"] != true {
		t.Fatal("wrong demo results")
	}
	first := call("get_todos", nil, false)
	cursor, ok := first["next"].(string)
	if !ok || cursor == "" || first["complete"] != false {
		t.Fatal("missing first page cursor")
	}
	args := map[string]any{"cursor": cursor}
	second := call("get_todos", args, false)
	items, _ := json.Marshal(second["items"])
	if next, ok := second["next"]; !ok || next != nil || second["complete"] != true || string(items) != `["观察叶片"]` {
		t.Fatal("second page mismatch")
	}
	call("get_todos", args, true)
	unused := call("get_todos", nil, false)["next"].(string)
	if err := b.Allow([]string{"echo"}); err != nil {
		t.Fatal(err)
	}
	list("echo")
	call("get_courses", nil, true)
	if call("echo", map[string]any{"text": "DeskPier · 中文"}, false)["text"] != "DeskPier · 中文" {
		t.Fatal("echo changed")
	}
	if err := b.Close(); err != nil {
		t.Fatal(err)
	}
	if cmd.ProcessState == nil || !cmd.ProcessState.Exited() {
		t.Fatal("stdio child not reaped")
	}
	list()
	call("echo", map[string]any{"text": "closed"}, true)
	if b.Allow([]string{"echo"}) == nil {
		t.Fatal("closed session gained access")
	}
	restarted, err := Connect(ctx, &mcp.CommandTransport{Command: demoCommand(t, ctx)})
	if err != nil {
		t.Fatal(err)
	}
	defer restarted.Close()
	if len(restarted.list().Tools) != 0 {
		t.Fatal("inherited old permissions")
	}
	if err := restarted.Allow([]string{"get_todos"}); err != nil {
		t.Fatal(err)
	}
	old, _ := json.Marshal(map[string]string{"cursor": unused})
	result := restarted.call(ctx, &mcp.CallToolParamsRaw{Name: "get_todos", Arguments: old})
	if !result.IsError || !strings.Contains(result.Content[0].(*mcp.TextContent).Text, "游标已失效，请重新查询") {
		t.Fatal("unused cursor survived restart")
	}
}
