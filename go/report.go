// Reporting and housekeeping: list, inspect, stats, history archive and the
// small helpers the tool layer shares.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

func listAll(group string) (any, error) {
	groups := []string{}
	if group != "" {
		groups = []string{group}
	} else {
		groups = append(liveGroups(), deletedGroups()...)
		sort.Strings(groups)
	}
	rows := []map[string]any{}
	for _, g := range groups {
		for _, m := range listRoutines(g, true) {
			rows = append(rows, map[string]any{
				"group": g, "name": m.Name, "status": m.Status, "version": m.Version,
				"pending_sync": m.PendingSync, "calls": m.Stats.Calls,
				"description": m.Description, "title_deleted": isDeleted(g),
			})
		}
	}
	return map[string]any{"count": len(rows), "routines": rows}, nil
}

func inspectRoutine(group, name string) (any, error) {
	man, err := loadManifest(group, name)
	if err != nil {
		return nil, err
	}
	sources := map[string]string{}
	for _, f := range man.Files {
		b, err := os.ReadFile(filepath.Join(groupPath(group), f.Path))
		if err != nil {
			sources[f.Path] = "<unreadable: " + err.Error() + ">"
			continue
		}
		sources[f.Path] = string(b)
	}
	return map[string]any{"manifest": man, "sources": sources, "title_deleted": isDeleted(group)}, nil
}

func statsReport() (any, error) {
	calls, failures := 0, 0
	per := map[string]map[string]int{}
	data, err := os.ReadFile(sub("ledger.jsonl"))
	if err == nil {
		for _, line := range strings.Split(string(data), "\n") {
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			var row map[string]any
			if json.Unmarshal([]byte(line), &row) != nil {
				continue
			}
			calls++
			code := intOr(row["exit_code"], 0)
			if code != 0 {
				failures++
			}
			key := fmt.Sprint(row["group"], "__", row["name"])
			e := per[key]
			if e == nil {
				e = map[string]int{"calls": 0, "failures": 0, "total_ms": 0, "max_ms": 0}
				per[key] = e
			}
			e["calls"]++
			if code != 0 {
				e["failures"]++
			}
			ms := intOr(row["duration_ms"], 0)
			e["total_ms"] += ms
			if ms > e["max_ms"] {
				e["max_ms"] = ms
			}
		}
	}
	slowest := []map[string]any{}
	for k, v := range per {
		slowest = append(slowest, map[string]any{
			"routine": k, "avg_ms": v["total_ms"] / max(1, v["calls"]),
			"max_ms": v["max_ms"], "calls": v["calls"],
		})
	}
	sort.Slice(slowest, func(i, j int) bool {
		return intOr(slowest[i]["avg_ms"], 0) > intOr(slowest[j]["avg_ms"], 0)
	})
	if len(slowest) > 10 {
		slowest = slowest[:10]
	}
	rate := 0.0
	if calls > 0 {
		rate = float64(failures) / float64(calls)
	}
	groups := map[string]int{}
	for _, g := range liveGroups() {
		groups[g] = len(listRoutines(g, false))
	}
	return map[string]any{
		"calls": calls, "failures": failures, "failure_rate": rate,
		"slowest": slowest, "routines": per, "groups": groups,
	}, nil
}

func parseFiles(raw any) []fileSpec {
	out := []fileSpec{}
	list, ok := raw.([]any)
	if !ok {
		return out
	}
	for _, item := range list {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		out = append(out, fileSpec{
			Path:    str(m, "path"),
			Content: str(m, "content"),
			Mode:    intOr(m["mode"], 0o755),
		})
	}
	return out
}

func intOr(v any, def int) int {
	switch n := v.(type) {
	case float64:
		return int(n)
	case int:
		return n
	case int64:
		return int(n)
	}
	return def
}

func archive(man manifest, reason string) error {
	dest := filepath.Join(sub("history"), fmt.Sprintf("%s__%s.v%d.%s.bak",
		man.Group, man.Name, man.Version, time.Now().UTC().Format("20060102T150405")))
	if err := os.MkdirAll(sub("history"), 0o755); err != nil {
		return err
	}
	if err := copyTree(groupPath(man.Group), dest); err != nil {
		return err
	}
	return appendJSONL(filepath.Join(sub("history"), "reasons.jsonl"), map[string]any{
		"group": man.Group, "name": man.Name, "version": man.Version, "reason": reason, "at": nowISO(),
	})
}
