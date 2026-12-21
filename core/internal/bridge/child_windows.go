package bridge

import (
	"context"
	"os"
	"os/exec"
	"time"

	"deskpier.local/core/internal/winjob"
	"github.com/modelcontextprotocol/go-sdk/mcp"
	"golang.org/x/sys/windows"
)

// The outer host job owns the shared worker. Give each service its own nested
// kill-on-close job so stopping one also reaps its descendants, not its peers.
func OpenChild(ctx context.Context, cmd *exec.Cmd) (mcp.Transport, func(), error) {
	job, err := winjob.New()
	if err != nil {
		return nil, nil, err
	}
	var owned []*os.File
	started := false
	defer func() {
		if !started {
			windows.CloseHandle(job)
			for _, f := range owned {
				f.Close()
			}
		}
	}()
	input, stdin, err := os.Pipe()
	if err != nil {
		return nil, nil, err
	}
	defer input.Close()
	owned = append(owned, stdin)
	stdout, output, err := os.Pipe()
	if err != nil {
		return nil, nil, err
	}
	defer output.Close()
	owned = append(owned, stdout)
	sink, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if err != nil {
		return nil, nil, err
	}
	defer sink.Close()
	process, err := winjob.Start(ctx, cmd, job, [3]windows.Handle{windows.Handle(input.Fd()), windows.Handle(output.Fd()), windows.Handle(sink.Fd())}, nil)
	if err != nil {
		return nil, nil, err
	}
	started = true
	exited, drained := make(chan struct{}), make(chan struct{})
	lifetime, stop := context.WithCancel(ctx)
	go func() {
		windows.WaitForSingleObject(process, windows.INFINITE)
		windows.CloseHandle(process)
		close(exited)
	}()
	go func() {
		// Also watch process exit independently of stdout: a descendant may
		// have inherited the pipe. Never wait on a stuck SDK write to kill it.
		select {
		case <-exited:
		case <-lifetime.Done():
			go stdin.Close()
			select {
			case <-exited:
			case <-time.After(500 * time.Millisecond):
			}
		}
		windows.CloseHandle(job)
		<-exited
		close(drained)
	}()
	return &mcp.IOTransport{Reader: stdout, Writer: stdin}, func() {
		stop()
		<-drained
		stdin.Close()
		stdout.Close()
	}, nil
}
