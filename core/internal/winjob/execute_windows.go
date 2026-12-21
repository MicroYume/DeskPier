package winjob

import (
	"context"
	"errors"
	"golang.org/x/sys/windows"
	"io"
	"os"
	"os/exec"
	"time"
	"unsafe"
)

const OutputLimit = 32 << 10

var invalid = errors.New("job failed")

type Job struct {
	Version   int               `json:"version"`
	Args      []string          `json:"argv"`
	Dir       string            `json:"cwd"`
	Env       map[string]string `json:"env"`
	Capture   bool              `json:"capture"`
	TimeoutMS int               `json:"timeout_ms"`
}

type Result struct {
	Status    string  `json:"status"`
	ExitCode  *uint32 `json:"exit_code,omitempty"`
	Output    *[]byte `json:"output,omitempty"`
	Truncated *bool   `json:"truncated,omitempty"`
}

// A full capture buffer must never block the producer. Keep bytes rather than
// runes: the host owns UTF-8 decoding at the precise 32 KiB boundary.
type prefix struct {
	data      []byte
	truncated bool
}

func (p *prefix) Write(b []byte) (int, error) {
	n := min(len(b), OutputLimit-len(p.data))
	p.data = append(p.data, b[:n]...)
	p.truncated = p.truncated || n < len(b)
	return len(b), nil
}

// JOBOBJECT_BASIC_ACCOUNTING_INFORMATION. A signalled root process alone
// does not guarantee descendants have released workspace handles.
type accounting struct {
	times                             [4]int64
	faults, total, active, terminated uint32
}

func stopTree(h windows.Handle) error {
	if err := windows.TerminateJobObject(h, 1); err != nil {
		return err
	}
	deadline := time.Now().Add(time.Second)
	for {
		var a accounting
		if err := windows.QueryInformationJobObject(h, windows.JobObjectBasicAccountingInformation, uintptr(unsafe.Pointer(&a)), uint32(unsafe.Sizeof(a)), nil); err != nil {
			return err
		}
		if a.active == 0 {
			return nil
		}
		if time.Now().After(deadline) {
			return errors.New("stop timeout")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func Execute(j Job, commit func() error, cancel <-chan struct{}) (Result, error) {
	owned, err := New()
	if err != nil {
		return Result{}, err
	}
	defer windows.CloseHandle(owned)
	stdin, err := os.Open(os.DevNull)
	if err != nil {
		return Result{}, err
	}
	defer stdin.Close()
	var reader, writer *os.File
	if j.Capture {
		reader, writer, err = os.Pipe()
	} else {
		writer, err = os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	}
	if err != nil {
		return Result{}, err
	}
	if reader != nil {
		defer reader.Close()
	}
	cmd := exec.Command(j.Args[0], j.Args[1:]...)
	cmd.Dir = j.Dir
	cmd.Env = make([]string, 0, len(j.Env))
	for k, v := range j.Env {
		cmd.Env = append(cmd.Env, k+"="+v)
	}
	dest := windows.Handle(writer.Fd())
	child, err := Start(context.Background(), cmd, owned, [3]windows.Handle{windows.Handle(stdin.Fd()), dest, dest}, commit)
	writer.Close()
	if err != nil {
		return Result{}, err
	}
	var buf prefix
	var drained chan error
	if reader != nil {
		buf.data = make([]byte, 0, OutputLimit)
		drained = make(chan error, 1)
		go func() { _, e := io.Copy(&buf, reader); drained <- e }()
	}
	// The waiter owns its handle until WaitForSingleObject returns, including
	// the failure path where cleanup must not hang on a process stuck in I/O.
	var code uint32
	finished := make(chan error, 1)
	go func() {
		defer windows.CloseHandle(child)
		state, e := windows.WaitForSingleObject(child, windows.INFINITE)
		if e == nil && state != windows.WAIT_OBJECT_0 {
			e = invalid
		}
		if e == nil {
			e = windows.GetExitCodeProcess(child, &code)
		}
		finished <- e
	}()
	timer := time.NewTimer(time.Duration(j.TimeoutMS) * time.Millisecond)
	defer timer.Stop()
	r := Result{}
	select {
	case err = <-finished:
		finished = nil
		r.Status = "completed"
	case <-cancel:
		r.Status = "cancelled"
	case <-timer.C:
		r.Status = "timed_out"
	}
	// Do this even on normal exit: a child of the command can still hold stdout.
	if stopTree(owned) != nil {
		return Result{}, invalid // deferred job close is the final kill-on-close guard
	}
	if finished != nil {
		select {
		case err = <-finished:
		case <-time.After(time.Second):
			return Result{}, invalid
		}
	}
	if err != nil {
		return Result{}, invalid
	}
	if drained != nil {
		select {
		case err = <-drained:
			if err != nil {
				return Result{}, err
			}
		case <-time.After(time.Second):
			return Result{}, invalid
		}
		if r.Status == "completed" {
			r.Output = &buf.data
			r.Truncated = &buf.truncated
		}
	}
	if r.Status == "completed" {
		r.ExitCode = &code
	}
	return r, nil
}
