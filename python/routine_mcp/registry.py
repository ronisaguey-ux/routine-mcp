"""The arsenal on disk: groups, manifests, history, and the frozen snapshot.

The one rule that shapes this file (owner, 2026-12-02): only group TITLES are
frozen into the advertised tool list, because only titles are injected into the
prompt. A title appears after a compaction and not before; a title that is
deleted keeps showing until the next compaction, and every call to it answers
"title deleted" instead of silently working. Descriptions and per-routine schemas
are NOT frozen — they are read live on every call, so they can change any time.
"""
from __future__ import annotations

import hashlib
import shutil
import sys
from pathlib import Path
from typing import Any

from . import util
from .util import RoutineError

STATUS_ACTIVE = "active"
STATUS_DRAFT = "draft"
STATUS_DELETED = "deleted"


# ── registry (the frozen snapshot) ───────────────────────────────────────────

def _root(scope: str = "global") -> Path:
    return util.scope_root(scope)


def load_registry() -> dict:
    util.ensure_dirs()
    reg = util.read_json(
        util.registry_path(),
        {"version": 1, "frozen_groups": [], "pending_sync": False, "updated_at": util.now_iso()},
    )
    if not isinstance(reg, dict):
        raise RoutineError("registry.json must contain an object")
    reg.setdefault("version", 1)
    reg.setdefault("frozen_groups", [])
    reg.setdefault("pending_sync", False)
    return reg


def save_registry(reg: dict) -> None:
    reg["updated_at"] = util.now_iso()
    util.write_json(util.registry_path(), reg)


def frozen_groups() -> list[str]:
    return list(load_registry().get("frozen_groups") or [])


def mark_pending() -> None:
    reg = load_registry()
    if not reg["pending_sync"]:
        reg["pending_sync"] = True
        save_registry(reg)


# ── groups ───────────────────────────────────────────────────────────────────

def group_path(group: str, scope: str = "global") -> Path:
    return util.groups_dir(_root(scope)) / group


def tombstone_path(group: str, scope: str = "global") -> Path:
    return group_path(group, scope) / ".deleted.json"


def is_deleted(group: str, scope: str = "global") -> bool:
    return tombstone_path(group, scope).exists()


def deleted_in_any_scope(group: str) -> bool:
    return is_deleted(group, "global") or is_deleted(group, "private")


def live_groups(scope: str = "global") -> list[str]:
    """Groups that exist on disk and have not been deleted (superset of frozen)."""
    gd = util.groups_dir(_root(scope))
    if not gd.exists():
        return []
    out = []
    for p in sorted(gd.iterdir()):
        if p.is_dir() and any(p.glob("*.json")) and not (p / ".deleted.json").exists():
            out.append(p.name)
    return out


def deleted_groups(scope: str = "global") -> list[str]:
    gd = util.groups_dir(_root(scope))
    if not gd.exists():
        return []
    return [p.name for p in sorted(gd.iterdir()) if p.is_dir() and (p / ".deleted.json").exists()]


def all_titles_on_disk(scope: str = "global") -> list[str]:
    return sorted(set(live_groups(scope)) | set(deleted_groups(scope)))


def scopes_with_group(group: str) -> list[str]:
    """Which scopes actually hold this group — private first so it shadows global."""
    return [s for s in ("private", "global") if group_path(group, s).is_dir()]


def extra_titles() -> list[dict]:
    """Titles that exist but are NOT in the frozen snapshot yet (pre-compaction)."""
    frozen = set(frozen_groups())
    out = []
    for scope in ("private", "global"):
        for group in all_titles_on_disk(scope):
            if scope == "global" and group in frozen:
                continue
            out.append(
                {
                    "group": group,
                    "scope": scope,
                    "deleted": is_deleted(group, scope),
                    "routines": len(list_routines(group, include_deleted=False, scope=scope)),
                }
            )
    return out


# ── routines ─────────────────────────────────────────────────────────────────

def manifest_path(group: str, name: str, scope: str = "global") -> Path:
    return group_path(group, scope) / f"{name}.json"


def list_routines(group: str, include_deleted: bool = False, scope: str = "global") -> list[dict]:
    d = group_path(group, scope)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.json")):
        if p.name.startswith("."):
            continue
        man = util.read_json(p, None)
        if not isinstance(man, dict):
            continue
        if not include_deleted and man.get("status") == STATUS_DELETED:
            continue
        out.append(man)
    return out


def load_manifest(group: str, name: str, scope: str = "auto") -> dict:
    """Look up a routine: private first (it shadows global), then the shared arsenal."""
    if scope == "auto":
        order = ["private", "global"]
    elif scope == "both":
        order = ["private", "global"]
    else:
        order = [scope]
    for s in order:
        # A tombstoned routine must not shadow the other scope: deleting a private
        # copy has to fall through to the shared one, or a dead private routine
        # keeps answering (or refusing) forever.
        if is_deleted(group, s):
            continue
        man = util.read_json(manifest_path(group, name, s), None)
        if isinstance(man, dict):
            man.setdefault("scope", s)
            return man
    raise RoutineError(f"no such routine: {group}/{name} (scope: {scope})")


