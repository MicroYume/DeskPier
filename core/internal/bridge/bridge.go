// Package bridge forwards ordinary MCP tools to one long-lived backend session.
// It does not authenticate clients. Its server belongs behind a single, already
// authenticated route; it must not be mounted on a public listener directly.
package bridge

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type backend interface {
	CallTool(context.Context, *mcp.CallToolParams) (*mcp.CallToolResult, error)
	Close() error
}

type Bridge struct {
	upstream backend
	catalog  []*mcp.Tool // immutable, in backend order
	serial   chan struct{}
	mu       sync.Mutex
	allowed  map[string]bool
	grant    context.Context // canceled on every change, including revoke and re-enable
	revoke   context.CancelFunc
	closed   chan struct{}
}

// Connect does a single handshake and a bounded discovery. Access starts empty.
// The caller owns the lifetime of the returned bridge and must call Close.
func Connect(ctx context.Context, transport mcp.Transport) (*Bridge, error) {
	client := mcp.NewClient(&mcp.Implementation{Name: "DeskPier", Version: "dev"}, nil)
	// Match the currently shipped Python gateway's protocol ceiling.
	session, err := client.Connect(ctx, transport, &mcp.ClientSessionOptions{ProtocolVersion: "2025-11-25"})
	if err != nil {
		return nil, errors.New("无法连接 MCP 后端。")
	}
	tools, err := discover(ctx, session.ListTools)
	if err != nil {
		session.Close()
		return nil, err
	}
	b := newBridge(session, tools)
	go func() {
		session.Wait()
		b.stop()
	}()
	return b, nil
}

func discover(ctx context.Context, list func(context.Context, *mcp.ListToolsParams) (*mcp.ListToolsResult, error)) ([]*mcp.Tool, error) {
	seen := make(map[string]bool)
	var tools []*mcp.Tool
	cursor := ""
	for range 100 {
		page, err := list(ctx, &mcp.ListToolsParams{Cursor: cursor})
		if err != nil || page == nil {
			return nil, errors.New("无法读取 MCP 工具清单。")
		}
		for _, tool := range page.Tools {
			if tool == nil || tool.Name == "" || seen[tool.Name] {
				return nil, errors.New("后端工具名称为空或重复。")
			}
			seen[tool.Name] = true
			tools = append(tools, tool)
		}
		cursor = page.NextCursor
		if cursor == "" {
			return tools, nil
		}
	}
	return nil, errors.New("后端的工具清单超过分页上限。")
}

func newBridge(session backend, tools []*mcp.Tool) *Bridge {
	grant, cancel := context.WithCancel(context.Background())
	return &Bridge{upstream: session, catalog: tools, serial: make(chan struct{}, 1), grant: grant, revoke: cancel, closed: make(chan struct{})}
}

// Allow replaces the complete allowlist. A stale selection changes nothing.
func (b *Bridge) Allow(names []string) error {
	next := make(map[string]bool, len(b.catalog))
	for _, t := range b.catalog {
		next[t.Name] = false
	}
	for _, name := range names {
		if _, ok := next[name]; !ok {
			return errors.New("工具清单已变动，请刷新。")
		}
		next[name] = true
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.grant.Err() != nil {
		return errors.New("服务已停止。")
	}
	b.revoke()
	b.grant, b.revoke = context.WithCancel(context.Background())
	b.allowed = next
	return nil
}

func (b *Bridge) stop() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.grant.Err() == nil {
		b.revoke()
		b.allowed = nil
		close(b.closed)
	}
}

func (b *Bridge) Close() error {
	b.stop()
	return b.upstream.Close()
}

func (b *Bridge) list() *mcp.ListToolsResult {
	b.mu.Lock()
	defer b.mu.Unlock()
	out := &mcp.ListToolsResult{Tools: []*mcp.Tool{}}
	for _, t := range b.catalog {
		if b.allowed[t.Name] {
			out.Tools = append(out.Tools, t)
		}
	}
	return out
}

