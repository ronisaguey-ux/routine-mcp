// The operations behind each tool: register, update, delete, list, inspect,
// stats. Split from tools.go so the catalogue and the behaviour can be read
// (and reviewed) separately.
package main

import (
	"os"
	"path/filepath"
	"strings"
)

func runOrQueue(man manifest, rawArgs any) (any, error) {
	args, _ := rawArgs.(map[string]any)
	if args == nil {
		args = map[string]any{}
	}
	if wantsBackground(man) {
		return startBackground(man, args)
	}
	return runForeground(man, args, false)
}

func runOrQueueAllowDraft(man manifest, args map[string]any) (runResult, error) {
	return runForeground(man, args, true)
}

func verify(man manifest, hasVerify bool, verifyArgs map[string]any) map[string]any {
	if !hasVerify {
		return map[string]any{"verified": false, "reason": "no verify_args supplied — routine left in draft"}
	}
	res, err := runOrQueueAllowDraft(man, verifyArgs)
	if err != nil {
		return map[string]any{"verified": false, "reason": err.Error()}
	}
	return map[string]any{
		"verified":  res.ExitCode == 0,
		"exit_code": res.ExitCode,
		"stdout":    truncate(res.Stdout, 2000),
		"stderr":    truncate(res.Stderr, 2000),
	}
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n]
}

func writeFiles(group string, files []fileSpec, entrypoint string) ([]fileInfo, error) {
	if len(files) == 0 {
		return nil, fail("files must be a non-empty list of {path, content, mode?}")
	}
	base, err := filepath.Abs(groupPath(group))
	if err != nil {
		return nil, err
	}
	written := []fileInfo{}
	seen := map[string]bool{}
	for _, f := range files {
		rel, err := checkRelPath(f.Path)
		if err != nil {
			return nil, err
		}
		if seen[rel] {
			return nil, fail("duplicate file path in one routine: %s", rel)
		}
		seen[rel] = true
		target := filepath.Join(base, rel)
		absTarget, err := filepath.Abs(target)
		if err != nil || !strings.HasPrefix(absTarget, base+string(os.PathSeparator)) {
			return nil, fail("%s: resolves outside the group directory", rel)
		}
		if err := os.MkdirAll(filepath.Dir(absTarget), 0o755); err != nil {
			return nil, err
		}
		if err := os.WriteFile(absTarget, []byte(f.Content), 0o755); err != nil {
			return nil, err
		}
		written = append(written, fileInfo{Path: rel, SHA256: sha256Hex(f.Content), Bytes: len(f.Content)})
	}
	if !seen[entrypoint] {
		return nil, fail("entrypoint %q is not one of the files listed", entrypoint)
	}
	return written, nil
}

func registerRoutine(args map[string]any) (any, error) {
	group, err := checkSlug(str(args, "group"), "group")
	if err != nil {
		return nil, err
	}
	name, err := checkSlug(str(args, "name"), "routine name")
	if err != nil {
		return nil, err
	}
	desc, err := checkDesc(str(args, "description"))
	if err != nil {
		return nil, err
	}
	rt := str(args, "runtime")
	if _, err := runtimeArgv(rt); err != nil {
		return nil, err
	}
	if isDeleted(group) {
		return nil, fail("title deleted: group %q was deleted; use another slug", group)
	}
	if _, err := os.Stat(manifestPath(group, name)); err == nil {
		return nil, fail("%s/%s already exists — use update_routine (it archives the old version)", group, name)
	}
	files := parseFiles(args["files"])
	entry := str(args, "entrypoint")
	written, err := writeFiles(group, files, entry)
	if err != nil {
		return nil, err
	}
	params, _ := args["params_schema"].(map[string]any)
	if params == nil {
		params = map[string]any{"type": "object", "properties": map[string]any{}}
	}
	timeout := intOr(args["timeout_ms"], defaultTimeoutMS)
	man := manifest{
		Name: name, Group: group, Description: desc, Runtime: rt, Entrypoint: entry,
		Files: written, Params: params, TimeoutMS: timeout, Version: 1,
		Status: statusDraft, PendingSync: true, CreatedAt: nowISO(), UpdatedAt: nowISO(),
	}
	if err := saveManifest(man); err != nil {
		return nil, err
	}
	if err := markPending(); err != nil {
		return nil, err
	}
	verifyArgs, hasVerify := args["verify_args"].(map[string]any)
	if !hasVerify && args["verify_args"] == nil {
		hasVerify = false
	}
	check := verify(man, hasVerify, verifyArgs)
	man.Status = statusDraft
	if v, _ := check["verified"].(bool); v {
		man.Status = statusActive
	}
	if err := saveManifest(man); err != nil {
		return nil, err
	}
	reg, _ := loadRegistry()
	out := map[string]any{
		"group": group, "name": name, "version": 1, "status": man.Status,
		"verify": check, "callable_now_via": "run_routine",
		"advertised_after": "next compaction (sync_compactor)",
		"title_pending":    !contains(reg.FrozenGroups, group),
	}
	if w := descWarning(desc); w != "" {
		out["warning"] = w
	}
	return out, nil
}

