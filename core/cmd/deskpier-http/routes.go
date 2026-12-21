package main

import (
	"crypto/sha256"
	"net/url"
	"regexp"
	"strings"
)

// This private pipe field identifies a candidate, never a grant. In particular
// no HTTP header can select it. The host checks the current grant on every use.
type capability struct {
	Slug   string `json:"slug"`
	Digest []byte `json:"digest"`
}

var linkPath = regexp.MustCompile(`^/([a-z][a-z0-9-]{0,31})/([A-Za-z0-9_-]{43})$`)

func bearerDigest(value string) []byte {
	scheme, token, ok := strings.Cut(value, " ")
	if !ok || !strings.EqualFold(scheme, "Bearer") || token == "" {
		return nil
	}
	digest := sha256.Sum256([]byte(token))
	return digest[:]
}

func (req *request) publicTarget(u *url.URL) {
	// URL.Path is decoded exactly once, as in the Python listener. Preserve
	// the original target for OAuth, bearer-token routes and image probes.
	match := linkPath.FindStringSubmatch(u.Path)
	if match == nil {
		if strings.HasPrefix(u.Path, "/session/") {
			req.Target = []byte("/session/") // malformed: no candidate, always 404
		}
		return
	}
	switch match[1] {
	case "mcp", "oauth", "vision-probe":
		return
	}
	req.Target = []byte("/session/")
	if u.RawQuery != "" {
		return // never drop an invalid query and then grant access
	}
	sum := sha256.Sum256([]byte(match[2]))
	req.Capability = &capability{Slug: match[1], Digest: sum[:]}
}
