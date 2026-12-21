//go:build windows

package native

import (
	"crypto/rand"
	"encoding/hex"
	"regexp"
)

var fixedSlugRE = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`)

func newFixedSlug() string {
	var random [7]byte
	rand.Read(random[:])
	return "a" + hex.EncodeToString(random[:])
}
