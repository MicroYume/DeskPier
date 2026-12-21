//go:build windows

package native

import (
	"context"
	"errors"
	"os"
	"path/filepath"

	"deskpier.local/core/internal/localfs"
)

// Keep just the last group per workspace. Write the recovery record before
// touching the first target. Startup never automatically overwrites a file.
type historyEntry struct {
	ID, Identity string
	Recovery     bool
	Changes      []fileChange
}

func (a *App) journalPath(id string) string {
	return filepath.Join(a.options.Dir, "changes-"+id+".dpapi")
}
func (a *App) readJournal() error {
	a.files = map[string]historyEntry{}
	for _, s := range a.config.Servers {
		if s.Kind != "workspace" {
			continue
		}
		var h historyEntry
		e := read(a.journalPath(s.ID), &h)
		if os.IsNotExist(e) {
			continue
		}
		if e != nil || h.Identity != s.Identity || len(h.Changes) == 0 || len(h.Changes) > 16 {
			return errStorage
		}
		a.files[s.ID] = h
	}
	return nil
}
func (a *App) recovery(id string) bool { return a.files[id].Recovery }
func (a *App) storeHistory(s Service, h historyEntry) error {
	if e := save(a.journalPath(s.ID), h); e != nil {
		return e
	}
	a.files[s.ID] = h
	a.revision++
	return nil
}
func (a *App) forgetHistory(id string) error {
	if e := os.Remove(a.journalPath(id)); e != nil && !os.IsNotExist(e) {
		return errStorage
	}
	delete(a.files, id)
	a.revision++
	return nil
}
func (a *App) restoreFiles(s Service, h historyEntry) error {
	for _, change := range h.Changes {
		v, e := localfs.Snapshot(s.Root, a.options.Forbidden, change.Path)
		if e != nil || v != change.After && (!h.Recovery || v != change.Before) {
			return draftConflict
		}
	}
	if !h.Recovery {
		h.Recovery = true
		if e := a.storeHistory(s, h); e != nil {
			return e
		}
	}
	for i := len(h.Changes) - 1; i >= 0; i-- {
		change := h.Changes[i]
		v, e := localfs.Snapshot(s.Root, a.options.Forbidden, change.Path)
		if e != nil {
			return e
		}
		if v == change.Before {
			continue
		}
		if e = localfs.Replace(context.Background(), s.Root, a.options.Forbidden, change.Path, change.After, change.Before); e != nil {
			return e
		}
	}
	return a.forgetHistory(s.ID)
}
func (a *App) commitFiles(ctx context.Context, s Service, changes []fileChange) error {
	if a.recovery(s.ID) || len(changes) == 0 {
		return errInvalid
	}
	for _, change := range changes {
		v, e := localfs.Snapshot(s.Root, a.options.Forbidden, change.Path)
		if e != nil || v != change.Before {
			return draftConflict
		}
	}
	h := historyEntry{ID: secret(), Identity: s.Identity, Recovery: true, Changes: changes}
	previous, had := a.files[s.ID]
	if e := a.storeHistory(s, h); e != nil {
		return e
	}
	for i, item := range changes {
		if e := localfs.Replace(ctx, s.Root, a.options.Forbidden, item.Path, item.Before, item.After); e != nil {
			h.Changes = h.Changes[:i]
			if i > 0 {
				if e := a.restoreFiles(s, h); e != nil {
					return errors.New("写入未完成，请从本机工作区检查恢复记录。")
				}
			} else if !had {
				if e := a.forgetHistory(s.ID); e != nil {
					return e
				}
			}
			if had {
				if e := a.storeHistory(s, previous); e != nil {
					return e
				}
			}
			return e
		}
	}
	h.Recovery = false
	return a.storeHistory(s, h)
}
func (a *App) workSummary() (drafts, history []M) {
	drafts, history = []M{}, []M{}
	for o, d := range a.drafts {
		if o.access.Err() == nil && o.route.Err() == nil && len(d.changes) > 0 {
			drafts = append(drafts, M{"id": d.ID, "service": d.Service, "source": d.Source, "revision": d.rev, "count": len(d.changes)})
		}
	}
	for id, h := range a.files {
		history = append(history, M{"service": id, "id": h.ID, "recovery": h.Recovery, "count": len(h.Changes)})
	}
	return
}
func (a *App) draftAction(x action) (M, error) {
	var d *draft
	var sid string
	var h historyEntry
	for o, v := range a.drafts {
		if v.ID == x.ID && o.access.Err() == nil && o.route.Err() == nil && len(v.changes) > 0 {
			d = v
			sid = d.Service
			break
		}
	}
	if d == nil {
		for id, v := range a.files {
			if v.ID == x.ID {
				sid = id
				h = v
				break
			}
		}
	}
	s := a.config.service(sid)
	if s == nil || s.Kind != "workspace" {
		return nil, errStale
	}
	if x.Action == "draft-preview" {
		files := h.Changes
		if d != nil {
			files = sortedChanges(d.changes)
		}
		return M{"files": files}, nil
	}
	if d == nil && x.Action == "forget-undo" {
		return M{}, a.forgetHistory(sid)
	}
	if !a.running(sid) {
		return nil, errUnavailable
	}
	r := a.runs[sid]
	select {
	case r.serial <- struct{}{}:
		defer func() { <-r.serial }()
	default:
		return nil, errors.New("工作区正在处理请求，请稍后重试。")
	}
	if x.Action == "draft-discard" && d != nil {
		d.changes = map[string]fileChange{}
		d.rev++
		d.ID = secret()
		a.revision++
		return M{}, nil
	}
	_, unlock, e := pin(s.Root, s.Identity)
	if e != nil {
		return nil, e
	}
	defer unlock()
	if d == nil && x.Action == "undo-write" {
		return M{}, a.restoreFiles(*s, h)
	}
	if d == nil || x.Action != "draft-apply" {
		return nil, errInvalid
	}
	if e := a.commitFiles(r.ctx, *s, sortedChanges(d.changes)); e != nil {
		return nil, e
	}
	d.changes = map[string]fileChange{}
	d.rev++
	d.ID = secret()
	a.revision++
	return M{}, nil
}
