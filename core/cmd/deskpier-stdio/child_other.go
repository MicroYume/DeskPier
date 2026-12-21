//go:build !windows

package main

import (
	"context"
	"os/exec"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func openChild(ctx context.Context, cmd *exec.Cmd) (mcp.Transport, func(), error) {
	child := exec.CommandContext(ctx, cmd.Path, cmd.Args[1:]...)
	child.Dir, child.Env = cmd.Dir, cmd.Env
	return &mcp.CommandTransport{Command: child, TerminateDuration: 500 * time.Millisecond}, func() {}, nil
}
