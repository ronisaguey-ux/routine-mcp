"""Running a routine: argv, env, timeout, output compression, background jobs.

Three owner rules live here (2026-12-02):
  * args never touch a shell string — they ride in as ROUTINE_PARAM_* env vars
    and as JSON on stdin, with a fixed argv from the runtime whitelist;
  * a timeout is per-routine, caller-set, and anything over 120 s runs as a
    BACKGROUND job so the tool call returns a handle instead of blocking a turn;
  * stdout is compressed head+tail with the full text on disk, stderr is never
    truncated when the script failed, and a failed side-effectful script is never
    retried automatically.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import registry, util
from .util import RoutineError

FOREGROUND_MAX_MS = 120_000
HARD_MAX_MS = 900_000
DEFAULT_MS = 120_000
HEAD_BYTES = 8 * 1024
TAIL_BYTES = 8 * 1024


def _env_for(group: str, name: str, args: dict) -> dict:
    env = dict(os.environ)
    for key, value in args.items():
        k = "ROUTINE_PARAM_" + "".join(c if c.isalnum() else "_" for c in str(key)).upper()
        env[k] = value if isinstance(value, str) else json.dumps(value)
    env["ROUTINE_GROUP"] = group
    env["ROUTINE_NAME"] = name
    return env


def _compress(text: str, group: str, name: str, scope: str = "global") -> tuple[str, str | None]:
    raw = text.encode("utf-8", "replace")
    if len(raw) <= HEAD_BYTES + TAIL_BYTES:
        return text, None
    util.blobs_dir(util.scope_root(scope)).mkdir(parents=True, exist_ok=True)
    blob = util.blobs_dir(util.scope_root(scope)) / f"{time.strftime('%Y%m%dT%H%M%S')}-{group}__{name}.log"
    blob.write_bytes(raw)
    head = raw[:HEAD_BYTES].decode("utf-8", "replace")
    tail = raw[-TAIL_BYTES:].decode("utf-8", "replace")
    omitted = len(raw) - HEAD_BYTES - TAIL_BYTES
    return f"{head}\n\n... [{omitted} bytes omitted — full output at {blob}] ...\n\n{tail}", str(blob)


def _scope(man: dict) -> str:
    return man.get("scope") or "global"


def _argv(man: dict) -> list[str]:
    return util.check_runtime(man.get("runtime")) + [str(registry.group_path(man["group"], _scope(man)) / man["entrypoint"])]


def _prepare(man: dict, args: dict, allow_draft: bool = False) -> tuple[list[str], dict, str]:
    from . import schema

    validated = schema.validate(args if isinstance(args, dict) else {}, man.get("params_schema") or {})
    # A verification run is the thing that decides draft-or-active, so it must be
    # allowed to run while the routine is still a draft. Everything else is refused.
    if man.get("status") == registry.STATUS_DRAFT and not allow_draft:
        raise RoutineError(
            f"{man['group']}/{man['name']} is a draft: its verification run failed, so it is refused until you fix it"
        )
    if registry.is_deleted(man["group"], _scope(man)):
        raise RoutineError(f"title deleted: group {man['group']!r} was deleted and no longer runs")
    return _argv(man), _env_for(man["group"], man["name"], validated), json.dumps(validated)


def _finish(group: str, name: str, started: float, code: int, out: str, err: str, stdout_blob, timed_out: bool,
            scope: str = "global") -> dict:
    duration = int((time.time() - started) * 1000)
    result = {
        "group": group,
        "name": name,
        "scope": scope,
        "exit_code": code,
        "duration_ms": duration,
        "timed_out": timed_out,
        "stdout": out,
        "stderr": err,
        "stdout_blob": stdout_blob,
    }
    registry.write_ledger(
        {
            "ts": util.now_iso(),
            "event": "run",
            "group": group,
            "name": name,
            "exit_code": code,
            "duration_ms": duration,
            "timed_out": timed_out,
            "stderr_bytes": len(err.encode()),
        },
        scope,
    )
    return result


def run(man: dict, args: dict, allow_draft: bool = False) -> dict:
    """Foreground run. Never retries."""
    argv, env, stdin_json = _prepare(man, args, allow_draft=allow_draft)
    timeout = int(man.get("timeout_ms") or DEFAULT_MS)
    timeout = max(1, min(timeout, HARD_MAX_MS))
    started = time.time()
    try:
        proc = subprocess.run(
            argv,
            input=stdin_json,
            text=True,
            capture_output=True,
            timeout=timeout / 1000,
            env=env,
            cwd=str(registry.group_path(man["group"], _scope(man))),
        )
    except subprocess.TimeoutExpired as exc:
        out, blob = _compress(exc.stdout or "", man["group"], man["name"], _scope(man))
        err = exc.stderr or f"killed after {timeout} ms"
        return _finish(man["group"], man["name"], started, 124, out, err, blob, True, _scope(man))
    except FileNotFoundError as exc:
        raise RoutineError(f"interpreter not found: {exc}") from exc
    out, blob = _compress(proc.stdout or "", man["group"], man["name"], _scope(man))
    # stderr is NEVER truncated on failure: it is the only place the reason lives.
    err = proc.stderr or ""
    return _finish(man["group"], man["name"], started, proc.returncode, out, err, blob, False, _scope(man))


def wants_background(man: dict) -> bool:
    return int(man.get("timeout_ms") or DEFAULT_MS) > FOREGROUND_MAX_MS


def start_background(man: dict, args: dict) -> dict:
    """Spawn, detach, return a handle immediately (owner: anything over 120 s)."""
    argv, env, stdin_json = _prepare(man, args)
    job_id = f"job_{uuid.uuid4().hex[:12]}"
    job_root = util.jobs_dir(util.scope_root(_scope(man)))
    job_root.mkdir(parents=True, exist_ok=True)
    state_path = job_root / f"{job_id}.json"
    out_path = job_root / f"{job_id}.out"
    err_path = job_root / f"{job_id}.err"
    timeout = max(1, min(int(man.get("timeout_ms") or DEFAULT_MS), HARD_MAX_MS))
    util.write_json(
        state_path,
        {
            "job_id": job_id,
            "group": man["group"],
            "name": man["name"],
            "status": "running",
            "started_at": util.now_iso(),
            "timeout_ms": timeout,
            "argv": argv,
        },
    )

    def worker() -> None:
        started = time.time()
        try:
            with open(out_path, "w", encoding="utf-8") as fo, open(err_path, "w", encoding="utf-8") as fe:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=fo,
                    stderr=fe,
                    text=True,
                    env=env,
                    cwd=str(registry.group_path(man["group"], _scope(man))),
                    start_new_session=True,
                )
                try:
                    proc.communicate(input=stdin_json, timeout=timeout / 1000)
                    code, timed_out = proc.returncode, False
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                    code, timed_out = 124, True
            out, blob = _compress(out_path.read_text(encoding="utf-8", errors="replace"), man["group"], man["name"], _scope(man))
            err = err_path.read_text(encoding="utf-8", errors="replace")
            result = _finish(man["group"], man["name"], started, code, out, err, blob, timed_out, _scope(man))
            state = util.read_json(state_path, {})
            state.update({"status": "done" if code == 0 else "failed", "result": result})
            try:
                out_path.unlink()
                err_path.unlink()
            except OSError:
                pass
            util.write_json(state_path, state)
        except BaseException as exc:  # a worker must never die silently
            state = util.read_json(state_path, {})
            state.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            util.write_json(state_path, state)

    threading.Thread(target=worker, daemon=True, name=f"routine-{job_id}").start()
    return {"job_id": job_id, "status": "running", "timeout_ms": timeout, "poll_with": "routine_job", "state_file": str(state_path)}


def job(job_id: str, scope: str = "auto") -> dict:
    if not isinstance(job_id, str) or not job_id.startswith("job_"):
        raise RoutineError("job_id must look like job_<12 hex>")
    order = ["private", "global"] if scope in ("auto", None, "") else [scope]
    state = None
    for s in order:
        state = util.read_json(util.jobs_dir(util.scope_root(s)) / f"{job_id}.json", None)
        if state is not None:
            break
    if state is None:
        raise RoutineError(f"no such job: {job_id}")
    return state