def save_manifest(man: dict) -> None:
    man["updated_at"] = util.now_iso()
    man.setdefault("scope", "global")
    util.write_json(manifest_path(man["group"], man["name"], man["scope"]), man)


def write_ledger(row: dict, scope: str = "global") -> None:
    row.setdefault("agent", util.agent_name())
    row.setdefault("scope", scope)
    util.append_jsonl(util.ledger_path(_root(scope)), row)


def log_event(event: str, group: str, name: str, scope: str = "global", **fields: Any) -> None:
    """One row per interaction with the arsenal: register, update, delete, run, verify.

    Executions used to be the only thing in the ledger, which made "who changed this routine
    and why" unanswerable from the audit. Every mutation now writes the same shape, so a
    single grep answers both questions. Never let a logging failure fail the mutation it
    describes: the change already happened.
    """
    try:
        row: dict = {"ts": util.now_iso(), "event": event, "group": group, "name": name}
        row.update({k: v for k, v in fields.items() if v is not None})
        write_ledger(row, scope)
    except Exception:  # noqa: BLE001 - telemetry must never break the caller
        pass


def archive(man: dict, reason: str) -> Path:
    """Every update keeps the previous version: a working tool is never overwritten silently."""
    scope = man.get("scope", "global")
    util.ensure_dirs(_root(scope))
    dest = util.history_dir(_root(scope)) / f"{man['group']}__{man['name']}.v{man.get('version', 1)}.{util.now_iso().replace(':', '')}.bak"
    src = group_path(man["group"], scope)
    if src.is_dir():
        shutil.copytree(src, dest, dirs_exist_ok=True)
    util.append_jsonl(
        util.history_dir(_root(scope)) / "reasons.jsonl",
        {"group": man["group"], "name": man["name"], "version": man.get("version", 1), "reason": reason,
         "at": util.now_iso(), "scope": scope, "agent": util.agent_name()},
    )
    return dest


def _check_stdlib_shadow(rel: str) -> None:
    """Refuse a python script whose name would shadow a stdlib module.

    The interpreter puts the script's own directory first on sys.path, so a
    routine shipped as json.py makes `import json` load the routine itself and
    every run dies with "partially initialized module". One owner lost an hour
    to exactly that (2026-12-08), so it is a write-time error, not a lesson.
    """
    if not rel.endswith(".py"):
        return
    stem = Path(rel).stem
    if stem in sys.stdlib_module_names or stem in {"__init__", "__main__"}:
        raise RoutineError(
            f"{rel}: a routine script must not be named after a stdlib module "
            f"({stem!r}) — the script directory is first on sys.path and the "
            "import inside it would load the script instead"
        )


def _parse_mode(raw: Any, target: Path) -> int:
    """File modes arrive as 0o755, 493, "755", "0755" or "0o755" — all mean the same thing.

    `int("755")` is 755 decimal, i.e. 0o1363, which made an entrypoint non-readable
    ("/bin/bash: run.sh: Permission denied") and left the routine stuck in draft. Octal
    strings are the natural way to write a mode, so they must work.
    """
    if raw is None or raw == "":
        return 0o755
    try:
        if isinstance(raw, int):
            # A bare 755 is a decimal literal nobody means; treat 3-4 digit ints as octal.
            return int(str(raw), 8) if 0 <= raw <= 0o7777 and raw >= 100 else raw
        text = str(raw).strip().lower()
        if text.startswith("0o"):
            text = text[2:]
        return int(text, 8)
    except (TypeError, ValueError):
        raise RoutineError(f"{target.name}: mode {raw!r} is not a file mode (use 0o755 or \"755\")")


