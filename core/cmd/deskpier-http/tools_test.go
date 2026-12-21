package main

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestToolHeadersOnlyForSimpleRequests(t *testing.T) {
	const mime = "application/json"
	for _, tc := range []struct {
		k, v string
		ok   bool
	}{
		{"Content-Type", mime, true}, {"Content-Type", mime + "; charset=UTF-8", true},
		{"Content-Type", "text/plain", false}, {"Accept", "text/event-stream", false},
		{"MCP-Session-Id", "some-session", false}, {"Content-Encoding", "deflate", false},
	} {
		r := httptest.NewRequest("POST", "/mcp/a", nil)
		r.Header.Set("Accept", "text/event-stream, application/json")
		r.Header.Set("Content-Type", mime)
		r.Header.Set(tc.k, tc.v)
		if toolHeaders(r) != tc.ok {
			t.Errorf("%s %q", tc.k, tc.v)
		}
		r.Header.Add("Accept", mime)
		if toolHeaders(r) {
			t.Error("ambiguous Accept")
		}
	}
}

func TestToolEnvelopes(t *testing.T) {
	for _, tc := range []struct {
		data, id string
		op       byte
	}{
		{`{"jsonrpc":"2.0","id":0,"method":"tools/list"}`, "0", 'D'},
		{`{"id":"🙂\"\\","params":{},"method":"tools/list","jsonrpc":"2.0"}`, `"🙂\"\\"`, 'D'},
		{`{"id":9007199254740993,"method":"tools/call","jsonrpc":"2.0","params":{"name":"a","arguments":{"x":-20}}}`, "9007199254740993", 'C'},
		{`{"id":-1,"jsonrpc":"2.0","method":"tools/call","params":{"name":"工具"}}`, "-1", 'C'},
	} {
		op, id := classifyTool([]byte(tc.data))
		if op != tc.op || string(id) != tc.id {
			t.Fatalf("%s: %c %s", tc.data, op, id)
		}
		w := httptest.NewRecorder()
		w.Header().Set("Content-Length", "2")
		if err := beginResult(w, 200, id); err != nil {
			t.Fatal(err)
		}
		w.Write([]byte("{}}"))
		var result map[string]json.RawMessage
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || string(result["id"]) != tc.id || w.Result().ContentLength != int64(w.Body.Len()) {
			t.Fatal("corrupt response")
		}
	}
}

func TestCompatibilityFallbackBeforeDispatch(t *testing.T) {
	for _, tail := range []string{
		`"method":"tools/list"}`, `"id":false,"method":"tools/list"}`, `"id":null,"method":"tools/list"}`,
		`"id":1.5,"method":"tools/list"}`, `"id":0,"method":"tools/list","params":{"cursor":"1"}}`,
		`"id":0,"method":"tools/list","unknown":true}`, `"id":0,"method":"initialize"}`,
		`"id":0,"method":"tools/list"}{}`, `"id":0,"id":1,"method":"tools/list"}`,
		`"id":0,"method":"tools/call","params":{"name":"a","name":"b"}}`,
		`"id":0,"method":"tools/call","params":{"name":"a","arguments":[]}}`,
		`"id":0,"method":"tools/call","params":{"name":"a","_meta":{}}}`,
		`"id":0,"method":"tools/call","params":null}`, `"id":0,"method":"tools/call"}`,
		`"id":0,"method":"tools/list"}` + strings.Repeat(" ", maxBody),
	} {
		if op, id := classifyTool([]byte(`{"jsonrpc":"2.0",` + tail)); op != 'B' || id != nil {
			t.Fatalf("unexpected native path: %.96s", tail)
		}
	}
}
