package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestFramesAndStartupFailClosed(t *testing.T) {
	var b bytes.Buffer
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	h := &host{out: &b, cancel: cancel}
	if !h.send('B', 1<<54+3, []byte{0, 255, '\n'}) {
		t.Fatal("send")
	}
	raw := b.Bytes()
	f, err := readFrame(&b)
	if err != nil || f.id != 1<<54+3 || f.op != 'B' || !bytes.Equal(f.data, []byte{0, 255, '\n'}) {
		t.Fatal("bad frame")
	}
	for _, n := range []int{0, 12, len(raw) - 1} {
		if _, err := readFrame(bytes.NewReader(raw[:n])); err == nil {
			t.Fatalf("accepted truncated frame %d", n)
		}
	}
	bad := make([]byte, 13)
	binary.BigEndian.PutUint32(bad[9:], maxFrame+1)
	if _, err := readFrame(bytes.NewReader(bad)); err == nil || err == io.EOF {
		t.Fatal("expected early length rejection")
	}
	if h.send('B', 1, make([]byte, maxFrame+1)) || ctx.Err() == nil || b.Len() != 0 {
		t.Fatal("oversized output")
	}
	for _, op := range []byte{'P', 'L'} {
		b.Reset()
		h.send(op, 1234, []byte("not a socket"))
		var out bytes.Buffer
		if run(&b, &out) == nil || out.Len() > 0 {
			t.Fatal("reported ready on bad listener")
		}
	}
}

func TestLocalBoundaryDoesNotForward(t *testing.T) {
	const addr = "127.0.0.1:31415"
	for _, tc := range []struct {
		path, name, value string
		status            int
	}{
		{"/mcp/a", "Host", "example.invalid", 403}, {"/mcp/a", "Origin", "null", 403},
		{"/mcp/a", "Tailscale-User-Login", "x", 403}, {"/mcp/a", "X-Forwarded-For", "x", 403},
		{"/api/state", "", "", 404}, {"/oauth/a", "", "", 404}, {"http://example.invalid/mcp/a", "", "", 400},
	} {
		r := httptest.NewRequest("POST", tc.path, strings.NewReader("body"))
		r.Host = addr
		if tc.name == "Host" {
			r.Host = tc.value
		} else if tc.name != "" {
			r.Header.Add(tc.name, tc.value)
		}
		w := httptest.NewRecorder()
		// No pipe set up. A forwarded request would attempt to write to nil.
		(&host{}).handler('L', addr).ServeHTTP(w, r)
		if w.Code != tc.status || w.Body.Len() != 0 {
			t.Errorf("%s: %d", tc.name, w.Code)
		}
	}
}

func TestPipeExchangeAndDisconnect(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	a.SetDeadline(time.Now().Add(4 * time.Second))
	b.SetDeadline(time.Now().Add(4 * time.Second))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	h, policy := &host{out: a, cancel: cancel}, &host{out: b, cancel: cancel}
	go h.read(a)
	recv := func(op byte) frame {
		t.Helper()
		f, err := readFrame(b)
		if err != nil || f.op != op {
			t.Fatalf("want %c, got %c %v", op, f.op, err)
		}
		return f
	}
	serve := func(c context.Context) (*httptest.ResponseRecorder, chan struct{}) {
		req := httptest.NewRequestWithContext(c, "POST", "/demo%20path?x=3", strings.NewReader("测试"))
		req.Header.Add("X-Two", "a")
		req.Header.Add("X-Two", "b")
		w := httptest.NewRecorder()
		done := make(chan struct{})
		go func() { defer close(done); h.handler('P', "").ServeHTTP(w, req) }()
		return w, done
	}
	abandoned, drop := context.WithCancel(ctx)
	defer drop()
	_, done := serve(abandoned)
	early := recv('P')
	drop()
	if recv('X').id != early.id {
		t.Fatal("wrong cancel")
	}
	<-done
	w, done := serve(ctx)
	f := recv('P')
	var req request
	if err := json.Unmarshal(f.data, &req); err != nil || string(req.Target) != "/demo%20path?x=3" || f.id <= early.id || req.Port == 0 {
		t.Fatal("target, port or id")
	}
	var values string
	for _, pair := range req.Headers {
		if string(pair[0]) == "x-two" {
			values += string(pair[1])
		}
	}
	if values != "ab" {
		t.Fatal("lost repeated headers")
	}
	policy.send('E', early.id, []byte("late"))
	policy.send('R', f.id, nil)
	if r := recv('B'); r.id != f.id || string(r.data) != "测试" {
		t.Fatal("wrong request")
	}
	policy.send('S', f.id, []byte(`{"status":201}`))
	policy.send('B', f.id, []byte("first"))
	if recv('A').id != f.id {
		t.Fatal("wrong credit")
	}
	policy.send('E', f.id, []byte("last"))
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("stuck handler")
	}
	if w.Code != 201 || w.Body.String() != "firstlast" {
		t.Fatal("bad response")
	}
	b.Close()
	select {
	case <-ctx.Done():
	case <-time.After(time.Second):
		t.Fatal("host EOF ignored")
	}
}

func TestIndependentConnectionSlots(t *testing.T) {
	listen, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listen.Close()
	l := boundedListener{listen, make(chan struct{}, 1)}
	dial := func() net.Conn {
		c, err := net.DialTimeout("tcp4", listen.Addr().String(), time.Second)
		if err != nil {
			t.Fatal(err)
		}
		return c
	}
	first := dial()
	defer first.Close()
	conn, err := l.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	second := dial()
	defer second.Close()
	ready := make(chan net.Conn, 1)
	go func() { c, _ := l.Accept(); ready <- c }()
	second.SetReadDeadline(time.Now().Add(time.Second))
	if _, err := second.Read(make([]byte, 1)); err == nil || isTimeout(err) {
		t.Fatal("excess connection not closed")
	}
	conn.Close()
	conn.Close()
	third := dial()
	defer third.Close()
	select {
	case c := <-ready:
		if c == nil {
			t.Fatal("bad connection")
		}
		c.Close()
	case <-time.After(time.Second):
		t.Fatal("slot leaked")
	}
}

func isTimeout(err error) bool { e, ok := err.(net.Error); return ok && e.Timeout() }
