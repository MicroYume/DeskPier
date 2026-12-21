// Package winjob launches one explicitly configured child with no shell and
// binds it to a private kill-on-close Windows job before any code can run.
package winjob

import (
	"context"
	"errors"
	"os/exec"
	"sort"
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"
)

// PROC_THREAD_ATTRIBUTE_JOB_LIST (Windows 10+). Assignment at creation also
// covers abrupt death of the launcher while the initial thread is suspended.
const jobList = 0x0002000d

func New() (windows.Handle, error) {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return 0, err
	}
	var limits windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION
	limits.BasicLimitInformation.LimitFlags = windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
	if _, err = windows.SetInformationJobObject(job, windows.JobObjectExtendedLimitInformation, uintptr(unsafe.Pointer(&limits)), uint32(unsafe.Sizeof(limits))); err != nil {
		windows.CloseHandle(job)
		return 0, err
	}
	return job, nil
}

// Start returns a process handle owned by the caller. beforeResume, if set,
// must receive the final go-ahead while the job already owns the child.
func Start(ctx context.Context, cmd *exec.Cmd, job windows.Handle, handles [3]windows.Handle, beforeResume func() error) (windows.Handle, error) {
	app, err := windows.UTF16PtrFromString(cmd.Path)
	if err != nil {
		return 0, err
	}
	line, err := windows.UTF16PtrFromString(windows.ComposeCommandLine(cmd.Args))
	if err != nil {
		return 0, err
	}
	dir, err := windows.UTF16PtrFromString(cmd.Dir)
	if err != nil {
		return 0, err
	}
	// Explicit UTF-16 environment, including SystemRoot, never the worker's.
	entries := cmd.Environ()
	sort.Slice(entries, func(i, j int) bool { return strings.ToUpper(entries[i]) < strings.ToUpper(entries[j]) })
	env := []uint16{}
	for _, v := range entries {
		part, err := windows.UTF16FromString(v)
		if err != nil {
			return 0, err
		}
		env = append(env, part...)
	}
	env = append(env, 0)
	defer clear(env)
	attrs, err := windows.NewProcThreadAttributeList(2)
	if err != nil {
		return 0, err
	}
	defer attrs.Delete()
	if err := attrs.Update(jobList, unsafe.Pointer(&job), unsafe.Sizeof(job)); err != nil {
		return 0, err
	}
	// Parallel launches must never inherit the host pipe or a sibling's pipes.
	for _, h := range handles {
		if err := windows.SetHandleInformation(h, windows.HANDLE_FLAG_INHERIT, windows.HANDLE_FLAG_INHERIT); err != nil {
			return 0, err
		}
	}
	size := unsafe.Sizeof(handles)
	if handles[1] == handles[2] {
		size -= unsafe.Sizeof(handles[2]) // merged stdout and stderr inherit one handle
	}
	if err := attrs.Update(windows.PROC_THREAD_ATTRIBUTE_HANDLE_LIST, unsafe.Pointer(&handles[0]), size); err != nil {
		return 0, err
	}
	si := windows.StartupInfoEx{ProcThreadAttributeList: attrs.List()}
	si.Cb = uint32(unsafe.Sizeof(si))
	si.Flags = windows.STARTF_USESTDHANDLES
	si.StdInput, si.StdOutput, si.StdErr = handles[0], handles[1], handles[2]
	flags := uint32(windows.EXTENDED_STARTUPINFO_PRESENT | windows.CREATE_UNICODE_ENVIRONMENT | windows.CREATE_NO_WINDOW | windows.CREATE_SUSPENDED)
	var pi windows.ProcessInformation
	if err := ctx.Err(); err != nil {
		return 0, err
	}
	if err := windows.CreateProcess(app, line, nil, nil, true, flags, &env[0], dir, &si.StartupInfo, &pi); err != nil {
		return 0, err
	}
	defer windows.CloseHandle(pi.Thread)
	// No user code runs before job assignment succeeds.
	if beforeResume != nil {
		err = beforeResume()
	}
	if err == nil && ctx.Err() == nil {
		if n, e := windows.ResumeThread(pi.Thread); e == nil && n == 1 {
			return pi.Process, nil
		}
	}
	windows.TerminateProcess(pi.Process, 1)
	windows.WaitForSingleObject(pi.Process, 3000)
	windows.CloseHandle(pi.Process)
	return 0, errors.New("child start failed")
}
