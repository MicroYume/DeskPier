// DeskPier's two MCP HTTP listeners. The panel socket is never shared here.
// stdin/stdout form a private, length-delimited channel to the policy owner.
package main

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	maxFrame       = 2 << 20
	maxBody        = 1 << 20
	maxConnections = 64
)

type frame struct {
	op   byte
	id   uint64
	data []byte
}

func readFrame(r io.Reader) (frame, error) {
	var h [13]byte
	if _, err := io.ReadFull(r, h[:]); err != nil {
		return frame{}, err
	}
	n := binary.BigEndian.Uint32(h[9:])
	if n > maxFrame {
		return frame{}, errors.New("oversized frame")
	}
	f := frame{h[0], binary.BigEndian.Uint64(h[1:]), make([]byte, n)}
	_, err := io.ReadFull(r, f.data)
	return f, err
}

type host struct {
	out      io.Writer
	mu       sync.Mutex
	sequence atomic.Uint64
	requests sync.Map // id -> chan frame; entries exist only during ServeHTTP
	cancel   context.CancelFunc
}

func (h *host) send(op byte, id uint64, data []byte) bool {
	var head [13]byte
	head[0] = op
	binary.BigEndian.PutUint64(head[1:], id)
	binary.BigEndian.PutUint32(head[9:], uint32(len(data)))
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(data) > maxFrame {
		h.cancel()
		return false
	}
	_, err := h.out.Write(head[:])
	if err == nil && len(data) > 0 {
		_, err = h.out.Write(data)
	}
	if err != nil {
		h.cancel()
		return false
	}
	return true
}

func (h *host) read(r io.Reader) {
	defer h.cancel()
	for {
		f, err := readFrame(r)
		if err != nil {
			return
		}
		q, ok := h.requests.Load(f.id)
		if !ok {
			continue // disconnected; never replay late data
		}
		select {
		case q.(chan frame) <- f:
		default:
			return // host broke the one-chunk credit protocol
		}
	}
}

type request struct {
	Capability *capability `json:"capability,omitempty"`
	Bearer     []byte      `json:"bearer,omitempty"`
	Tools      bool        `json:"tools,omitempty"`
	Method     string      `json:"method"`
	Target     []byte      `json:"target"`
	Protocol   string      `json:"protocol"`
	Headers    [][2][]byte `json:"headers"`
	Port       int         `json:"port"`
}

func describe(r *http.Request, side byte) []byte {
	req := request{Tools: toolHeaders(r), Method: r.Method, Target: []byte(r.RequestURI), Protocol: strings.TrimPrefix(r.Proto, "HTTP/")}
	if side == 'P' {
		req.publicTarget(r.URL)
	}
	if client, err := netip.ParseAddrPort(r.RemoteAddr); err == nil {
		req.Port = int(client.Port())
	}
	add := func(k, v string) { req.Headers = append(req.Headers, [2][]byte{[]byte(strings.ToLower(k)), []byte(v)}) }
	add("host", r.Host)
	for k, values := range r.Header {
		if strings.EqualFold(k, "Authorization") && (strings.HasPrefix(r.URL.Path, "/mcp/") || string(req.Target) == "/session/") {
			// Preserve header presence for 401 challenges and link rejections.
			// OAuth registration/token handlers retain their own header semantics.
			add(k, "")
			if len(values) == 1 && strings.HasPrefix(r.URL.Path, "/mcp/") {
				req.Bearer = bearerDigest(values[0])
			}
			continue
		}
		for _, v := range values {
			add(k, v)
		}
	}
	for _, enc := range r.TransferEncoding {
		add("transfer-encoding", enc)
	}
	raw, _ := json.Marshal(req)
	return raw
}

func allowedLocal(r *http.Request, addr string) bool {
	if r.Host != addr {
		return false
	}
	if values := r.Header.Values("Origin"); len(values) > 0 && (len(values) != 1 || values[0] != "http://"+addr) {
		return false
	}
	for k := range r.Header {
		key := strings.ToLower(k)
		if strings.HasPrefix(key, "x-forwarded-") || strings.HasPrefix(key, "forwarded") || strings.HasPrefix(key, "tailscale-") {
			return false
		}
	}
	return true
}

type start struct {
	Result  bool        `json:"result,omitempty"`
	Status  int         `json:"status"`
	Headers [][2][]byte `json:"headers"`
}

// net/http otherwise tries to discard up to 256 KiB before reusing the
// connection. A rejected client may still be waiting to send its body.
func reject(w http.ResponseWriter, status int) {
	w.Header().Set("Connection", "close")
	_ = http.NewResponseController(w).SetReadDeadline(time.Now())
	w.WriteHeader(status)
}

