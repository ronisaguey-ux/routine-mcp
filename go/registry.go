// Registry: the frozen title snapshot, group directories, manifests and sync.
// Only group TITLES are frozen into tools/list; descriptions and per-routine
// schemas are read live, which is why nothing here gates them.
package main

import (
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// ── types ────────────────────────────────────────────────────────────────────

type registryFile struct {
	Version      int      `json:"version"`
	FrozenGroups []string `json:"frozen_groups"`
	PendingSync  bool     `json:"pending_sync"`
	UpdatedAt    string   `json:"updated_at"`
	LastSyncAt   string   `json:"last_sync_at,omitempty"`
}

type fileSpec struct {
	Path    string `json:"path"`
	Content string `json:"content"`
	Mode    int    `json:"mode,omitempty"`
}

type fileInfo struct {
	Path   string `json:"path"`
	SHA256 string `json:"sha256"`
	Bytes  int    `json:"bytes"`
}

type stats struct {
	Calls    int `json:"calls"`
	Failures int `json:"failures"`
}

type manifest struct {
	Name        string         `json:"name"`
	Group       string         `json:"group"`
	Description string         `json:"description"`
	Runtime     string         `json:"runtime"`
	Entrypoint  string         `json:"entrypoint"`
	Files       []fileInfo     `json:"files"`
	Params      map[string]any `json:"params_schema"`
	TimeoutMS   int            `json:"timeout_ms"`
	Version     int            `json:"version"`
	Status      string         `json:"status"`
	PendingSync bool           `json:"pending_sync"`
	CreatedAt   string         `json:"created_at"`
	UpdatedAt   string         `json:"updated_at"`
	Stats       stats          `json:"stats"`
}

// ── registry ─────────────────────────────────────────────────────────────────

func loadRegistry() (registryFile, error) {
	reg := registryFile{Version: 1, FrozenGroups: []string{}}
	if _, err := readJSON(sub("registry.json"), &reg); err != nil {
		return reg, err
	}
	if reg.Version == 0 {
		reg.Version = 1
	}
	if reg.FrozenGroups == nil {
		reg.FrozenGroups = []string{}
	}
	return reg, nil
}

func saveRegistry(reg registryFile) error {
	reg.UpdatedAt = nowISO()
	return writeJSON(sub("registry.json"), reg)
}

func markPending() error {
	reg, err := loadRegistry()
	if err != nil {
		return err
	}
	if reg.PendingSync {
		return nil
	}
	reg.PendingSync = true
	return saveRegistry(reg)
}

func groupPath(group string) string { return filepath.Join(sub("groups"), group) }

func tombstone(group string) string { return filepath.Join(groupPath(group), ".deleted.json") }

func isDeleted(group string) bool {
	_, err := os.Stat(tombstone(group))
	return err == nil
}

func liveGroups() []string {
	entries, err := os.ReadDir(sub("groups"))
	if err != nil {
		return []string{}
	}
	out := []string{}
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		dir := sub(filepath.Join("groups", e.Name()))
		hasManifest := false
		if files, err := os.ReadDir(dir); err == nil {
			for _, f := range files {
				if strings.HasSuffix(f.Name(), ".json") && !strings.HasPrefix(f.Name(), ".") {
					hasManifest = true
					break
				}
			}
		}
		if hasManifest && !isDeleted(e.Name()) {
			out = append(out, e.Name())
		}
	}
	sort.Strings(out)
	return out
}

func deletedGroups() []string {
	entries, err := os.ReadDir(sub("groups"))
	if err != nil {
		return []string{}
	}
	out := []string{}
	for _, e := range entries {
		if e.IsDir() && isDeleted(e.Name()) {
			out = append(out, e.Name())
		}
	}
	sort.Strings(out)
	return out
}

func allTitles() []string {
	seen := map[string]bool{}
	for _, g := range append(liveGroups(), deletedGroups()...) {
		seen[g] = true
	}
	out := make([]string, 0, len(seen))
	for g := range seen {
		out = append(out, g)
	}
	sort.Strings(out)
	return out
}

func extraTitles() []map[string]any {
	frozen := map[string]bool{}
	reg, _ := loadRegistry()
	for _, g := range reg.FrozenGroups {
		frozen[g] = true
	}
	out := []map[string]any{}
	for _, g := range allTitles() {
		if frozen[g] {
			continue
		}
		out = append(out, map[string]any{"group": g, "deleted": isDeleted(g), "routines": len(listRoutines(g, false))})
	}
	return out
}

func manifestPath(group, name string) string {
	return filepath.Join(groupPath(group), name+".json")
}

func listRoutines(group string, includeDeleted bool) []manifest {
	files, err := os.ReadDir(groupPath(group))
	if err != nil {
		return []manifest{}
	}
	out := []manifest{}
	for _, f := range files {
		if !strings.HasSuffix(f.Name(), ".json") || strings.HasPrefix(f.Name(), ".") {
			continue
		}
		var man manifest
		ok, err := readJSON(filepath.Join(groupPath(group), f.Name()), &man)
		if !ok || err != nil {
			continue
		}
		if !includeDeleted && man.Status == statusDeleted {
			continue
		}
		out = append(out, man)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}

func loadManifest(group, name string) (manifest, error) {
	var man manifest
	ok, err := readJSON(manifestPath(group, name), &man)
	if err != nil {
		return man, err
	}
	if !ok {
		return man, fail("no such routine: %s/%s", group, name)
	}
	return man, nil
}

func saveManifest(man manifest) error {
	man.UpdatedAt = nowISO()
	return writeJSON(manifestPath(man.Group, man.Name), man)
}

func syncNow(force bool) (map[string]any, error) {
	if err := ensureDirs(); err != nil {
		return nil, err
	}
	reg, err := loadRegistry()
	if err != nil {
		return nil, err
	}
	before := append([]string{}, reg.FrozenGroups...)
	now := liveGroups()
	same := len(before) == len(now)
	if same {
		for i := range before {
			if before[i] != now[i] {
				same = false
				break
			}
		}
	}
	if same && !reg.PendingSync && !force {
		return map[string]any{"changed": false, "frozen_groups": before, "reason": "already in sync"}, nil
	}
	added, removed := []string{}, []string{}
	for _, g := range now {
		if !contains(before, g) {
			added = append(added, g)
		}
	}
	for _, g := range before {
		if !contains(now, g) {
			removed = append(removed, g)
		}
	}
	reg.FrozenGroups = now
	reg.PendingSync = false
	reg.LastSyncAt = nowISO()
	if err := saveRegistry(reg); err != nil {
		return nil, err
	}
	os.Remove(sub("sync.trigger"))
	return map[string]any{
		"changed":       !same,
		"added":         added,
		"removed":       removed,
		"frozen_groups": now,
		"last_sync_at":  reg.LastSyncAt,
	}, nil
}

func contains(list []string, v string) bool {
	for _, x := range list {
		if x == v {
			return true
		}
	}
	return false
}
