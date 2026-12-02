package main

// The tool catalogue and its dispatch: what an agent can call, and what it does.
// Only group TITLES are frozen into this list — everything else is read live.

import (
	"fmt"
	"os"
	"strings"
)

func obj(props map[string]any, required ...string) map[string]any {
	req := make([]any, len(required))
	for i, r := range required {
		req[i] = r
	}
	out := map[string]any{"type": "object", "properties": props}
	if len(req) > 0 {
		out["required"] = req
	}
	return out
}

func staticTools() []map[string]any {
	return []map[string]any{
		{
			"name":        "run_routine",
			"description": "Execute a saved routine immediately by group and name, validating args against its params_schema. Works for routines registered in this session even before compaction publishes them. Runs in the background automatically when the routine's timeout exceeds 120 s.",
			"inputSchema": obj(map[string]any{
				"group": map[string]any{"type": "string", "description": "Group slug, e.g. docker"},
				"name":  map[string]any{"type": "string", "description": "Routine name inside that group"},
				"args":  map[string]any{"type": "object", "description": "Arguments matching the routine's params_schema"},
			}, "group", "name"),
		},
		{
			"name":        "register_routine",
			"description": "Crystallize a verified multi-step script into a permanent routine. Writes the scripts and a typed manifest under the routine directory, runs the optional verify_args smoke test, and does NOT change the advertised tool list until the next compaction.",
			"inputSchema": obj(map[string]any{
				"group":       map[string]any{"type": "string"},
				"name":        map[string]any{"type": "string"},
				"description": map[string]any{"type": "string", "description": "20-100 words: what it does and when to reach for it"},
				"runtime":     map[string]any{"type": "string", "enum": []any{"bash", "python3", "node"}},
				"files": map[string]any{
					"type":        "array",
					"description": "Every script this routine needs; the entrypoint must be one of them",
					"items": obj(map[string]any{
						"path":    map[string]any{"type": "string"},
						"content": map[string]any{"type": "string"},
						"mode":    map[string]any{"type": "integer"},
					}, "path", "content"),
				},
				"entrypoint":    map[string]any{"type": "string"},
				"params_schema": map[string]any{"type": "object"},
				"timeout_ms":    map[string]any{"type": "integer", "minimum": 1, "maximum": 900000},
				"verify_args":   map[string]any{"type": "object", "description": "Smoke-test arguments; a failing verify leaves the routine in draft"},
			}, "group", "name", "description", "runtime", "files", "entrypoint"),
		},
		{
			"name":        "update_routine",
			"description": "Change an existing routine. The previous version is archived to history/ with the reason you give, the version number is bumped, and the advertised list stays frozen until compaction.",
			"inputSchema": obj(map[string]any{
				"group":         map[string]any{"type": "string"},
				"name":          map[string]any{"type": "string"},
				"description":   map[string]any{"type": "string"},
				"runtime":       map[string]any{"type": "string", "enum": []any{"bash", "python3", "node"}},
				"files":         map[string]any{"type": "array", "items": map[string]any{"type": "object"}},
				"entrypoint":    map[string]any{"type": "string"},
				"params_schema": map[string]any{"type": "object"},
				"timeout_ms":    map[string]any{"type": "integer", "minimum": 1, "maximum": 900000},
				"verify_args":   map[string]any{"type": "object"},
				"reason":        map[string]any{"type": "string"},
			}, "group", "name", "reason"),
		},
		{
			"name":        "delete_routine",
			"description": "Remove one routine. It is archived to history/ rather than erased, and the advertised list stays frozen until the next compaction.",
			"inputSchema": obj(map[string]any{
				"group":  map[string]any{"type": "string"},
				"name":   map[string]any{"type": "string"},
				"reason": map[string]any{"type": "string"},
			}, "group", "name", "reason"),
		},
		{
			"name":        "delete_group",
			"description": "Delete a whole group title. The title keeps appearing in the tool list until the next compaction, and every call to it returns 'title deleted'.",
			"inputSchema": obj(map[string]any{
				"group":  map[string]any{"type": "string"},
				"reason": map[string]any{"type": "string"},
			}, "group", "reason"),
		},
		{
			"name":        "list_routines",
			"description": "Compact index of every routine: group, name, status, version, call count and description. Use it when you know roughly what you want but not the exact name.",
			"inputSchema": obj(map[string]any{"group": map[string]any{"type": "string"}}),
		},
		{
			"name":        "inspect_routine",
			"description": "Full manifest and every script source for one routine, before you edit or run it.",
			"inputSchema": obj(map[string]any{
				"group": map[string]any{"type": "string"},
				"name":  map[string]any{"type": "string"},
			}, "group", "name"),
		},
		{
			"name":        "routine_stats",
			"description": "Execution telemetry from the ledger: total calls, failures, failure rate, and the slowest routines with their average and max duration.",
			"inputSchema": obj(map[string]any{}),
		},
		{
			"name":        "routine_job",
			"description": "Poll a background routine run by its job id. Long routines (timeout over 120 s) return a job id immediately instead of blocking the turn.",
			"inputSchema": obj(map[string]any{"job_id": map[string]any{"type": "string"}}, "job_id"),
		},
		{
			"name":        "search_extra_titles",
			"description": "List group titles that exist on disk but are not advertised yet because no compaction has happened since they were created.",
			"inputSchema": obj(map[string]any{}),
		},
		{
			"name":        "sync_compactor",
			"description": "Publish pending routines and groups to the tool list. Call this after a compaction (or with force=true) to unfreeze the snapshot and emit notifications/tools/list_changed.",
			"inputSchema": obj(map[string]any{"force": map[string]any{"type": "boolean"}}),
		},
	}
}