func failure(message string) *mcp.CallToolResult {
	return &mcp.CallToolResult{IsError: true, Content: []mcp.Content{&mcp.TextContent{Text: message}}}
}

func (b *Bridge) call(ctx context.Context, p *mcp.CallToolParamsRaw) *mcp.CallToolResult {
	res, err := b.forward(ctx, p)
	if err != nil {
		return failure(err.Error())
	}
	return res
}

// The parent distinguishes interruptions from tool errors. Never leak the upstream error.
func (b *Bridge) forward(ctx context.Context, p *mcp.CallToolParamsRaw) (*mcp.CallToolResult, error) {
	b.mu.Lock()
	allowed, grant := b.allowed[p.Name], b.grant
	b.mu.Unlock()
	if !allowed {
		return failure("该工具未获授权或服务已停止。"), nil
	}
	args := bytes.TrimSpace(p.Arguments)
	if len(args) == 0 {
		args = []byte("{}")
	} else if args[0] != '{' {
		return failure("工具参数须为对象。"), nil
	}

	// A queued request cannot inherit a later authorization. Never hold mu
	// while waiting for a slot or the backend, so revocation stays responsive.
	const revoked = "调用权限已撤销。"
	interrupted := errors.New("调用中断，请检查服务状态。")
	select {
	case b.serial <- struct{}{}:
		defer func() { <-b.serial }()
	case <-ctx.Done():
		return nil, interrupted
	case <-grant.Done():
		return failure(revoked), nil
	}
	callCtx, cancel := context.WithTimeout(ctx, 120*time.Second)
	defer cancel()
	stop := context.AfterFunc(grant, cancel)
	defer stop()
	if grant.Err() != nil {
		return failure(revoked), nil
	}
	if callCtx.Err() != nil {
		return nil, interrupted
	}
	// Preserve JSON number precision; do not pass client credentials or other
	// transport-specific metadata from one session through to another.
	result, err := b.upstream.CallTool(callCtx, &mcp.CallToolParams{Name: p.Name, Arguments: json.RawMessage(args)})
	if grant.Err() != nil {
		return failure(revoked), nil
	}
	if err != nil || result == nil || callCtx.Err() != nil {
		return nil, interrupted
	}
	return result, nil
}

// Server exposes tools only. Resolve both listing and invocation from the live
// policy instead of registering copies of handlers that can outlive a grant.
func (b *Bridge) Server() *mcp.Server {
	return b.server(nil)
}

func (b *Bridge) server(host *parentSession) *mcp.Server {
	s := mcp.NewServer(&mcp.Implementation{Name: "DeskPier", Version: "dev"}, &mcp.ServerOptions{
		Capabilities: &mcp.ServerCapabilities{Tools: &mcp.ToolCapabilities{}},
	})
	s.AddReceivingMiddleware(func(next mcp.MethodHandler) mcp.MethodHandler {
		return func(ctx context.Context, method string, req mcp.Request) (mcp.Result, error) {
			if host != nil && method == "ping" {
				pingCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
				defer cancel()
				if host.Ping(pingCtx, nil) != nil {
					return nil, errors.New("MCP 服务未响应。")
				}
			}
			switch r := req.(type) {
			case *mcp.ListToolsRequest:
				if host != nil {
					return host.list, nil
				}
				return b.list(), nil
			case *mcp.CallToolRequest:
				if r.Params == nil {
					return failure("缺少工具参数。"), nil
				}
				if host != nil {
					return b.forward(ctx, r.Params)
				}
				return b.call(ctx, r.Params), nil
			default:
				return next(ctx, method, req)
			}
		}
	})
	return s
}

// Catalog returns the immutable tools for local review, including disabled ones.
func (b *Bridge) Catalog() []*mcp.Tool  { return append([]*mcp.Tool(nil), b.catalog...) }
func (b *Bridge) Done() <-chan struct{} { return b.closed }

// Invoke rechecks the live allowlist and the original grant after queueing.
func (b *Bridge) Invoke(ctx context.Context, p *mcp.CallToolParamsRaw) *mcp.CallToolResult {
	return b.call(ctx, p)
}
