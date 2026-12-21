//go:build windows

package native

import (
	"slices"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// Summaries are safe to poll. Only the authenticated panel can open an
// individual command, and only while its original grants are live. Never
// retain output or arbitrary third-party tool arguments.
type callEntry struct {
	id, service, serviceID, tool, source, addressID string
	sequence                                        uint64
	argumentNames                                   []string
	argumentCount, resultCount                      int
	structured                                      bool
	start                                           time.Time
	duration                                        int64
	status                                          string
	command                                         string
	exit                                            *uint32
	grant                                           owner
	release                                         func()
}

// Input keys can themselves be sensitive. As in the original console,
// include only short, printable names declared by this tool's input schema.
func declaredNames[T any](properties M, fields map[string]T) []string {
	names := []string{}
	for name := range fields {
		if _, ok := properties[name]; !ok || name == "" || utf8.RuneCountInString(name) > 80 || strings.IndexFunc(name, func(r rune) bool { return !unicode.IsPrint(r) }) != -1 {
			continue
		}
		names = append(names, name)
		if len(names) == 16 {
			break
		}
	}
	slices.Sort(names)
	return names
}

func (a *App) beginEntry(b binding, count int, names []string) *callEntry {
	a.mu.Lock()
	defer a.mu.Unlock()
	// Publish a separate, immutable summary. The executing goroutine owns
	// the mutable fields, including any command, until it records the result.
	a.historyVersion++
	h := callEntry{argumentCount: count, argumentNames: names, serviceID: b.svc.ID, addressID: b.addressID, service: b.svc.Name, tool: b.name, source: b.source,
		start: time.Now(), sequence: a.historyVersion}
	live := h
	live.status = "运行中"
	if len(a.history) == 50 {
		a.history[49].forget()
		a.history = a.history[:49]
	}
	a.history = append([]*callEntry{&live}, a.history...)
	h.grant = b.owner()
	return &h
}

func (h *callEntry) available() bool {
	return h.command != "" && h.grant.access.Err() == nil && h.grant.route.Err() == nil
}
func (h *callEntry) forget() {
	if h.release != nil {
		h.release()
		h.release = nil
	}
	h.command = ""
	h.grant = owner{}
}
func (a *App) record(h *callEntry, status string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	// Cleared or evicted in-flight calls never reappear.
	idx := slices.IndexFunc(a.history, func(v *callEntry) bool { return v.sequence == h.sequence })
	if idx < 0 {
		return
	}
	select {
	case <-a.done:
		return
	default:
	}
	a.historyVersion++
	h.duration = time.Since(h.start).Milliseconds()
	h.status = status
	if status == "成功" && h.exit != nil && *h.exit != 0 {
		h.status = "失败"
	}
	if h.available() && status != "中断" {
		h.id = secret()
		h.release = h.grant.watch(func() { a.mu.Lock(); defer a.mu.Unlock(); h.forget() })
	} else {
		h.forget()
	}
	a.history[idx] = h
}
func (a *App) historySummary() []M {
	out := make([]M, 0, len(a.history))
	for _, h := range a.history {
		m := M{"sequence": h.sequence, "address": h.addressID, "started": h.start.UnixMilli(), "arguments": h.argumentCount, "argumentNames": h.argumentNames, "results": h.resultCount, "structured": h.structured, "sid": h.serviceID, "service": h.service, "source": h.source, "tool": h.tool, "status": h.status,
			"time": h.start.Format("15:04:05"), "ms": h.duration}
		if h.available() {
			m["detail"] = h.id
		}
		out = append(out, m)
	}
	return out
}
func (a *App) clearHistory() {
	a.historyVersion++
	for _, h := range a.history {
		h.forget()
	}
	a.history = nil
}
