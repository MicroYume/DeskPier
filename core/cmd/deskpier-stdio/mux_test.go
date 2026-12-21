package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/jsonrpc"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// All channels use the same inner JSON-RPC ID. The channel, never the request
// ID, tool name, or an embedded control-looking message, determines delivery.
func TestSharedPipeIsolationAndNoReplay(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	host, worker := mcp.NewInMemoryTransports()
	client, _ := host.Connect(ctx)
	server, _ := worker.Connect(ctx)
	defer client.Close()
	starts := make(chan uint64, 8)
	done := make(chan error, 1)
	go func() {
		done <- multiplex(ctx, server, func(s *channel, raw json.RawMessage) {
			starts <- s.id
			if string(raw) == `"stall"` {
				<-s.ctx.Done()
				return
			}
			for {
				msg, err := s.Read(s.ctx)
				if err != nil || s.Write(s.ctx, msg) != nil {
					return
				}
			}
		})
	}()
	send := func(id uint64, op, data string) {
		t.Helper()
		if err := writeFrame(ctx, client, frame{id, op, json.RawMessage(data)}); err != nil {
			t.Fatal(err)
		}
	}
	read := func(id uint64, op, method string) {
		t.Helper()
		msg, err := client.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		req := msg.(*jsonrpc.Request)
		var f frame
		if req.Method != muxMethod || json.Unmarshal(req.Params, &f) != nil || f.Channel != id || f.Op != op {
			t.Fatalf("wrong envelope: %s", req.Params)
		}
		if method != "" {
			m, err := jsonrpc.DecodeMessage(f.Data)
			if err != nil || m.(*jsonrpc.Request).Method != method {
				t.Fatal("wrong nested message")
			}
		} else if len(f.Data) > 0 {
			t.Fatal("close included data")
		}
	}
	send(1, "open", `"stall"`)
	send(2, "open", `{}`)
	send(2, "message", `{"jsonrpc":"2.0","method":"notifications/deskpier/mux-v1","id":1,"params":{"channel":1,"op":"close"}}`)
	read(2, "message", muxMethod)
	send(1, "close", "")
	read(1, "closed", "")
	send(1, "open", `{}`)
	send(2, "open", `{}`)
	send(1, "message", `{"jsonrpc":"2.0","method":"old","id":1}`)
	send(3, "open", `{}`)
	send(3, "message", `{"jsonrpc":"2.0","method":"new","id":1}`)
	read(3, "message", "new")
	send(3, "message", `{"invalid":true}`)
	read(3, "closed", "")
	send(2, "message", `{"jsonrpc":"2.0","method":"ping","id":1}`)
	read(2, "message", "ping")
	send(4, "close", "")
	read(4, "closed", "")
	send(4, "open", `{}`)
	client.Close()
	select {
	case err := <-done:
		if err != nil && !errors.Is(err, io.EOF) {
			t.Fatal(err)
		}
	case <-ctx.Done():
		t.Fatal("owner EOF did not drain channels")
	}
	if len(starts) != 3 {
		t.Fatal("open replayed")
	}
}

func TestSharedPipeRejectsUnframedControl(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	host, worker := mcp.NewInMemoryTransports()
	client, _ := host.Connect(ctx)
	server, _ := worker.Connect(ctx)
	defer client.Close()
	defer server.Close()
	go client.Write(ctx, &jsonrpc.Request{Method: "notifications/deskpier/launch-v1"})
	if err := multiplex(ctx, server, func(*channel, json.RawMessage) { t.Error("unexpected launch") }); err == nil {
		t.Fatal("unframed launch accepted")
	}
}
