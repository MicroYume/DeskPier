package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Limit the native lane to ordinary stateless, JSON-only tool requests.
// Session state, negotiation, extensions and validation errors belong to
// the SDK. Neither this check nor parsing a packet grants any authority.
func toolHeaders(r *http.Request) bool {
	if r.Method != "POST" || r.ContentLength > maxBody || len(r.Header.Values("Content-Type")) != 1 ||
		len(r.Header.Values("Accept")) != 1 || len(r.Header.Values("Mcp-Session-Id")) != 0 ||
		len(r.Header.Values("Mcp-Protocol-Version")) > 1 || r.Header.Get("Content-Encoding") != "" {
		return false
	}
	media, _, _ := strings.Cut(r.Header.Get("Content-Type"), ";")
	if strings.TrimSpace(media) != "application/json" {
		return false
	}
	for _, accept := range strings.Split(r.Header.Get("Accept"), ",") {
		if strings.TrimSpace(accept) == "application/json" {
			return true
		}
	}
	return false
}

// Read the envelope only. Do not decode or re-encode the arguments or coerce
// integer IDs into float64. Ambiguous packets stay on the compatibility path.
func object(raw []byte, maxFields int) (map[string]json.RawMessage, bool) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if t, err := dec.Token(); err != nil || t != json.Delim('{') {
		return nil, false
	}
	fields := make(map[string]json.RawMessage, maxFields)
	for dec.More() {
		key, err := dec.Token()
		k, ok := key.(string)
		if err != nil || !ok || len(fields) >= maxFields || fields[k] != nil {
			return nil, false
		}
		var value json.RawMessage
		if dec.Decode(&value) != nil {
			return nil, false
		}
		fields[k] = value
	}
	if t, err := dec.Token(); err != nil || t != json.Delim('}') || len(bytes.TrimSpace(raw[dec.InputOffset():])) != 0 {
		return nil, false
	}
	return fields, true
}

// C and D retain the original JSON for the registered handler's typed
// validation. B means ordinary body: no handler has been dispatched yet.
func classifyTool(data []byte) (byte, []byte) {
	if len(data) > maxBody || !utf8.Valid(data) {
		return 'B', nil
	}
	fields, ok := object(data, 4)
	if !ok || string(fields["jsonrpc"]) != `"2.0"` {
		return 'B', nil
	}
	id := fields["id"]
	if len(id) == 0 || len(id) > 1024 {
		return 'B', nil
	}
	if id[0] != '"' {
		if _, err := strconv.ParseInt(string(id), 10, 64); err != nil {
			return 'B', nil
		}
	}
	params := fields["params"]
	if len(fields) == 4 && params == nil {
		return 'B', nil
	}
	switch string(fields["method"]) {
	case `"tools/list"`:
		if params == nil || string(params) == "{}" {
			return 'D', id
		}
	case `"tools/call"`:
		args, ok := object(params, 2)
		if !ok || len(args["name"]) == 0 || args["name"][0] != '"' {
			return 'B', nil
		}
		if len(args) == 1 || (len(args["arguments"]) > 0 && args["arguments"][0] == '{') {
			return 'C', id
		}
	}
	return 'B', nil
}

func beginResult(w http.ResponseWriter, status int, id []byte) error {
	size, err := strconv.Atoi(w.Header().Get("Content-Length"))
	if err != nil || size < 0 || status != 200 || len(id) == 0 {
		return http.ErrAbortHandler
	}
	prefix := `{"jsonrpc":"2.0","id":` + string(id) + `,"result":`
	w.Header().Set("Content-Length", strconv.Itoa(size+len(prefix)+1))
	w.WriteHeader(status)
	_, err = w.Write([]byte(prefix))
	return err
}