func updateRoutine(args map[string]any) (any, error) {
	group, err := checkSlug(str(args, "group"), "group")
	if err != nil {
		return nil, err
	}
	name, err := checkSlug(str(args, "name"), "routine name")
	if err != nil {
		return nil, err
	}
	reason := str(args, "reason")
	if reason == "" {
		return nil, fail("missing required argument(s): reason")
	}
	man, err := loadManifest(group, name)
	if err != nil {
		return nil, err
	}
	if err := archive(man, reason); err != nil {
		return nil, err
	}
	if raw, ok := args["files"].([]any); ok && len(raw) > 0 {
		files := parseFiles(raw)
		entry := man.Entrypoint
		if e := str(args, "entrypoint"); e != "" {
			entry = e
		}
		written, err := writeFiles(group, files, entry)
		if err != nil {
			return nil, err
		}
		man.Files, man.Entrypoint = written, entry
	} else if str(args, "entrypoint") != "" {
		return nil, fail("entrypoint cannot change without its files")
	}
	if d := str(args, "description"); d != "" {
		v, err := checkDesc(d)
		if err != nil {
			return nil, err
		}
		man.Description = v
	}
	if rt := str(args, "runtime"); rt != "" {
		if _, err := runtimeArgv(rt); err != nil {
			return nil, err
		}
		man.Runtime = rt
	}
	if ps, ok := args["params_schema"].(map[string]any); ok {
		man.Params = ps
	}
	if t := intOr(args["timeout_ms"], 0); t > 0 {
		man.TimeoutMS = t
	}
	man.Version++
	man.PendingSync = true
	if err := saveManifest(man); err != nil {
		return nil, err
	}
	if err := markPending(); err != nil {
		return nil, err
	}
	verifyArgs, hasVerify := args["verify_args"].(map[string]any)
	check := verify(man, hasVerify, verifyArgs)
	man.Status = statusDraft
	if v, _ := check["verified"].(bool); v {
		man.Status = statusActive
	}
	if err := saveManifest(man); err != nil {
		return nil, err
	}
	return map[string]any{"group": group, "name": name, "version": man.Version, "status": man.Status, "verify": check, "reason": reason}, nil
}

func deleteRoutine(args map[string]any) (any, error) {
	group, err := checkSlug(str(args, "group"), "group")
	if err != nil {
		return nil, err
	}
	name, err := checkSlug(str(args, "name"), "routine name")
	if err != nil {
		return nil, err
	}
	reason := str(args, "reason")
	if reason == "" {
		return nil, fail("missing required argument(s): reason")
	}
	man, err := loadManifest(group, name)
	if err != nil {
		return nil, err
	}
	if err := archive(man, reason); err != nil {
		return nil, err
	}
	man.Status = statusDeleted
	man.PendingSync = true
	if err := saveManifest(man); err != nil {
		return nil, err
	}
	if err := markPending(); err != nil {
		return nil, err
	}
	return map[string]any{"group": group, "name": name, "status": statusDeleted, "reason": reason}, nil
}

func deleteGroup(group, reason string) (any, error) {
	if _, err := checkSlug(group, "group"); err != nil {
		return nil, err
	}
	if _, err := os.Stat(groupPath(group)); err != nil {
		return nil, fail("no such group: %s", group)
	}
	if err := writeJSON(tombstone(group), map[string]any{
		"group": group, "reason": reason, "deleted_at": nowISO(), "visible_until_compaction": true,
	}); err != nil {
		return nil, err
	}
	appendJSONL(filepath.Join(sub("history"), "reasons.jsonl"), map[string]any{
		"group": group, "name": "*", "reason": reason, "at": nowISO(), "action": "delete_group",
	})
	if err := markPending(); err != nil {
		return nil, err
	}
	return map[string]any{"group": group, "status": statusDeleted, "reason": reason}, nil
}
