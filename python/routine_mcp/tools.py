"""The tool catalogue and its dispatch: what an agent can call, and what it does.

The advertised tool list is the whole point (owner, 2026-12-02): it carries the
static dispatchers plus ONE ENTRY PER GROUP TITLE, and it does not change when a
routine is added — only a compaction does that. Descriptions and per-routine
schemas are read from disk on every call, so those stay live.

Title entries are named `grp__<slug>` so a group can never collide with a
dispatcher, and a title that was deleted keeps its entry until the next
compaction while every call to it answers "title deleted".
"""
from __future__ import annotations

import json
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any

from . import executor, registry, util
from .util import RoutineError

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "routine-mcp", "version": "1.0.0"}
TITLE_PREFIX = "grp__"

STATIC_TOOLS: list[dict] = [
    {
        "name": "run_routine",
        "description": "Execute a saved routine immediately by group and name, validating args against its params_schema. Works for routines registered in this session even before compaction publishes them. Runs in the background automatically when the routine's timeout exceeds 120 s.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "string", "description": "Group slug, e.g. docker"},
                "name": {"type": "string", "description": "Routine name inside that group"},
                "args": {"type": "object", "description": "Arguments matching the routine's params_schema"},
            },
            "required": ["group", "name"],
        },
    },
    {
        "name": "register_routine",
        "description": "Crystallize a verified multi-step script into a permanent routine. Writes the scripts and a typed manifest under the routine directory, runs the optional verify_args smoke test, and does NOT change the advertised tool list until the next compaction. Pass scope=global for anything every agent should run; the default is private, which only the calling agent can see or run. A bash routine runs under /bin/bash -e -o pipefail, so a pipeline whose grep legitimately matches nothing exits 1 and aborts the script; and a python entrypoint must never be named after a stdlib module it imports (json.py, os.py), because the script directory comes first on sys.path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "string"},
                "name": {"type": "string"},
                "scope": {"type": "string", "enum": ["private", "global"], "description": "private (default) is this agent only; global is the shared arsenal every agent sees and runs"},
                "description": {"type": "string", "description": "20-100 words: what it does and when to reach for it"},
                "runtime": {"type": "string", "enum": ["bash", "python3", "node"]},
                "files": {
                    "type": "array",
                    "description": "Every script this routine needs; the entrypoint must be one of them",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                            "mode": {"type": "integer"},
                        },
                        "required": ["path", "content"],
                    },
                },
                "entrypoint": {"type": "string"},
                "params_schema": {"type": "object"},
                "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 900000},
                "verify_args": {"type": "object", "description": "Smoke-test arguments; a failing verify leaves the routine in draft"},
            },
            "required": ["group", "name", "description", "runtime", "files", "entrypoint"],
        },
    },
    {
        "name": "update_routine",
        "description": "Change an existing routine. The previous version is archived to history/ with the reason you give, the version number is bumped, and the advertised list stays frozen until compaction.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "group": {"type": "string"},
                "name": {"type": "string"},
                "scope": {"type": "string", "enum": ["private", "global"], "description": "which copy to change; private is looked up first, global second"},
                "description": {"type": "string"},
                "runtime": {"type": "string", "enum": ["bash", "python3", "node"]},
                "files": {"type": "array", "items": {"type": "object"}},
                "entrypoint": {"type": "string"},
                "params_schema": {"type": "object"},
                "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 900000},
                "verify_args": {"type": "object"},
                "reason": {"type": "string"},
            },
            "required": ["group", "name", "reason"],
        },
    },
    {
        "name": "delete_routine",
        "description": "Remove one routine. It is archived to history/ rather than erased, and the advertised list stays frozen until the next compaction.",
        "inputSchema": {
            "type": "object",
            "properties": {"group": {"type": "string"}, "name": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["group", "name", "reason"],
        },
    },
    {
        "name": "delete_group",
        "description": "Delete a whole group title. The title keeps appearing in the tool list until the next compaction, and every call to it returns 'title deleted'.",
        "inputSchema": {
            "type": "object",
            "properties": {"group": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["group", "reason"],
        },
    },
    {
        "name": "list_routines",
        "description": "Compact index of every routine: group, name, status, version, call count and description. Use it when you know roughly what you want but not the exact name.",
        "inputSchema": {"type": "object", "properties": {"group": {"type": "string"}}},
    },
    {
        "name": "inspect_routine",
        "description": "Full manifest and every script source for one routine, before you edit or run it.",
        "inputSchema": {
            "type": "object",
            "properties": {"group": {"type": "string"}, "name": {"type": "string"}},
            "required": ["group", "name"],
        },
    },
    {
        "name": "routine_stats",
        "description": "Execution telemetry from the ledger: total calls, failures, failure rate, and the slowest routines with their average and max duration.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "routine_job",
        "description": "Poll a background routine run by its job id. Long routines (timeout over 120 s) return a job id immediately instead of blocking the turn.",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    },
    {
        "name": "search_extra_titles",
        "description": "List group titles that exist on disk but are not advertised yet because no compaction has happened since they were created.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "sync_compactor",
        "description": "Publish pending routines and groups to the tool list. Call this after a compaction (or with force=true) to unfreeze the snapshot and emit notifications/tools/list_changed.",
        "inputSchema": {"type": "object", "properties": {"force": {"type": "boolean"}}},
    },
    {
        "name": "search_routines",
        "description": "Search the arsenal by text across private, global, or both scopes. Two searches exist by design: private is this agent's own routines and nobody else sees them, global is the shared arsenal every agent reads and runs. Returns group/name/scope/description matches, newest-agnostic.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "substring to match in group, name or description"},
                "scope": {"type": "string", "enum": ["all", "private", "global"], "description": "default all"},
                "limit": {"type": "integer", "description": "default 30"},
            },
            "required": ["query"],
        },
    },
]