def write_files(group: str, files: list[dict], entrypoint: str, scope: str = "global") -> list[dict]:
    """Write a routine's scripts under its group directory and return their digests."""
    if not isinstance(files, list) or not files:
        raise RoutineError("files must be a non-empty list of {path, content, mode?}")
    base = group_path(group, scope).resolve()
    written = []
    seen = set()
    for spec in files:
        if not isinstance(spec, dict):
            raise RoutineError("each file must be an object {path, content, mode?}")
        rel = util.check_rel_path(spec.get("path"))
        _check_stdlib_shadow(rel)
        if rel in seen:
            raise RoutineError(f"duplicate file path in one routine: {rel}")
        seen.add(rel)
        content = spec.get("content")
        if not isinstance(content, str):
            raise RoutineError(f"{rel}: content must be a string")
        target = (base / rel).resolve()
        if base not in target.parents and target != base:
            raise RoutineError(f"{rel}: resolves outside the group directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        mode = _parse_mode(spec.get("mode"), target)
        target.chmod(mode)
        written.append({"path": rel, "sha256": hashlib.sha256(content.encode()).hexdigest(), "bytes": len(content.encode())})
    if entrypoint not in seen:
        raise RoutineError(f"entrypoint {entrypoint!r} is not one of the files listed")
    return written


def delete_group(group: str, reason: str, scope: str = "global") -> dict:
    """A deleted title keeps being advertised until compaction, and answers 'title deleted'."""
    util.check_slug(group, "group")
    if not group_path(group, scope).is_dir():
        raise RoutineError(f"no such group: {group} (scope: {scope})")
    util.write_json(
        tombstone_path(group, scope),
        {"group": group, "reason": reason, "deleted_at": util.now_iso(), "visible_until_compaction": True,
         "scope": scope},
    )
    util.append_jsonl(util.history_dir(_root(scope)) / "reasons.jsonl",
                      {"group": group, "name": "*", "reason": reason, "at": util.now_iso(),
                       "action": "delete_group", "scope": scope, "agent": util.agent_name()})
    if scope == "global":
        mark_pending()
    log_event("delete_group", group, "*", scope, reason=reason)
    return {"group": group, "scope": scope, "status": STATUS_DELETED, "reason": reason}


# ── sync (the only place a title becomes visible) ────────────────────────────

def sync(force: bool = False) -> dict:
    """Unfreeze: adopt every group on disk as an advertised title.

    Called by the CLI, by the compaction-window watcher, or by a caller holding
    sync.trigger. Idempotent: a second call in the same window changes nothing.
    """
    util.ensure_dirs()
    reg = load_registry()
    before = list(reg.get("frozen_groups") or [])
    now = live_groups()
    if before == now and not reg.get("pending_sync") and not force:
        return {"changed": False, "frozen_groups": before, "reason": "already in sync"}
    reg["frozen_groups"] = now
    reg["pending_sync"] = False
    reg["last_sync_at"] = util.now_iso()
    save_registry(reg)
    try:
        util.sync_trigger().unlink()
    except FileNotFoundError:
        pass
    return {
        "changed": before != now,
        "added": sorted(set(now) - set(before)),
        "removed": sorted(set(before) - set(now)),
        "frozen_groups": now,
        "last_sync_at": reg["last_sync_at"],
    }


def _ledger_paths() -> list[Path]:
    """Global ledger plus every agent's private ledger: the audit reads all of them."""
    out = [util.ledger_path()]
    agents = util.root_dir() / "agents"
    if agents.is_dir():
        out += sorted(agents.glob("*/ledger.jsonl"))
    return out


def stats() -> dict:
    calls = 0
    failures = 0
    per_routine: dict[str, dict] = {}
    per_agent: dict[str, dict] = {}
    events: dict[str, int] = {}
    for path in _ledger_paths():
        if not path.exists():
            continue
        import json

        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # The ledger carries mutations as well as executions. Only executions are
                # calls: counting a register as a call inflates the failure rate and puts
                # routines with zero runtime at the top of "slowest".
                event = str(row.get("event") or "run")
                key = f"{row.get('group')}__{row.get('name')}"
                if event != "run":
                    events[event] = events.get(event, 0) + 1
                    entry = per_routine.setdefault(key, {"calls": 0, "failures": 0, "total_ms": 0, "max_ms": 0})
                    entry[event] = int(entry.get(event) or 0) + 1
                    continue
                calls += 1
                failed = bool(row.get("exit_code"))
                failures += 1 if failed else 0
                entry = per_routine.setdefault(key, {"calls": 0, "failures": 0, "total_ms": 0, "max_ms": 0})
                entry["calls"] += 1
                entry["failures"] += 1 if failed else 0
                ms = int(row.get("duration_ms") or 0)
                entry["total_ms"] += ms
                entry["max_ms"] = max(entry["max_ms"], ms)
                agent = str(row.get("agent") or "shared")
                a = per_agent.setdefault(agent, {"calls": 0, "failures": 0, "last": ""})
                a["calls"] += 1
                a["failures"] += 1 if failed else 0
                a["last"] = max(a["last"], str(row.get("ts") or ""))
    slowest = sorted(
        ({"routine": k, "avg_ms": v["total_ms"] // max(1, v["calls"]), "max_ms": v["max_ms"], "calls": v["calls"]} for k, v in per_routine.items()),
        key=lambda r: r["avg_ms"],
        reverse=True,
    )[:10]
    return {
        "calls": calls,
        "events": events,
        "failures": failures,
        "failure_rate": round(failures / calls, 4) if calls else 0.0,
        "slowest": slowest,
        "routines": per_routine,
        "agents": per_agent,
        "groups": {g: len(list_routines(g)) for g in live_groups()},
        "private_groups": {f"{util.agent_name()}/{g}": len(list_routines(g, scope="private")) for g in live_groups("private")},
    }