func titleEntries() []map[string]any {
	reg, _ := loadRegistry()
	out := []map[string]any{}
	for _, group := range reg.FrozenGroups {
		if _, err := os.Stat(groupPath(group)); err != nil {
			continue
		}
		state := fmt.Sprintf("%d routine(s)", len(listRoutines(group, false)))
		if isDeleted(group) {
			state = "DELETED — every call answers 'title deleted'"
		}
		out = append(out, map[string]any{
			"name":        titlePrefix + group,
			"description": fmt.Sprintf("Routine group '%s' (%s). Call with no arguments to list its routines and their descriptions; call with name+args to run one.", group, state),
			"inputSchema": obj(map[string]any{
				"name": map[string]any{"type": "string", "description": "Routine to run; omit to list the group"},
				"args": map[string]any{"type": "object"},
			}),
		})
	}
	return out
}

func toolList() []map[string]any {
	return append(staticTools(), titleEntries()...)
}

func str(args map[string]any, key string) string {
	if v, ok := args[key].(string); ok {
		return v
	}
	return ""
}

func callTool(name string, args map[string]any) (any, error) {
	if strings.HasPrefix(name, titlePrefix) {
		group := strings.TrimPrefix(name, titlePrefix)
		if isDeleted(group) {
			return nil, fail("title deleted: group %q was deleted at the owner's request and will disappear from the list at the next compaction", group)
		}
		if str(args, "name") == "" {
			rows := []map[string]any{}
			for _, m := range listRoutines(group, false) {
				rows = append(rows, map[string]any{"name": m.Name, "description": m.Description, "status": m.Status, "version": m.Version})
			}
			reg, _ := loadRegistry()
			return map[string]any{"group": group, "routines": rows, "frozen": contains(reg.FrozenGroups, group)}, nil
		}
		man, err := loadManifest(group, str(args, "name"))
		if err != nil {
			return nil, err
		}
		return runOrQueue(man, args["args"])
	}

	switch name {
	case "run_routine":
		if str(args, "group") == "" || str(args, "name") == "" {
			return nil, fail("missing required argument(s): group, name")
		}
		if isDeleted(str(args, "group")) {
			return nil, fail("title deleted: group %q was deleted and no longer runs", str(args, "group"))
		}
		man, err := loadManifest(str(args, "group"), str(args, "name"))
		if err != nil {
			return nil, err
		}
		return runOrQueue(man, args["args"])
	case "register_routine":
		return registerRoutine(args)
	case "update_routine":
		return updateRoutine(args)
	case "delete_routine":
		return deleteRoutine(args)
	case "delete_group":
		if str(args, "group") == "" || str(args, "reason") == "" {
			return nil, fail("missing required argument(s): group, reason")
		}
		return deleteGroup(str(args, "group"), str(args, "reason"))
	case "list_routines":
		return listAll(str(args, "group"))
	case "inspect_routine":
		return inspectRoutine(str(args, "group"), str(args, "name"))
	case "routine_stats":
		return statsReport()
	case "routine_job":
		return jobState(str(args, "job_id"))
	case "search_extra_titles":
		reg, _ := loadRegistry()
		return map[string]any{"pending": extraTitles(), "frozen_groups": reg.FrozenGroups}, nil
	case "sync_compactor":
		force, _ := args["force"].(bool)
		return syncNow(force)
	}
	return nil, fail("unknown tool: %s", name)
}
