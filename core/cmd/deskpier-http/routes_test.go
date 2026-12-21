package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestPublicTargetIsolation(t *testing.T) {
	key := strings.Repeat("aB-9_", 8) + "XYZ"
	sum := sha256.Sum256([]byte(key))
	for _, tc := range []struct {
		path, slug string
		redact     bool
	}{
		{"/session/" + key, "session", true}, {"/dev-1/" + key + "?", "dev-1", true},
		{"/%73ession%2F%61" + key[1:], "session", true},
		{"/session/" + key + "/tail", "", true}, {"/session/" + key + "?q=1", "", true},
		{"/demo/" + key + "?x", "", true}, {"/session/short", "", true},
		{"/mcp/" + key, "", false}, {"/oauth/" + key, "", false},
		{"/vision-probe/" + key + ".png", "", false}, {"/demo/short", "", false},
		{"/%2573ession/" + key, "", false},
	} {
		r := httptest.NewRequest("POST", tc.path, nil)
		r.Header.Set("Deskpier-Capability", "untrusted")
		for _, side := range []byte{'P', 'L'} {
			var req request
			if err := json.Unmarshal(describe(r, side), &req); err != nil {
				t.Fatal(err)
			}
			if side == 'L' || !tc.redact {
				if string(req.Target) != tc.path || req.Capability != nil {
					t.Fatal("changed unrelated target")
				}
				continue
			}
			if string(req.Target) != "/session/" {
				t.Fatal("raw credential in request target")
			}
			if tc.slug == "" {
				if req.Capability != nil {
					t.Fatal("accepted malformed link")
				}
			} else if c := req.Capability; c == nil || c.Slug != tc.slug || !bytes.Equal(c.Digest, sum[:]) {
				t.Fatal("wrong route binding")
			}
		}
	}
}

func TestAuthorizationOnlyOnTheRightRoute(t *testing.T) {
	key := strings.Repeat("A", 43)
	sum := sha256.Sum256([]byte(key))
	for _, tc := range []struct {
		path, header, forwarded string
		fingerprint             bool
	}{
		{"/mcp/s", "bEaReR " + key, "", true},
		{"/%6Dcp%2Fs", "Bearer " + key, "", true},
		{"/mcp/s", "Basic " + key, "", false},
		{"/mcp/s", "Bearer ", "", false},
		{"/session/" + key, "Bearer " + key, "", false},
		{"/demo/" + key, "Bearer " + key, "", false},
		{"/oauth/token", "Basic " + key, "Basic " + key, false},
	} {
		r := httptest.NewRequest("POST", tc.path, nil)
		r.Header.Set("Authorization", tc.header)
		r.Header.Set("Deskpier-Bearer", key)
		var req request
		if err := json.Unmarshal(describe(r, 'P'), &req); err != nil {
			t.Fatal(err)
		}
		if tc.fingerprint != (req.Bearer != nil) || tc.fingerprint && !bytes.Equal(req.Bearer, sum[:]) {
			t.Fatal("invalid bearer selection")
		}
		count := 0
		for _, kv := range req.Headers {
			if string(kv[0]) == "authorization" {
				count++
				if string(kv[1]) != tc.forwarded {
					t.Fatal("wrong forwarded credential")
				}
			}
		}
		if count != 1 {
			t.Fatal("missing/duplicated presence marker")
		}
	}
}
