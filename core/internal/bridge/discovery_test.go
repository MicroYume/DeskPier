package bridge

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type discoveryPage struct {
	names []string
	next  string
	err   error
}

type discoveryFixture struct {
	mu       sync.Mutex
	pages    map[string]discoveryPage
	requests []string
}

func (f *discoveryFixture) middleware(next mcp.MethodHandler) mcp.MethodHandler {
	return func(ctx context.Context, method string, req mcp.Request) (mcp.Result, error) {
		request, ok := req.(*mcp.ListToolsRequest)
		if !ok {
			return next(ctx, method, req)
		}
		cursor := ""
		if request.Params != nil {
			cursor = request.Params.Cursor
		}
		f.mu.Lock()
		f.requests = append(f.requests, cursor)
		f.mu.Unlock()
		page, ok := f.pages[cursor]
		if !ok {
			return nil, fmt.Errorf("PRIVATE unexpected cursor %q", cursor)
		}
		if page.err != nil {
			return nil, page.err
		}
		tools := make([]*mcp.Tool, len(page.names))
		for i, name := range page.names {
			tools[i] = &mcp.Tool{Name: name, Description: "discovery fixture"}
		}
		return &mcp.ListToolsResult{Tools: tools, NextCursor: page.next}, nil
	}
}

func (f *discoveryFixture) cursors() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.requests)
}

func connectDiscovery(t *testing.T, ctx context.Context, pages map[string]discoveryPage) (*Bridge, *discoveryFixture, error) {
	t.Helper()
	fixture := &discoveryFixture{pages: pages}
	server := mcp.NewServer(
		&mcp.Implementation{Name: "discovery-fixture", Version: "1"},
		&mcp.ServerOptions{Capabilities: &mcp.ServerCapabilities{Tools: &mcp.ToolCapabilities{}}},
	)
	server.AddReceivingMiddleware(fixture.middleware)
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := server.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatalf("connect fixture: %v", err)
	}
	t.Cleanup(func() { _ = serverSession.Close() })
	bridge, err := Connect(ctx, clientTransport)
	if bridge != nil {
		t.Cleanup(func() { _ = bridge.Close() })
	}
	return bridge, fixture, err
}

func listDiscoveredTools(t *testing.T, ctx context.Context, bridge *Bridge) []string {
	t.Helper()
	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	serverSession, err := bridge.Server().Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatalf("connect bridge server: %v", err)
	}
	defer serverSession.Close()
	client := mcp.NewClient(&mcp.Implementation{Name: "discovery-observer", Version: "1"}, nil)
	clientSession, err := client.Connect(ctx, clientTransport, &mcp.ClientSessionOptions{ProtocolVersion: "2025-11-25"})
	if err != nil {
		t.Fatalf("connect observer: %v", err)
	}
	defer clientSession.Close()
	result, err := clientSession.ListTools(ctx, nil)
	if err != nil {
		t.Fatalf("list bridge tools: %v", err)
	}
	names := make([]string, len(result.Tools))
	for i, tool := range result.Tools {
		names[i] = tool.Name
	}
	return names
}

func numberedDiscoveryPages(count int, moreAfterLast bool) map[string]discoveryPage {
	pages := make(map[string]discoveryPage, count)
	cursor := ""
	for i := 0; i < count; i++ {
		next := ""
		if i+1 < count || moreAfterLast {
			next = fmt.Sprintf("cursor-%03d", i+1)
		}
		pages[cursor] = discoveryPage{
			names: []string{fmt.Sprintf("tool-%03d", i)},
			next:  next,
		}
		cursor = next
	}
	return pages
}

func TestDiscoveryOpaqueCursorsAndCrossPageOrder(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	const (
		second = "opaque::second/++=="
		third  = "opaque::第三页/?=not-an-index"
	)
	pages := map[string]discoveryPage{
		"":     {names: []string{"alpha", "beta"}, next: second},
		second: {names: []string{"gamma"}, next: third},
		third:  {names: []string{"delta", "epsilon"}},
	}
	bridge, fixture, err := connectDiscovery(t, ctx, pages)
	if err != nil {
		t.Fatalf("Connect: %v", err)
	}
	want := []string{"alpha", "beta", "gamma", "delta", "epsilon"}
	if err := bridge.Allow(want); err != nil {
		t.Fatalf("Allow: %v", err)
	}
	if got := listDiscoveredTools(t, ctx, bridge); !slices.Equal(got, want) {
		t.Fatalf("tools = %v, want %v", got, want)
	}
	if got, wantRequests := fixture.cursors(), []string{"", second, third}; !slices.Equal(got, wantRequests) {
		t.Fatalf("cursors = %q, want %q", got, wantRequests)
	}
}