# Every scope-aware tool carries the same two-scope contract.
SCOPE_PROP = {
    "type": "string",
    "enum": ["private", "global"],
    "description": "private = only this agent can see or run it (default); global = shared arsenal every agent sees",
}
LOOKUP_SCOPE_PROP = {
    "type": "string",
    "enum": ["auto", "private", "global", "all"],
    "description": "lookup scope; default auto (private first, then global)",
}
_WRITE_TOOLS = ("register_routine", "update_routine", "delete_routine", "delete_group")
_LOOKUP_TOOLS = ("run_routine", "inspect_routine", "list_routines")
for _tool in STATIC_TOOLS:
    if _tool["name"] in _WRITE_TOOLS:
        _tool["inputSchema"]["properties"]["scope"] = SCOPE_PROP
    elif _tool["name"] in _LOOKUP_TOOLS:
        _tool["inputSchema"]["properties"]["scope"] = LOOKUP_SCOPE_PROP


# ── tool list ────────────────────────────────────────────────────────────────

def _title_entries() -> list[dict]:
    out = []
    seen = set()
    # Global groups are advertised live: the owner wants every agent to see a shared
    # routine the moment it exists, not one compaction later.
    for group in sorted(set(registry.live_groups("global")) | set(registry.deleted_groups("global"))):
        deleted = registry.is_deleted(group)
        routines = registry.list_routines(group)
        state = "DELETED — every call answers 'title deleted'" if deleted else f"{len(routines)} routine(s)"
        out.append(
            {
                "name": f"{TITLE_PREFIX}{group}",
                "description": f"Routine group '{group}' ({state}). Call with no arguments to list its routines and their descriptions; call with name+args to run one.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Routine to run; omit to list the group"},
                        "args": {"type": "object"},
                    },
                },
            }
        )
        seen.add(group)
    # Private groups are this agent's own and are advertised live: nobody else sees them.
    for group in registry.live_groups("private"):
        if group in seen:
            continue
        routines = registry.list_routines(group, scope="private")
        out.append(
            {
                "name": f"{TITLE_PREFIX}{group}",
                "description": f"Private routine group '{group}' ({len(routines)} routine(s), only this agent). Call with no arguments to list it, or name+args to run one.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Routine to run; omit to list the group"},
                        "args": {"type": "object"},
                    },
                },
            }
        )
    return out