// Request bodies are pulled only after the application asks. In particular,
// rejecting credentials never depends on receiving a body or sends 100 Continue.
// One request may have one read, a response header, and one response chunk
// outstanding. A slow client can only apply backpressure to its own channel.
func (h *host) handler(side byte, addr string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.IsAbs() || !strings.HasPrefix(r.RequestURI, "/") || r.ProtoMajor != 1 {
			reject(w, 400)
			return
		}
		if side == 'L' && !allowedLocal(r, addr) {
			reject(w, 403)
			return
		}
		if len(r.Header.Values("Origin")) > 1 || len(r.Header.Values("Authorization")) > 1 {
			reject(w, 403)
			return
		}
		if side == 'L' && !strings.HasPrefix(r.URL.Path, "/mcp/") {
			reject(w, 404)
			return
		}
		id := h.sequence.Add(1)
		replies := make(chan frame, 3)
		h.requests.Store(id, replies)
		defer h.requests.Delete(id)
		if !h.send(side, id, describe(r, side)) {
			reject(w, 503)
			return
		}
		done := false
		defer func() {
			if !done {
				h.send('X', id, nil)
			}
		}()
		var body chan frame
		rc := http.NewResponseController(w)
		// An application timeout can interrupt a slow body read. Never race
		// net/http's post-handler cleanup or reuse a partially read connection.
		stopRead := func() {
			if body != nil {
				rc.SetReadDeadline(time.Now())
				<-body
				body = nil
			}
		}
		defer stopRead()
		read, started, consumed := false, false, r.Body == http.NoBody
		tools, result := false, false
		var rpcID []byte
		disconnect := r.Context().Done()
		for {
			select {
			case <-disconnect:
				return
			case part := <-body:
				body = nil
				if part.op == 'X' {
					reject(w, 400)
					return
				}
				consumed = len(part.data) <= maxBody
				if tools {
					part.op, rpcID = classifyTool(part.data)
				}
				if !h.send(part.op, id, part.data) {
					return
				}
			case f := <-replies:
				switch f.op {
				case 'R', 'T':
					if read || started {
						panic(http.ErrAbortHandler)
					}
					read = true
					tools = f.op == 'T' && toolHeaders(r)
					body = make(chan frame, 1)
					go func(q chan<- frame) {
						data, err := io.ReadAll(io.LimitReader(r.Body, maxBody+1))
						if err != nil {
							q <- frame{op: 'X'}
							return
						}
						q <- frame{op: 'B', data: data}
					}(body)
				case 'S':
					var s start
					if started || json.Unmarshal(f.data, &s) != nil || s.Status < 200 || s.Status > 599 {
						panic(http.ErrAbortHandler)
					}
					if !consumed {
						// An intentional read timeout also cancels the request
						// context. Still deliver the application's rejection.
						disconnect = nil
						w.Header().Set("Connection", "close")
						_ = rc.SetReadDeadline(time.Now())
						stopRead()
					}
					// Start at the response, not at connection time: the human
					// approval or tool invocation may take much longer.
					_ = rc.SetWriteDeadline(time.Now().Add(20 * time.Second))
					for _, pair := range s.Headers {
						w.Header().Add(string(pair[0]), string(pair[1]))
					}
					result = s.Result
					if result {
						if beginResult(w, s.Status, rpcID) != nil {
							panic(http.ErrAbortHandler)
						}
					} else {
						w.WriteHeader(s.Status)
					}
					started = true
				case 'B', 'E':
					if !started {
						panic(http.ErrAbortHandler)
					}
					if len(f.data) > 0 {
						if _, err := w.Write(f.data); err != nil {
							return
						}
					}
					if f.op == 'E' {
						if result {
							if _, err := w.Write([]byte("}")); err != nil {
								return
							}
						}
						done = true
						return
					}
					if !h.send('A', id, nil) {
						return
					}
				case 'F':
					done = true
					reject(w, 503)
					return
				case 'X':
					done = true
					stopRead()
					if started {
						panic(http.ErrAbortHandler)
					}
					reject(w, 500)
					return
				default:
					panic(http.ErrAbortHandler)
				}
			}
		}
	})
}

// Apply independent connection limits on each side, including idle and
// incomplete connections. The local admin listener stays entirely separate.
type boundedListener struct {
	net.Listener
	slots chan struct{}
}
type boundedConn struct {
	net.Conn
	release func()
}

func (c *boundedConn) Close() error {
	err := c.Conn.Close()
	c.release()
	return err
}

func (l *boundedListener) Accept() (net.Conn, error) {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		select {
		case l.slots <- struct{}{}:
			return &boundedConn{c, sync.OnceFunc(func() { <-l.slots })}, nil
		default:
			c.Close()
		}
	}
}

func run(in io.Reader, out io.Writer) error {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	h := &host{out: out, cancel: cancel}
	var listeners []net.Listener
	for _, op := range []byte{'L', 'P'} {
		f, err := readFrame(in)
		if err != nil || f.op != op || f.id < 1 || f.id > 65535 {
			return errors.New("bad listener frame")
		}
		l, err := sharedListener(f.data)
		if err != nil {
			return err
		}
		defer l.Close()
		a, ok := l.Addr().(*net.TCPAddr)
		if !ok || a.Port != int(f.id) || !a.IP.Equal(net.IPv4(127, 0, 0, 1)) {
			return errors.New("bad listener")
		}
		listeners = append(listeners, l)
	}
	if listeners[0].Addr().String() == listeners[1].Addr().String() {
		return errors.New("duplicate listener")
	}
	if !h.send('Y', 0, nil) {
		return io.ErrClosedPipe
	}
	go h.read(in)
	for i, l := range listeners {
		s := &http.Server{
			Handler:                      h.handler("LP"[i], l.Addr().String()),
			ReadHeaderTimeout:            5 * time.Second,
			ReadTimeout:                  20 * time.Second,
			IdleTimeout:                  5 * time.Second,
			MaxHeaderBytes:               32 << 10,
			DisableGeneralOptionsHandler: true,
			ErrorLog:                     log.New(io.Discard, "", 0),
		}
		defer s.Close()
		go func() {
			_ = s.Serve(&boundedListener{l, make(chan struct{}, maxConnections)})
			cancel()
		}()
	}
	<-ctx.Done()
	return nil
}

func main() {
	if run(os.Stdin, os.Stdout) != nil {
		os.Exit(1)
	}
}
