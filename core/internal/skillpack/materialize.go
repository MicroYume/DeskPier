//go:build windows

package skillpack

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"unicode/utf8"
)

var errMaterialize = errors.New("无法安全创建 Skill 快照，请重试。")

func randomName() (string, error) {
	var raw [12]byte
	if _, err := io.ReadFull(rand.Reader, raw[:]); err != nil {
		return "", err
	}
	return "deskpier-skill-" + hex.EncodeToString(raw[:]), nil
}

func sameEntry(parent *os.Root, name string, expected os.FileInfo) bool {
	if expected == nil {
		return false
	}
	current, err := parent.Lstat(name)
	return err == nil && os.SameFile(expected, current)
}

// discard is deliberately anchored to the already-open trusted parent. On
// Windows, Root.RemoveAll uses no-follow path resolution, including junctions.
func discard(parent *os.Root, name string, expected os.FileInfo) {
	if expected == nil || sameEntry(parent, name, expected) {
		_ = parent.RemoveAll(name)
	}
	_ = parent.Close()
}

// Materialize creates one fresh private-mode random directory below an
// existing trusted absolute parent. It never executes package content.
func Materialize(files map[string][]byte, parent string) (string, func(), error) {
	if err := Validate(files); err != nil || parent == "" || !utf8.ValidString(parent) ||
		utf8.RuneCountInString(parent) > 2048 || !filepath.IsAbs(parent) || filepath.VolumeName(parent) == "" {
		return "", nil, errMaterialize
	}
	parent = filepath.Clean(parent)
	anchor, err := os.OpenRoot(parent)
	if err != nil {
		return "", nil, errMaterialize
	}
	name := ""
	for attempt := 0; attempt < 128; attempt++ {
		name, err = randomName()
		if err != nil {
			_ = anchor.Close()
			return "", nil, errMaterialize
		}
		err = anchor.Mkdir(name, 0o700)
		if err == nil {
			break
		}
		if !os.IsExist(err) {
			_ = anchor.Close()
			return "", nil, errMaterialize
		}
	}
	if name == "" || err != nil {
		_ = anchor.Close()
		return "", nil, errMaterialize
	}
	identity, identityErr := anchor.Lstat(name)
	var snapshot *os.Root
	if identityErr == nil && identity.IsDir() && identity.Mode()&os.ModeSymlink == 0 {
		snapshot, err = anchor.OpenRoot(name)
	} else {
		err = errMaterialize
	}
	if err != nil {
		discard(anchor, name, identity)
		return "", nil, errMaterialize
	}
	fail := func() (string, func(), error) {
		_ = snapshot.Close()
		discard(anchor, name, identity)
		return "", nil, errMaterialize
	}
	paths := make([]string, 0, len(files))
	for name := range files {
		paths = append(paths, name)
	}
	sort.Strings(paths)
	created := map[string]bool{}
	for _, member := range paths {
		parts := strings.Split(member, "/")
		for count := 1; count < len(parts); count++ {
			folder := strings.Join(parts[:count], "/")
			if created[folder] {
				continue
			}
			if err := snapshot.Mkdir(folder, 0o700); err != nil {
				return fail()
			}
			created[folder] = true
		}
		file, err := snapshot.OpenFile(member, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
		if err != nil {
			return fail()
		}
		raw := files[member]
		n, writeErr := file.Write(raw)
		if writeErr == nil && n != len(raw) {
			writeErr = io.ErrShortWrite
		}
		if writeErr == nil {
			writeErr = file.Sync()
		}
		if closeErr := file.Close(); writeErr == nil {
			writeErr = closeErr
		}
		if writeErr != nil {
			return fail()
		}
	}
	if err := snapshot.Close(); err != nil {
		_ = snapshot.Close()
		discard(anchor, name, identity)
		return "", nil, errMaterialize
	}
	dir := filepath.Join(parent, name)
	var once sync.Once
	cleanup := func() {
		once.Do(func() {
			// A renamed or replaced snapshot is not ours to remove. A reparse
			// child inside an intact snapshot is unlinked, never traversed.
			if sameEntry(anchor, name, identity) {
				_ = anchor.RemoveAll(name)
			}
			_ = anchor.Close()
		})
	}
	return dir, cleanup, nil
}
