// deskpier-stdio serves one gateway over inherited pipes, without a listener.
// Each channel owns one upstream process and one independent MCP session.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"

	"deskpier.local/core/internal/bridge"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type launch struct {
	Version string `json:"jsonrpc"`
	Method  string `json:"method"`
	Params  struct {
		Command string            `json:"command"`
		Args    []string          `json:"args"`
		Env     map[string]string `json:"env"`
		Cwd     string            `json:"cwd"`
	} `json:"params"`
}

func parseLaunch(line []byte) (*exec.Cmd, error) {
	invalid := errors.New("invalid launch frame")
	defer clear(line)
	if len(line) >= 1<<20 {
		return nil, invalid
	}
	var frame launch
	if json.Unmarshal(line, &frame) != nil || frame.Version != "2.0" || frame.Method != "notifications/deskpier/launch-v1" {
		return nil, invalid
	}
	p := frame.Params
	if !filepath.IsAbs(p.Command) || !filepath.IsAbs(p.Cwd) || strings.ContainsRune(p.Command, 0) || strings.ContainsRune(p.Cwd, 0) {
		return nil, invalid
	}
	if runtime.GOOS == "windows" {
		switch strings.ToLower(filepath.Ext(p.Command)) {
		case ".cmd", ".bat", ".ps1":
			return nil, invalid
		}
	}
	for _, arg := range p.Args {
		if strings.ContainsRune(arg, 0) {
			return nil, invalid
		}
	}
	cmd := exec.Command(p.Command, p.Args...)
	cmd.Dir = p.Cwd
	cmd.Env = make([]string, 0, len(p.Env))
	for k, v := range p.Env {
		if k == "" || strings.ContainsAny(k, "=\x00") || strings.ContainsRune(v, 0) {
			return nil, invalid
		}
		cmd.Env = append(cmd.Env, k+"="+v)
	}
	return cmd, nil
}

func serveChild(s *channel, raw json.RawMessage) {
	cmd, err := parseLaunch(raw)
	if err != nil || s.ctx.Err() != nil {
		return
	}
	upstream, cleanup, err := openChild(s.ctx, cmd)
	if err != nil {
		return
	}
	defer cleanup()
	// All failures are represented by a channel close, without private details.
	_ = bridge.ServeParent(s.ctx, upstream, s)
}

func run() error {
	ctx := context.Background()
	conn, err := (&mcp.StdioTransport{MaxLineLength: 4 << 20}).Connect(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()
	return multiplex(ctx, conn, serveChild)
}

func main() {
	if err := run(); err != nil && !errors.Is(err, io.EOF) {
		os.Exit(1)
	}
}
