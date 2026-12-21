//go:build windows

package native

import (
	"encoding/json"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func addressPreferenceState(t *testing.T, a *App, id string) M {
	t.Helper()
	for _, raw := range state(t, a)["addresses"].([]any) {
		item := raw.(M)
		if item["id"] == id {
			return item
		}
	}
	t.Fatalf("address %q is missing", id)
	return nil
}

func addressPreferenceStored(t *testing.T, a *App, id string) Address {
	t.Helper()
	stored, err := load(a.path)
	if err != nil {
		t.Fatal(err)
	}
	r := stored.address(id)
	if r == nil {
		t.Fatalf("stored address %q is missing", id)
	}
	return *r
}

func TestAddressPreferenceSaveAndActivate(t *testing.T) {
	cases := []struct {
		name         string
		mode         string
		remember     bool
		activate     bool
		wantReview   string
		wantRemember bool
		wantMode     string
		wantActive   bool
	}{
		{name: "ask activates", mode: "ask", activate: true, wantReview: "ask", wantMode: "ask", wantActive: true},
		{name: "auto activates", mode: "auto", activate: true, wantReview: "auto", wantMode: "auto", wantActive: true},
		{name: "full once activates", mode: "full", activate: true, wantReview: "ask", wantMode: "full", wantActive: true},
		{name: "remembered full activates", mode: "full", remember: true, activate: true, wantReview: "full", wantRemember: true, wantMode: "full", wantActive: true},
		{name: "remembered full stays paused", mode: "full", remember: true, wantReview: "full", wantRemember: true, wantMode: "ask"},
		{name: "full once stays paused", mode: "full", wantReview: "ask", wantMode: "ask"},
		{name: "auto preference stays paused", mode: "auto", wantReview: "auto", wantMode: "ask"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			a := boot(t, t.TempDir())
			primary, _ := workspaceID(t, a, "primary")
			id := do(t, a, "save-address", M{
				"name": "preference", "services": []string{primary}, "primary": primary,
				"mode": tc.mode, "remember": tc.remember, "activate": tc.activate,
			})["id"].(string)
			current := addressPreferenceState(t, a, id)
			if current["active"] != tc.wantActive || current["mode"] != tc.wantMode {
				t.Fatalf("active/mode = %v/%v, want %v/%v", current["active"], current["mode"], tc.wantActive, tc.wantMode)
			}
			stored := addressPreferenceStored(t, a, id)
			if stored.Review != tc.wantReview || stored.Remember != tc.wantRemember {
				t.Fatalf("stored preference = %q/%v, want %q/%v", stored.Review, stored.Remember, tc.wantReview, tc.wantRemember)
			}
		})
	}
}

func TestAddressPreferenceRejectsInvalidActivation(t *testing.T) {
	a := boot(t, t.TempDir())
	primary, _ := workspaceID(t, a, "primary")
	send := func(draft M, want int) {
		t.Helper()
		draft["action"] = "save-address"
		draft["revision"] = state(t, a)["revision"]
		request(t, a.Panel+"/api/action", a.Key, draft, want)
	}
	send(M{"name": "bad mode", "services": []string{primary}, "primary": primary, "mode": "FULL", "activate": true}, 400)
	for _, mode := range []string{"auto", "full"} {
		send(M{"name": "without workspace " + mode, "services": []string{"demo"}, "mode": mode, "remember": true, "activate": true}, 400)
	}

	do(t, a, "stop", M{"id": primary})
	send(M{
		"name": "offline primary", "services": []string{primary}, "primary": primary,
		"mode": "full", "remember": true, "activate": true,
		"auto": true, "startup": []string{primary},
	}, 400)
	if len(state(t, a)["addresses"].([]any)) != 0 {
		t.Fatal("invalid activation created an address")
	}
	stored, err := load(a.path)
	if err != nil {
		t.Fatal(err)
	}
	if stored.service(primary).Auto {
		t.Fatal("failed activation changed startup preferences")
	}
}

