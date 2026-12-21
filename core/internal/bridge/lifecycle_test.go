package bridge

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type lifecycleResponse struct {
	result *mcp.CallToolResult
	err    error
}

type lifecycleRequest struct {
	params   *mcp.CallToolParams
	response chan lifecycleResponse
}

// lifecycleBackend deliberately ignores cancellation after accepting a call.
// The test controls when a late result or error becomes visible to Bridge.call.
type lifecycleBackend struct {
	requests  chan *lifecycleRequest
	closed    chan struct{}
	closeOnce sync.Once
	mu        sync.Mutex
	calls     []*mcp.CallToolParams
}

func newLifecycleBackend() *lifecycleBackend {
	return &lifecycleBackend{requests: make(chan *lifecycleRequest, 8), closed: make(chan struct{})}
}

func (b *lifecycleBackend) CallTool(ctx context.Context, p *mcp.CallToolParams) (*mcp.CallToolResult, error) {
	b.mu.Lock()
	b.calls = append(b.calls, p)
	b.mu.Unlock()
	request := &lifecycleRequest{params: p, response: make(chan lifecycleResponse, 1)}
	select {
	case b.requests <- request:
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-b.closed:
		return nil, errors.New("PRIVATE synthetic backend close")
	}
	select {
	case response := <-request.response:
		return response.result, response.err
	case <-b.closed:
		return nil, errors.New("PRIVATE synthetic backend close")
	}
}

func (b *lifecycleBackend) Close() error {
	b.closeOnce.Do(func() { close(b.closed) })
	return nil
}

func (b *lifecycleBackend) callParams() []*mcp.CallToolParams {
	b.mu.Lock()
	defer b.mu.Unlock()
	return append([]*mcp.CallToolParams(nil), b.calls...)
}

// Done marks the point at which a queued call has captured its grant and is
// evaluating Bridge.call's select. It avoids relying on scheduler timing.
type lifecycleObservedContext struct {
	context.Context
	once    sync.Once
	entered chan struct{}
}

func (c *lifecycleObservedContext) Done() <-chan struct{} {
	c.once.Do(func() { close(c.entered) })
	return c.Context.Done()
}

func lifecycleReceive[T any](t *testing.T, ctx context.Context, ch <-chan T) T {
	t.Helper()
	select {
	case value := <-ch:
		return value
	case <-ctx.Done():
		var zero T
		t.Fatalf("lifecycle fixture exceeded its bound: %v", ctx.Err())
		return zero
	}
}

func startLifecycleCall(ctx context.Context, b *Bridge, name, arguments string) <-chan *mcp.CallToolResult {
	done := make(chan *mcp.CallToolResult, 1)
	go func() {
		done <- b.call(ctx, &mcp.CallToolParamsRaw{Name: name, Arguments: json.RawMessage(arguments)})
	}()
	return done
}

func lifecycleArguments(t *testing.T, params *mcp.CallToolParams) string {
	t.Helper()
	arguments, ok := params.Arguments.(json.RawMessage)
	if !ok {
		t.Fatalf("backend arguments type = %T, want json.RawMessage", params.Arguments)
	}
	return string(arguments)
}

func lifecycleResultText(t *testing.T, result *mcp.CallToolResult) string {
	t.Helper()
	if result == nil || len(result.Content) != 1 {
		t.Fatalf("result content = %#v, want one text item", result)
	}
	text, ok := result.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("result content type = %T, want *mcp.TextContent", result.Content[0])
	}
	return text.Text
}

func requireLifecycleError(t *testing.T, result *mcp.CallToolResult, want string) {
	t.Helper()
	if result == nil || !result.IsError {
		t.Fatalf("result = %#v, want isError", result)
	}
	if got := lifecycleResultText(t, result); got != want {
		t.Fatalf("error = %q, want %q", got, want)
	}
}