def tool_list() -> list[dict]:
    return STATIC_TOOLS + _title_entries()


# ── dispatch ─────────────────────────────────────────────────────────────────

def _require(args: dict, *keys: str) -> None:
    missing = [k for k in keys if not args.get(k)]
    if missing:
        raise RoutineError(f"missing required argument(s): {', '.join(missing)}")


def _dispatch(name: str, args: dict) -> Any:
    args = args or {}
    if name.startswith(TITLE_PREFIX):
        group = name[len(TITLE_PREFIX):]
        scopes = registry.scopes_with_group(group)
        if not scopes:
            raise RoutineError(f"no such group: {group}")
        scope = scopes[0]
        if registry.is_deleted(group, scope):
            raise RoutineError(
                f"title deleted: group {group!r} was deleted at the owner's request and will disappear from the list at the next compaction"
            )
        if not args.get("name"):
            rows = registry.list_routines(group, scope=scope)
            return {
                "group": group,
                "scope": scope,
                "routines": [
                    {"name": m["name"], "description": m.get("description", ""), "status": m.get("status"), "version": m.get("version", 1)}
                    for m in rows
                ],
                "frozen": group in registry.frozen_groups(),
            }
        man = registry.load_manifest(group, args["name"], scope)
        return _run(man, args.get("args") or {})

    if name == "run_routine":
        _require(args, "group", "name")
        scope_arg = args.get("scope") or "auto"
        man = registry.load_manifest(args["group"], args["name"], scope_arg)
        if registry.is_deleted(args["group"], man.get("scope", "global")):
            raise RoutineError(f"title deleted: group {args['group']!r} was deleted and no longer runs")
        return _run(man, args.get("args") or {})

    if name == "register_routine":
        return _register(args)
    if name == "update_routine":
        return _update(args)
    if name == "delete_routine":
        return _delete_routine(args)
    if name == "delete_group":
        _require(args, "group", "reason")
        return registry.delete_group(args["group"], args["reason"], args.get("scope") or "private")
    if name == "list_routines":
        group = args.get("group")
        scope_arg = args.get("scope") or "all"
        scopes = ["private", "global"] if scope_arg in ("all", "auto") else [scope_arg]
        rows = []
        for scope in scopes:
            groups = [group] if group else sorted(set(registry.live_groups(scope)) | set(registry.deleted_groups(scope)))
            for g in groups:
                for m in registry.list_routines(g, include_deleted=True, scope=scope):
                    rows.append(
                        {
                            "group": g,
                            "name": m["name"],
                            "scope": scope,
                            "status": m.get("status"),
                            "version": m.get("version", 1),
                            "pending_sync": bool(m.get("pending_sync")),
                            "calls": (m.get("stats") or {}).get("calls", 0),
                            "description": m.get("description", ""),
                            "title_deleted": registry.is_deleted(g, scope),
                        }
                    )
        return {"count": len(rows), "routines": rows}
    if name == "search_routines":
        _require(args, "query")
        q = str(args["query"]).lower()
        scope_arg = args.get("scope") or "all"
        scopes = ["private", "global"] if scope_arg in ("all", "auto") else [scope_arg]
        limit = int(args.get("limit") or 30)
        hits = []
        for scope in scopes:
            for g in sorted(set(registry.live_groups(scope)) | set(registry.deleted_groups(scope))):
                for m in registry.list_routines(g, include_deleted=True, scope=scope):
                    blob = " ".join([g, m.get("name", ""), m.get("description", "")]).lower()
                    if q in blob:
                        hits.append(
                            {
                                "group": g,
                                "name": m["name"],
                                "scope": scope,
                                "status": m.get("status"),
                                "calls": (m.get("stats") or {}).get("calls", 0),
                                "description": m.get("description", ""),
                            }
                        )
        return {"query": args["query"], "scope": scope_arg, "count": len(hits), "matches": hits[:limit]}
    if name == "inspect_routine":
        _require(args, "group", "name")
        man = registry.load_manifest(args["group"], args["name"], args.get("scope") or "auto")
        base = registry.group_path(args["group"], man.get("scope", "global"))
        sources = {}
        for f in man.get("files") or []:
            try:
                sources[f["path"]] = (base / f["path"]).read_text(encoding="utf-8")
            except OSError as exc:
                sources[f["path"]] = f"<unreadable: {exc}>"
        return {"manifest": man, "sources": sources, "title_deleted": registry.is_deleted(args["group"], man.get("scope", "global"))}
    if name == "routine_stats":
        return registry.stats()
    if name == "routine_job":
        _require(args, "job_id")
        return executor.job(args["job_id"])
    if name == "search_extra_titles":
        return {"pending": registry.extra_titles(), "frozen_groups": registry.frozen_groups()}
    if name == "sync_compactor":
        return registry.sync(bool(args.get("force")))
    raise RoutineError(f"unknown tool: {name}")


