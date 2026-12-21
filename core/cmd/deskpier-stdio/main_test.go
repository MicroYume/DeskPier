package main

import (
	"encoding/json"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
)

func TestLaunchUsesExplicitEnvironmentAndClearsFrame(t *testing.T) {
	root := t.TempDir()
	var f launch
	f.Version = "2.0"
	f.Method = "notifications/deskpier/launch-v1"
	f.Params.Command = filepath.Join(root, "app with spaces.exe")
	f.Params.Cwd = root
	f.Params.Args = []string{"", "two words", `a"b`, "中文"}
	f.Params.Env = map[string]string{"SAMPLE": "a=b"}
	b, err := json.Marshal(f)
	if err != nil {
		t.Fatal(err)
	}
	cmd, err := parseLaunch(b)
	if err != nil {
		t.Fatal(err)
	}
	if cmd.Path != f.Params.Command || cmd.Dir != root || !slices.Equal(cmd.Args[1:], f.Params.Args) || !slices.Equal(cmd.Env, []string{"SAMPLE=a=b"}) {
		t.Fatal("launch parameters changed")
	}
	if strings.Contains(string(b), "SAMPLE") {
		t.Fatal("retained launch frame")
	}
	f.Params.Args = []string{strings.Repeat("x", 1<<20)}
	b, _ = json.Marshal(f)
	if _, err := parseLaunch(b); err == nil {
		t.Fatal("oversized launch accepted")
	}
}

func TestLaunchRejectsRPCAndMalformedInput(t *testing.T) {
	for _, input := range []string{`{"jsonrpc":"2.0","method":"tools/call"}`, `{"jsonrpc":"2.0","method":"notifications/deskpier/launch-v1","params":{"command":"relative","cwd":"."}}`, strings.Repeat("x", 8192), `PRIVATE`} {
		if _, err := parseLaunch([]byte(input)); err == nil || strings.Contains(err.Error(), "PRIVATE") {
			t.Fatal("invalid bootstrap accepted or leaked")
		}
	}
}

func TestLaunchRejectsLossyEnvironmentAndArguments(t *testing.T) {
	root := t.TempDir()
	var f launch
	f.Version, f.Method = "2.0", "notifications/deskpier/launch-v1"
	f.Params.Command, f.Params.Cwd = filepath.Join(root, "test.exe"), root
	reject := func(name string) {
		t.Helper()
		b, _ := json.Marshal(f)
		if _, err := parseLaunch(b); err == nil {
			t.Errorf("accepted %s", name)
		}
	}
	f.Params.Env = map[string]string{"SAMPLE": "a\x00b"}
	reject("NUL in value")
	f.Params.Env = map[string]string{"A\x00B": "c"}
	reject("NUL in name")
	f.Params.Env = nil
	f.Params.Args = []string{"a\x00b"}
	reject("NUL in argument")
	f.Params.Args = nil
	if runtime.GOOS == "windows" {
		for _, ext := range []string{".Bat", ".cmd", ".PS1"} {
			f.Params.Command = filepath.Join(root, "launcher"+ext)
			reject("script launcher")
		}
	}
}
