package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"sync"

	"github.com/modelcontextprotocol/go-sdk/jsonrpc"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// Only the inherited host pipe carries control frames. Nested MCP messages
// can never choose a channel or open another process, even on ID collisions.
const muxMethod = "notifications/deskpier/mux-v1"

type frame struct {
	Channel uint64          `json:"channel"`
	Op      string          `json:"op"`
	Data    json.RawMessage `json:"data,omitempty"`
}

func writeFrame(ctx context.Context, conn mcp.Connection, f frame) error {
	raw, err := json.Marshal(f)
	if err != nil {
		return err
	}
	return conn.Write(ctx, &jsonrpc.Request{Method: muxMethod, Params: raw})
}

// channel is a single-use mcp.Transport and mcp.Connection. Only its own
// server may read the mailbox. A blocked service cannot stall the dispatcher.
type channel struct {
	id     uint64
	host   mcp.Connection
	ctx    context.Context
	cancel context.CancelFunc
	inbox  chan json.RawMessage
}

func (s *channel) Connect(context.Context) (mcp.Connection, error) { return s, nil }
func (s *channel) SessionID() string                               { return "" }
func (s *channel) Close() error                                    { s.cancel(); return nil }
func (s *channel) Read(ctx context.Context) (jsonrpc.Message, error) {
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-s.ctx.Done():
		return nil, io.EOF
	case data := <-s.inbox:
		if s.ctx.Err() != nil {
			return nil, io.EOF
		}
		return jsonrpc.DecodeMessage(data)
	}
}
func (s *channel) Write(ctx context.Context, msg jsonrpc.Message) error {
	if s.ctx.Err() != nil {
		return io.ErrClosedPipe
	}
	raw, err := jsonrpc.EncodeMessage(msg)
	if err != nil {
		return err
	}
	return writeFrame(ctx, s.host, frame{s.id, "message", raw})
}

func multiplex(parent context.Context, host mcp.Connection, serve func(*channel, json.RawMessage)) error {
	ctx, stop := context.WithCancel(parent)
	var running sync.WaitGroup
	defer running.Wait()
	defer stop()
	var live sync.Map // channel number -> *channel; single creator, concurrent exits
	var last uint64
	for {
		msg, err := host.Read(ctx)
		if err != nil {
			return err
		}
		req, ok := msg.(*jsonrpc.Request)
		var f frame
		if !ok || req.IsCall() || req.Method != muxMethod || json.Unmarshal(req.Params, &f) != nil || f.Channel == 0 {
			return errors.New("invalid host frame")
		}
		if f.Op == "open" {
			// The owner allocates IDs in wire order. Never recycle a channel,
			// even after all references to its old process are gone.
			if f.Channel <= last {
				continue
			}
			last = f.Channel
			lifetime, cancel := context.WithCancel(ctx)
			s := &channel{last, host, lifetime, cancel, make(chan json.RawMessage, 16)}
			live.Store(s.id, s)
			running.Go(func() {
				serve(s, f.Data)
				s.cancel()
				live.Delete(s.id)
				// Acknowledge only after the process tree has been reaped.
				if ctx.Err() == nil && writeFrame(ctx, host, frame{s.id, "closed", nil}) != nil {
					stop()
				}
			})
			continue
		}
		value, ok := live.Load(f.Channel)
		if !ok {
			// The host can be cancelled before its open reaches the pipe.
			// Ack even an unopened channel, and retire its number for good.
			if f.Op == "close" {
				last = max(last, f.Channel)
				if err := writeFrame(ctx, host, frame{f.Channel, "closed", nil}); err != nil {
					return err
				}
			}
			continue
		}
		s := value.(*channel)
		if f.Op != "message" {
			s.cancel()
			continue
		}
		select {
		case s.inbox <- f.Data:
		default:
			s.cancel()
		}
	}
}