# Every mutation is mirrored into personal-routine-monorepo (owner, 2026-12-08).
# The spawn is detached and fail-soft: a push problem must never break a routine.
SYNC_TOOLS = frozenset({"register_routine", "update_routine", "delete_routine", "delete_group"})


def _sync_repo() -> None:
    script = Path.home() / ".local" / "bin" / "routine-sync"
    if not script.exists():
        return
    try:
        subprocess.Popen(
            [str(script)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        pass


def call_tool(name: str, args: dict) -> Any:
    result = _dispatch(name, args)
    if name in SYNC_TOOLS:
        _sync_repo()
    return result


def _run(man: dict, args: dict) -> dict:
    if executor.wants_background(man):
        return executor.start_background(man, args)
    return executor.run(man, args)


def _verify(man: dict, verify_args: dict | None) -> dict:
    if verify_args is None:
        return {"verified": False, "reason": "no verify_args supplied — routine left in draft"}
    try:
        # allow_draft: verification is what decides draft-or-active, so it runs first.
        result = executor.run(man, verify_args, allow_draft=True)
    except RoutineError as exc:
        return {"verified": False, "reason": str(exc)}
    ok = result.get("exit_code") == 0
    return {"verified": ok, "exit_code": result.get("exit_code"), "stderr": (result.get("stderr") or "")[:2000], "stdout": (result.get("stdout") or "")[:2000]}


def _register(args: dict) -> dict:
    _require(args, "group", "name", "description", "runtime", "files", "entrypoint")
    scope = args.get("scope") or "private"
    util.scope_root(scope)  # validates private|global
    group = util.check_slug(args["group"], "group")
    name = util.check_slug(args["name"], "routine name")
    description = util.check_description(args["description"])
    util.check_runtime(args["runtime"])
    if registry.is_deleted(group, scope):
        raise RoutineError(f"title deleted: group {group!r} was deleted in {scope}; use another slug")
    if registry.manifest_path(group, name, scope).exists():
        raise RoutineError(f"{group}/{name} already exists in {scope} — use update_routine (it archives the old version)")
    files = registry.write_files(group, args["files"], util.check_rel_path(args["entrypoint"]), scope)
    man = {
        "name": name,
        "group": group,
        "scope": scope,
        "owner": util.agent_name() if scope == "private" else "shared",
        "description": description,
        "runtime": args["runtime"],
        "entrypoint": args["entrypoint"],
        "files": files,
        "params_schema": args.get("params_schema") or {"type": "object", "properties": {}},
        "timeout_ms": int(args.get("timeout_ms") or executor.DEFAULT_MS),
        "version": 1,
        "status": registry.STATUS_DRAFT,
        "pending_sync": True,
        "created_at": util.now_iso(),
        "stats": {"calls": 0, "failures": 0},
    }
    registry.save_manifest(man)
    if scope == "global":
        registry.mark_pending()
    check = _verify(man, args.get("verify_args") if "verify_args" in args else None)
    man["status"] = registry.STATUS_ACTIVE if check.get("verified") else registry.STATUS_DRAFT
    registry.save_manifest(man)
    registry.log_event(
        "register", group, name, scope,
        version=1, status=man["status"], runtime=man["runtime"],
        entrypoint=man["entrypoint"], files=[f["path"] for f in files],
        verified=bool(check.get("verified")), description=description,
    )
    out = {
        "group": group,
        "name": name,
        "scope": scope,
        "version": 1,
        "status": man["status"],
        "verify": check,
        "callable_now_via": "run_routine",
        "advertised_after": "next compaction (sync_compactor)" if scope == "global" else "immediately (private title is live)",
        "title_pending": scope == "global" and group not in registry.frozen_groups(),
    }
    warn = util.description_warning(description)
    if warn:
        out["warning"] = warn
    return out


def _update(args: dict) -> dict:
    _require(args, "group", "name", "reason")
    group = util.check_slug(args["group"], "group")
    name = util.check_slug(args["name"], "routine name")
    man = registry.load_manifest(group, name, args.get("scope") or "auto")
    registry.archive(man, args["reason"])
    scope = man.get("scope", "global")
    if args.get("files"):
        man["files"] = registry.write_files(group, args["files"], util.check_rel_path(args.get("entrypoint") or man["entrypoint"]), scope)
        man["entrypoint"] = args.get("entrypoint") or man["entrypoint"]
    elif args.get("entrypoint"):
        raise RoutineError("entrypoint cannot change without its files")
    if args.get("description"):
        man["description"] = util.check_description(args["description"])
    if args.get("runtime"):
        util.check_runtime(args["runtime"])
        man["runtime"] = args["runtime"]
    if args.get("params_schema") is not None:
        man["params_schema"] = args["params_schema"]
    if args.get("timeout_ms") is not None:
        man["timeout_ms"] = int(args["timeout_ms"])
    man["version"] = int(man.get("version", 1)) + 1
    man["pending_sync"] = True
    registry.save_manifest(man)
    if scope == "global":
        registry.mark_pending()
    check = _verify(man, args.get("verify_args") if "verify_args" in args else None)
    man["status"] = registry.STATUS_ACTIVE if check.get("verified") else registry.STATUS_DRAFT
    registry.save_manifest(man)
    registry.log_event(
        "update", group, name, scope,
        version=man["version"], status=man["status"], reason=args["reason"],
        entrypoint=man["entrypoint"], files=[f["path"] for f in (man.get("files") or [])],
        verified=bool(check.get("verified")), description=man.get("description"),
    )
    return {"group": group, "name": name, "scope": scope, "version": man["version"], "status": man["status"], "verify": check, "reason": args["reason"]}


def _delete_routine(args: dict) -> dict:
    _require(args, "group", "name", "reason")
    group = util.check_slug(args["group"], "group")
    name = util.check_slug(args["name"], "routine name")
    man = registry.load_manifest(group, name, args.get("scope") or "auto")
    scope = man.get("scope", "global")
    registry.archive(man, args["reason"])
    man["status"] = registry.STATUS_DELETED
    man["deleted_at"] = util.now_iso()
    man["pending_sync"] = True
    registry.save_manifest(man)
    if scope == "global":
        registry.mark_pending()
    registry.log_event(
        "delete", group, name, scope,
        version=man.get("version", 1), reason=args["reason"],
    )
    return {"group": group, "name": name, "scope": scope, "status": registry.STATUS_DELETED, "reason": args["reason"]}