func TestLifecycleRevokeAndReauthorizeIsolatesInflightAndQueuedCalls(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	backend := newLifecycleBackend()
	bridge := newBridge(backend, []*mcp.Tool{{Name: "run"}})
	t.Cleanup(func() { _ = bridge.Close() })

	requireLifecycleError(t, bridge.call(ctx, &mcp.CallToolParamsRaw{Name: "run"}),
		"该工具未获授权或服务已停止。")
	if got := len(backend.callParams()); got != 0 {
		t.Fatalf("unauthorized backend calls = %d, want 0", got)
	}
	if err := bridge.Allow([]string{"run"}); err != nil {
		t.Fatal(err)
	}

	const firstArguments = `{"request":"first"}`
	firstDone := startLifecycleCall(ctx, bridge, "run", firstArguments)
	first := lifecycleReceive(t, ctx, backend.requests)

	queuedContext := &lifecycleObservedContext{Context: ctx, entered: make(chan struct{})}
	queuedDone := startLifecycleCall(queuedContext, bridge, "run", `{"request":"queued"}`)
	lifecycleReceive(t, ctx, queuedContext.entered)

	// Reauthorization is also revocation of every call from the previous grant.
	if err := bridge.Allow([]string{"run"}); err != nil {
		t.Fatal(err)
	}
	requireLifecycleError(t, lifecycleReceive(t, ctx, queuedDone), "调用权限已撤销。")

	const privateLateResult = "PRIVATE late result from the revoked grant"
	first.response <- lifecycleResponse{result: &mcp.CallToolResult{
		Content: []mcp.Content{&mcp.TextContent{Text: privateLateResult}},
	}}
	revoked := lifecycleReceive(t, ctx, firstDone)
	requireLifecycleError(t, revoked, "调用权限已撤销。")
	if strings.Contains(lifecycleResultText(t, revoked), privateLateResult) {
		t.Fatal("revoked call leaked its late backend result")
	}

	const freshArguments = `{"request":"fresh"}`
	freshDone := startLifecycleCall(ctx, bridge, "run", freshArguments)
	fresh := lifecycleReceive(t, ctx, backend.requests)
	if got := lifecycleArguments(t, fresh.params); got != freshArguments {
		t.Fatalf("first call after reauthorization = %s, want the fresh request", got)
	}
	fresh.response <- lifecycleResponse{result: &mcp.CallToolResult{
		Content: []mcp.Content{&mcp.TextContent{Text: "fresh result"}},
	}}
	freshResult := lifecycleReceive(t, ctx, freshDone)
	if freshResult.IsError || lifecycleResultText(t, freshResult) != "fresh result" {
		t.Fatalf("fresh result was not preserved: %#v", freshResult)
	}

	calls := backend.callParams()
	if len(calls) != 2 || lifecycleArguments(t, calls[0]) != firstArguments ||
		lifecycleArguments(t, calls[1]) != freshArguments {
		t.Fatalf("backend calls replayed or changed: %#v", calls)
	}
	select {
	case extra := <-backend.requests:
		t.Fatalf("unexpected replay reached backend: %#v", extra.params)
	default:
	}
}

func TestLifecycleSanitizesBackendErrorsAndPreservesToolErrors(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	backend := newLifecycleBackend()
	bridge := newBridge(backend, []*mcp.Tool{{Name: "run"}})
	t.Cleanup(func() { _ = bridge.Close() })
	if err := bridge.Allow([]string{"run"}); err != nil {
		t.Fatal(err)
	}

	const private = "PRIVATE command, path, token and backend exception"
	failed := startLifecycleCall(ctx, bridge, "run", `{"input":"PUBLIC fixture argument"}`)
	request := lifecycleReceive(t, ctx, backend.requests)
	request.response <- lifecycleResponse{
		result: &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: private}}},
		err:    errors.New(private),
	}
	failure := lifecycleReceive(t, ctx, failed)
	requireLifecycleError(t, failure, "调用中断，请检查服务状态。")
	if strings.Contains(lifecycleResultText(t, failure), private) {
		t.Fatal("backend exception or private result leaked")
	}

	returned := startLifecycleCall(ctx, bridge, "run", `{}`)
	request = lifecycleReceive(t, ctx, backend.requests)
	want := &mcp.CallToolResult{
		IsError:           true,
		Content:           []mcp.Content{&mcp.TextContent{Text: "backend tool rejected the request"}},
		StructuredContent: map[string]any{"reason": "fixture"},
	}
	request.response <- lifecycleResponse{result: want}
	if got := lifecycleReceive(t, ctx, returned); got != want {
		t.Fatalf("backend tool error was rewritten: got %#v, want identical result %#v", got, want)
	}
}

func TestLifecycleCloseRevokesInflightAndQueuedCalls(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	backend := newLifecycleBackend()
	bridge := newBridge(backend, []*mcp.Tool{{Name: "run"}})
	t.Cleanup(func() { _ = bridge.Close() })
	if err := bridge.Allow([]string{"run"}); err != nil {
		t.Fatal(err)
	}

	inflightDone := startLifecycleCall(ctx, bridge, "run", `{"request":"inflight"}`)
	lifecycleReceive(t, ctx, backend.requests)
	queuedContext := &lifecycleObservedContext{Context: ctx, entered: make(chan struct{})}
	queuedDone := startLifecycleCall(queuedContext, bridge, "run", `{"request":"queued"}`)
	lifecycleReceive(t, ctx, queuedContext.entered)

	if err := bridge.Close(); err != nil {
		t.Fatal(err)
	}
	requireLifecycleError(t, lifecycleReceive(t, ctx, inflightDone), "调用权限已撤销。")
	requireLifecycleError(t, lifecycleReceive(t, ctx, queuedDone), "调用权限已撤销。")
	if err := bridge.Allow([]string{"run"}); err == nil || err.Error() != "服务已停止。" {
		t.Fatalf("Allow after Close = %v, want stopped error", err)
	}
	requireLifecycleError(t, bridge.call(ctx, &mcp.CallToolParamsRaw{Name: "run"}),
		"该工具未获授权或服务已停止。")
	if got := len(backend.callParams()); got != 1 {
		t.Fatalf("backend calls after Close = %d, want only the original inflight call", got)
	}
	select {
	case extra := <-backend.requests:
		t.Fatalf("queued or post-Close call reached backend: %#v", extra.params)
	default:
	}
}
