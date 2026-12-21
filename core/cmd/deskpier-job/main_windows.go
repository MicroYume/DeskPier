// deskpier-job owns one approved Windows task, or runs the separate
// bytes-only scan protocol. Neither mode opens a network listener.
package main

import (
	"bufio"
	"bytes"

	"encoding/json"
	"errors"
	"io"
	"os"

	"path/filepath"
	"strings"

	"unicode/utf8"

	"deskpier.local/core/internal/textscan"
	"deskpier.local/core/internal/winjob"
)

const (
	maxFrame    = 512 << 10
	outputLimit = winjob.OutputLimit
)

var invalid = errors.New("invalid job")

type job = winjob.Job

var execute = winjob.Execute

func parse(raw []byte) (job, error) {
	var j job
	if len(raw) >= maxFrame || !utf8.Valid(raw) || !json.Valid(raw) {
		return j, invalid
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.DisallowUnknownFields()
	if d.Decode(&j) != nil || j.Version != 1 || len(j.Args) == 0 || len(j.Args) > 96 ||
		!filepath.IsAbs(j.Args[0]) || !strings.EqualFold(filepath.Ext(j.Args[0]), ".exe") ||
		!filepath.IsAbs(j.Dir) || strings.ContainsRune(j.Dir, 0) || j.TimeoutMS < 1 || j.TimeoutMS > 1800000 || j.Env == nil {
		return job{}, invalid
	}
	for _, s := range j.Args {
		if strings.ContainsRune(s, 0) {
			return job{}, invalid
		}
	}
	for k, v := range j.Env {
		if k == "" || strings.ContainsAny(k, "=\x00") || strings.ContainsRune(v, 0) {
			return job{}, invalid
		}
	}
	return j, nil
}

func run(in io.Reader, out io.Writer) error {
	source := bufio.NewReaderSize(in, maxFrame)
	line, err := source.ReadSlice('\n')
	if err != nil {
		return err
	}
	spec, err := parse(line)
	clear(line)
	if err != nil {
		return err
	}
	cancel := make(chan struct{})
	commit := func() error {
		// The child is already in its job, but suspended. Parent EOF at this
		// point or a cancellation instead of G means it never executes.
		if _, err := out.Write([]byte{'Y'}); err != nil {
			return err
		}
		if op, err := source.ReadByte(); err != nil || op != 'G' {
			return invalid
		}
		go func() { source.ReadByte(); close(cancel) }() // byte or EOF: stop the tree
		return nil
	}
	r, err := execute(spec, commit, cancel)
	if err != nil {
		return err
	}
	return json.NewEncoder(out).Encode(r)
}

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--scan" {
		if textscan.Serve(os.Stdin, os.Stdout) != nil {
			os.Exit(1)
		}
		return
	}
	if len(os.Args) != 1 || run(os.Stdin, os.Stdout) != nil {
		os.Exit(1)
	}
}
