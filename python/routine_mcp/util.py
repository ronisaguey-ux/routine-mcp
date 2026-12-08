"""Paths, atomic JSON, slugs and the small shared helpers.

Everything lives under $ROUTINE_MCP_DIR (default ~/.config/routine-mcp) so all
runtimes read and write ONE arsenal. A routine created by the Go binary is
immediately visible to the Python one, because nothing is held in memory.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
MIN_DESC_WORDS = 10
MAX_DESC_WORDS = 100


class RoutineError(Exception):
    """A refusal with a message the caller can act on."""


SCOPES = ("global", "private")


def root_dir() -> Path:
    return Path(os.environ.get("ROUTINE_MCP_DIR") or (Path.home() / ".config" / "routine-mcp"))


def agent_name() -> str:
    """Who is calling. Private routines live under agents/<this>/ and nobody else sees them."""
    raw = os.environ.get("ROUTINE_AGENT") or os.environ.get("AGENT_NAME")
    if not raw:
        raw = Path(os.environ.get("AGENT_DIR") or os.getcwd()).name
    clean = re.sub(r"[^a-z0-9_-]+", "-", str(raw).lower()).strip("-")
    clean = re.sub(r"[-_](agent|assistant|ws|workspace)$", "", clean).strip("-") or "agent"
    if not SLUG_RE.match(clean):
        clean = ("a" + clean)[:63]
    return clean


def scope_root(scope: str = "global") -> Path:
    """global = shared arsenal; private = this agent's own, invisible to the rest."""
    if scope in (None, "", "global", "shared"):
        return root_dir()
    if scope == "private":
        return root_dir() / "agents" / agent_name()
    raise RoutineError(f"scope must be 'global' or 'private': got {scope!r}")


def groups_dir(root: Path | None = None) -> Path:
    return (root or root_dir()) / "groups"


def history_dir(root: Path | None = None) -> Path:
    return (root or root_dir()) / "history"


def blobs_dir(root: Path | None = None) -> Path:
    return (root or root_dir()) / "blobs"


def jobs_dir(root: Path | None = None) -> Path:
    return (root or root_dir()) / "jobs"


def registry_path(root: Path | None = None) -> Path:
    return (root or root_dir()) / "registry.json"


def ledger_path(root: Path | None = None) -> Path:
    return (root or root_dir()) / "ledger.jsonl"


def sync_trigger() -> Path:
    return root_dir() / "sync.trigger"


def ensure_dirs(root: Path | None = None) -> None:
    base = root or root_dir()
    for d in (base, groups_dir(base), history_dir(base), blobs_dir(base), jobs_dir(base)):
        d.mkdir(parents=True, exist_ok=True)


def read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as exc:
        raise RoutineError(f"{path.name} is not valid JSON: {exc}") from exc


def write_json(path: Path, value) -> None:
    """Atomic write: a crash mid-write must never leave a half registry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def append_jsonl(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(value, sort_keys=True) + "\n")
        fh.flush()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def check_slug(value: str, what: str) -> str:
    if not isinstance(value, str) or not SLUG_RE.match(value):
        raise RoutineError(
            f"{what} must match [a-z0-9][a-z0-9_-]{{0,62}} (lowercase, digits, dash, underscore): got {value!r}"
        )
    return value


def check_description(text: str) -> str:
    """20-100 words, per the manifesto. Under 10 is a warning, over 100 is fatal."""
    if not isinstance(text, str):
        raise RoutineError("description must be a string")
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    if len(words) > MAX_DESC_WORDS:
        raise RoutineError(
            f"description is {len(words)} words; the cap is {MAX_DESC_WORDS}. "
            "Say what it does and when to use it, nothing else."
        )
    return text.strip()


def description_warning(text: str) -> str | None:
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    if len(words) < MIN_DESC_WORDS:
        return f"description is only {len(words)} words; an agent picking a tool needs ~20-100"
    return None


def check_rel_path(rel: str) -> str:
    """A routine's own file must stay inside its group directory."""
    if not isinstance(rel, str) or not rel.strip():
        raise RoutineError("file path must be a non-empty string")
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise RoutineError(f"file path must be relative and inside the group directory: {rel!r}")
    return str(p)


INTERPRETERS = {
    "bash": ["/bin/bash", "-e", "-o", "pipefail"],
    "python": ["python3"],
    "python3": ["python3"],
    "node": ["node"],
}


def check_runtime(name: str) -> list[str]:
    """Whitelist only (owner, 2026-12-02: 'for 5 yes do what u recommend').

    A manifest may name one of these three and nothing else — no absolute paths,
    no arbitrary binaries, no `sh -c` backdoor. The argv is fixed here, so a
    routine cannot smuggle a different shell onto the box.
    """
    if not isinstance(name, str) or name not in INTERPRETERS:
        raise RoutineError(
            f"runtime must be one of {', '.join(sorted(INTERPRETERS))}: got {name!r}"
        )
    return list(INTERPRETERS[name])