func TestAddressPreferenceLegacyModeAndSlug(t *testing.T) {
	a := boot(t, t.TempDir())
	primary, _ := workspaceID(t, a, "primary")
	id := do(t, a, "save-address", M{
		"name": "legacy", "slug": "legacy-path", "services": []string{primary}, "primary": primary,
	})["id"].(string)
	before := addressPreferenceStored(t, a, id)
	if before.Review != "" || before.Remember {
		t.Fatalf("legacy save invented a preference: %+v", before)
	}
	if current := addressPreferenceState(t, a, id); current["active"] != false || current["mode"] != "ask" {
		t.Fatalf("legacy save changed pause behavior: %s", asJSON(current))
	}

	do(t, a, "save-address", M{
		"id": id, "name": "renamed", "slug": "", "services": []string{primary}, "primary": primary,
	})
	after := addressPreferenceStored(t, a, id)
	if after.Slug != before.Slug || after.Key != before.Key {
		t.Fatal("blank edit slug replaced the legacy path or key")
	}

	generated := do(t, a, "save-address", M{"name": "generated", "services": []string{"demo"}})["id"].(string)
	slug := addressPreferenceStored(t, a, generated).Slug
	if !regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`).MatchString(slug) {
		t.Fatalf("generated slug %q is incompatible with the old Vue format", slug)
	}

	for _, invalid := range []string{"Uppercase", "under_score", "1leading", "-leading", "a/b", strings.Repeat("a", 33)} {
		t.Run("invalid slug "+invalid, func(t *testing.T) {
			draft := M{
				"action": "save-address", "name": "invalid", "slug": invalid,
				"services": []string{"demo"}, "mode": "ask", "revision": state(t, a)["revision"],
			}
			request(t, a.Panel+"/api/action", a.Key, draft, 400)
		})
	}
}

func TestAddressPreferenceRecoveryNeverRestoresFull(t *testing.T) {
	dir := t.TempDir()
	a := boot(t, dir)
	primary, _ := workspaceID(t, a, "primary")
	autoID := do(t, a, "save-address", M{
		"name": "automatic", "services": []string{primary}, "primary": primary,
		"mode": "auto", "activate": true, "auto": true, "startup": []string{primary},
	})["id"].(string)
	fullID := do(t, a, "save-address", M{
		"name": "remembered full", "services": []string{primary}, "primary": primary,
		"mode": "full", "remember": true, "activate": true, "auto": true,
	})["id"].(string)
	if addressPreferenceState(t, a, autoID)["mode"] != "auto" || addressPreferenceState(t, a, fullID)["mode"] != "full" {
		t.Fatal("confirmed modes were not activated")
	}

	do(t, a, "pause-address", M{"id": fullID})
	if current := addressPreferenceState(t, a, fullID); current["active"] != false || current["mode"] != "ask" {
		t.Fatal("pause retained full access")
	}
	do(t, a, "resume-address", M{"id": fullID})
	if current := addressPreferenceState(t, a, fullID); current["active"] != true || current["mode"] != "ask" {
		t.Fatal("resume silently restored full access")
	}
	do(t, a, "mode", M{"id": fullID, "mode": "full"})
	if addressPreferenceState(t, a, fullID)["mode"] != "full" {
		t.Fatal("explicit mode switch no longer works")
	}

	do(t, a, "stop", M{"id": primary})
	if addressPreferenceState(t, a, autoID)["mode"] != "ask" || addressPreferenceState(t, a, fullID)["mode"] != "ask" {
		t.Fatal("primary revocation retained an elevated mode")
	}
	do(t, a, "start", M{"id": primary})
	if current := addressPreferenceState(t, a, autoID); current["active"] != true || current["mode"] != "auto" {
		t.Fatal("legal auto recovery did not restore auto review")
	}
	if current := addressPreferenceState(t, a, fullID); current["active"] != true || current["mode"] != "ask" {
		t.Fatal("primary restart silently restored full access")
	}

	do(t, a, "mode", M{"id": fullID, "mode": "full"})
	beforeReset := addressPreferenceStored(t, a, fullID)
	do(t, a, "reset-address", M{"id": fullID})
	afterReset := addressPreferenceStored(t, a, fullID)
	if afterReset.Key == beforeReset.Key || afterReset.Review != "full" || !afterReset.Remember {
		t.Fatal("reset lost the key rotation or remembered preference")
	}
	if current := addressPreferenceState(t, a, fullID); current["active"] != false || current["mode"] != "ask" {
		t.Fatal("reset retained full access")
	}
	do(t, a, "resume-address", M{"id": fullID})
	if addressPreferenceState(t, a, fullID)["mode"] != "ask" {
		t.Fatal("resume after reset restored full access")
	}

	a.Close()
	b := boot(t, dir)
	if current := addressPreferenceState(t, b, autoID); current["active"] != true || current["mode"] != "auto" {
		t.Fatal("process restart did not recover a legal auto address")
	}
	if current := addressPreferenceState(t, b, fullID); current["active"] != true || current["mode"] != "ask" {
		t.Fatal("process restart silently recovered full access")
	}
	stored := addressPreferenceStored(t, b, fullID)
	if stored.Review != "full" || !stored.Remember {
		t.Fatal("remembered preference did not survive restart")
	}
}

func TestAddressPreferenceOptionalConfig(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.dpapi")
	legacy := config{Format: 1, Addresses: []Address{{
		ID: "legacy", Name: "legacy", Slug: "Legacy_Path", Key: secret(),
	}}}
	if err := save(path, legacy); err != nil {
		t.Fatal(err)
	}
	loaded, err := load(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(loaded.Addresses) != 1 || loaded.Addresses[0].Review != "" || loaded.Addresses[0].Remember {
		t.Fatalf("old config was not defaulted safely: %+v", loaded.Addresses)
	}
	raw, err := json.Marshal(loaded.Addresses[0])
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), `"Review"`) || strings.Contains(string(raw), `"Remember"`) {
		t.Fatalf("zero preferences were not optional JSON fields: %s", raw)
	}
	loaded.Addresses[0].Review = "full"
	loaded.Addresses[0].Remember = true
	if err := save(path, loaded); err != nil {
		t.Fatal(err)
	}
	loaded, err = load(path)
	if err != nil || loaded.Addresses[0].Review != "full" || !loaded.Addresses[0].Remember {
		t.Fatalf("preference round trip failed: %+v, %v", loaded.Addresses, err)
	}
}
