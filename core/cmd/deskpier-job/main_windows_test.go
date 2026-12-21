package main

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestParseJob(t *testing.T) {
	sample := `{"version":1,"argv":["C:\\demo\\python.exe","","中文&"],"cwd":"C:\\demo","env":{"PATH":"C:\\demo"},"capture":true,"timeout_ms":120000}`
	job, err := parse([]byte(sample))
	if err != nil || !job.Capture || job.Args[2] != "中文&" || job.Args[1] != "" {
		t.Fatal("valid job rejected", err)
	}
	for _, raw := range []string{
		`{}`, sample + "{}", strings.Repeat(" ", maxFrame) + sample,
		strings.Replace(sample, `"version":1`, `"version":2`, 1),
		strings.Replace(sample, `"version":1`, `"version":1,"extra":0`, 1),
		strings.Replace(sample, `C:\\demo\\python.exe`, `python.exe`, 1),
		strings.Replace(sample, `C:\\demo\\python.exe`, `C:\\demo\\test.cmd`, 1),
		strings.Replace(sample, `"cwd":"C:\\demo"`, `"cwd":"."`, 1),
		strings.Replace(sample, `"PATH"`, `"PA=TH"`, 1),
		strings.Replace(sample, `中文&`, `\u0000`, 1),
		strings.Replace(sample, `120000`, `-100`, 1),
		strings.Replace(sample, `120000`, `1800001`, 1),
	} {
		if _, err := parse([]byte(raw)); err == nil {
			t.Fatal("accepted invalid job")
		}
	}
}

func TestNoResumeBeforeHostAcknowledgement(t *testing.T) {
	// A parent that disappears before commit must not leave a suspended or live child.
	dir := t.TempDir()
	argv := []string{filepath.Join(os.Getenv("SystemRoot"), `System32\cmd.exe`), "/d", "/c", "echo started>marker"}
	packet, _ := json.Marshal(map[string]any{"version": 1, "argv": argv, "cwd": dir, "env": map[string]string{"SystemRoot": os.Getenv("SystemRoot")}, "timeout_ms": 1000})
	var out bytes.Buffer
	err := run(bytes.NewReader(append(packet, '\n')), &out)
	if err == nil || out.String() != "Y" {
		t.Fatal("expected cancellation before resume", err, out.String())
	}
	if _, err := os.Stat(filepath.Join(dir, "marker")); !os.IsNotExist(err) {
		t.Fatal("unexpected execution")
	}
}

func TestExitWithDescendantHoldingPipe(t *testing.T) {
	// Use this same test binary as a controlled process tree; no shell or global state.
	if mode := os.Getenv("DESKPIER_JOB_FIXTURE"); mode != "" {
		if mode == "sleep" {
			time.Sleep(12 * time.Second)
			return
		}
		cmd := exec.Command(os.Args[0], "-test.run=TestExitWithDescendantHoldingPipe$")
		cmd.Env = []string{"DESKPIER_JOB_FIXTURE=sleep"}
		cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
		if err := cmd.Start(); err != nil {
			os.Exit(44)
		}
		os.Stdout.Write(bytes.Repeat([]byte("x"), outputLimit+500000))
		os.Exit(17)
	}
	dir := t.TempDir()
	spec := job{Version: 1, Args: []string{os.Args[0], "-test.run=TestExitWithDescendantHoldingPipe$"}, Dir: dir, Env: map[string]string{"DESKPIER_JOB_FIXTURE": "parent"}, Capture: true, TimeoutMS: 6000}
	r, err := execute(spec, func() error { return nil }, nil)
	if err != nil || r.Status != "completed" || r.ExitCode == nil || *r.ExitCode != 17 || r.Output == nil || !bytes.Equal(*r.Output, bytes.Repeat([]byte("x"), outputLimit)) || r.Truncated == nil || !*r.Truncated {
		t.Fatal("incomplete job cleanup or output", err)
	}
}