func TestDiscoveryRejectsDuplicateAcrossPages(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	const second = "opaque duplicate page"
	pages := map[string]discoveryPage{
		"":     {names: []string{"alpha", "beta"}, next: second},
		second: {names: []string{"gamma", "beta"}},
	}
	bridge, fixture, err := connectDiscovery(t, ctx, pages)
	if err == nil || bridge != nil {
		t.Fatal("Connect published a bridge with a duplicate tool")
	}
	if got, want := err.Error(), "后端工具名称为空或重复。"; got != want {
		t.Fatalf("error = %q, want %q", got, want)
	}
	if got, want := fixture.cursors(), []string{"", second}; !slices.Equal(got, want) {
		t.Fatalf("cursors = %q, want %q", got, want)
	}
}

func TestDiscoveryAcceptsExactlyOneHundredPages(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	bridge, fixture, err := connectDiscovery(t, ctx, numberedDiscoveryPages(100, false))
	if err != nil {
		t.Fatalf("Connect rejected 100 pages: %v", err)
	}
	want := make([]string, 100)
	for i := range want {
		want[i] = fmt.Sprintf("tool-%03d", i)
	}
	if err := bridge.Allow(want); err != nil {
		t.Fatalf("Allow: %v", err)
	}
	if got := listDiscoveredTools(t, ctx, bridge); !slices.Equal(got, want) {
		t.Fatalf("tools = %v, want %v", got, want)
	}
	requests := fixture.cursors()
	if len(requests) != 100 {
		t.Fatalf("requests = %d, want 100; cursors = %q", len(requests), requests)
	}
	if requests[0] != "" || requests[99] != "cursor-099" {
		t.Fatalf("request boundaries = %q/%q, want empty/cursor-099", requests[0], requests[99])
	}
}

func TestDiscoveryRejectsOverflowWithoutRequestingPage101(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	bridge, fixture, err := connectDiscovery(t, ctx, numberedDiscoveryPages(100, true))
	if err == nil || bridge != nil {
		t.Fatal("Connect published a bridge beyond the page limit")
	}
	if got, want := err.Error(), "后端的工具清单超过分页上限。"; got != want {
		t.Fatalf("error = %q, want %q", got, want)
	}
	requests := fixture.cursors()
	if len(requests) != 100 {
		t.Fatalf("requests = %d, want exactly 100; cursors = %q", len(requests), requests)
	}
	if requests[99] != "cursor-099" || slices.Contains(requests, "cursor-100") {
		t.Fatalf("requested page 101: cursors = %q", requests)
	}
}

func TestDiscoveryLaterPageFailureIsSanitizedAndAtomic(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	const (
		second  = "opaque failing page"
		private = "PRIVATE backend path and exception"
	)
	pages := map[string]discoveryPage{
		"":     {names: []string{"alpha", "beta"}, next: second},
		second: {err: errors.New(private)},
	}
	bridge, fixture, err := connectDiscovery(t, ctx, pages)
	if err == nil || bridge != nil {
		t.Fatal("Connect published a partial tool catalog")
	}
	if got, want := err.Error(), "无法读取 MCP 工具清单。"; got != want {
		t.Fatalf("error = %q, want %q", got, want)
	}
	if strings.Contains(err.Error(), private) {
		t.Fatalf("error leaked backend exception: %v", err)
	}
	if got, want := fixture.cursors(), []string{"", second}; !slices.Equal(got, want) {
		t.Fatalf("cursors = %q, want %q", got, want)
	}
}

// The private pipe may return full wire descriptors only when their exact
// names, order and count agree with the SDK-validated catalog.
func TestDiscoveryRejectsAmbiguousWireCatalog(t *testing.T) {
	expected := []*mcp.Tool{{Name: "one"}, {Name: "two"}}
	for _, wire := range []string{
		`[{"name":"two"},{"name":"one"}]`,
		`[{"name":"one"}]`,
		`[{"Name":"one"},{"name":"two"}]`,
		`[{"name":"one"},{"name":"two"},{"name":"extra"}]`,
	} {
		c := &catalogConn{list: &wireList{}}
		if err := json.Unmarshal([]byte(wire), &c.list.Tools); err != nil {
			t.Fatal(err)
		}
		if list, err := c.finish(expected); err == nil || list != nil {
			t.Fatalf("accepted mismatched catalog: %s", wire)
		}
	}
}
