package bridge

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/modelcontextprotocol/go-sdk/jsonrpc"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// The gateway pins the entire tool descriptor when a fixed address is approved.
// The SDK's typed representation drops extension fields and fills absent hints.
// Keep only the original tools/list entries, never arbitrary RPC results.
type wireList struct {
	mcp.ResultBase
	Tools []json.RawMessage `json:"tools"`
}

type catalogTransport struct {
	mcp.Transport
	conn *catalogConn
}

func (t *catalogTransport) Connect(ctx context.Context) (mcp.Connection, error) {
	c, err := t.Transport.Connect(ctx)
	if err != nil {
		return nil, err
	}
	t.conn = &catalogConn{Connection: c, list: &wireList{Tools: []json.RawMessage{}}}
	return t.conn, nil
}

type catalogConn struct {
	mcp.Connection
	mu      sync.Mutex
	pending jsonrpc.ID // discovery requests are sequential
	list    *wireList  // nil once published
}

func (c *catalogConn) Write(ctx context.Context, msg jsonrpc.Message) error {
	if req, ok := msg.(*jsonrpc.Request); ok && req.Method == "tools/list" && req.IsCall() {
		c.mu.Lock()
		if c.list != nil {
			c.pending = req.ID
		}
		c.mu.Unlock()
	}
	return c.Connection.Write(ctx, msg)
}

func (c *catalogConn) Read(ctx context.Context) (jsonrpc.Message, error) {
	msg, err := c.Connection.Read(ctx)
	if res, ok := msg.(*jsonrpc.Response); ok && res.ID.IsValid() {
		c.mu.Lock()
		defer c.mu.Unlock()
		if c.list != nil && c.pending == res.ID {
			c.pending = jsonrpc.ID{}
			var page wireList
			if res.Error == nil && json.Unmarshal(res.Result, &page) == nil && page.Tools != nil {
				c.list.Tools = append(c.list.Tools, page.Tools...)
			} else {
				c.list = nil
			}
		}
	}
	return msg, err
}

// Reject mismatched or filtered entries instead of silently changing a grant.
func (c *catalogConn) finish(tools []*mcp.Tool) (*wireList, error) {
	c.mu.Lock()
	list := c.list
	c.list = nil
	c.mu.Unlock()
	invalid := errors.New("MCP 工具清单不一致。")
	if list == nil || len(list.Tools) != len(tools) {
		return nil, invalid
	}
	for i, raw := range list.Tools {
		var fields map[string]json.RawMessage
		var name string
		if json.Unmarshal(raw, &fields) != nil || json.Unmarshal(fields["name"], &name) != nil || tools[i].Name != name {
			return nil, invalid
		}
	}
	return list, nil
}

type parentSession struct {
	*mcp.ClientSession
	list *wireList
}

// ServeParent is the private, inherited pipe to the trusted gateway only.
// The parent needs the full catalog for its permission editor. It is the sole
// policy owner and only forwards authorized calls, never client credentials.
// Never use this as a public or loopback server. Server() starts deny-all.
func ServeParent(ctx context.Context, upstream, parent mcp.Transport) error {
	transport := &catalogTransport{Transport: upstream}
	start, cancel := context.WithTimeout(ctx, 30*time.Second)
	b, err := Connect(start, transport)
	cancel()
	if err != nil {
		return err
	}
	defer b.Close()
	list, err := transport.conn.finish(b.catalog)
	if err != nil {
		return err
	}
	session := &parentSession{b.upstream.(*mcp.ClientSession), list}
	names := make([]string, len(b.catalog))
	for i, tool := range b.catalog {
		names[i] = tool.Name
	}
	if err := b.Allow(names); err != nil {
		return err
	}
	owner, err := b.server(session).Connect(ctx, parent, nil)
	if err != nil {
		return err
	}
	defer owner.Close()
	defer b.stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-b.closed:
		// Only this channel closes. Peers continue using the same host pipe.
		return errors.New("upstream closed")
	}
}
