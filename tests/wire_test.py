#!/usr/bin/env python3
"""Wire contract: the three invariants that must hold in EVERY runtime.

  (a) register_routine writes disk + pending_sync, and does NOT emit
      notifications/tools/list_changed
  (b) run_routine executes a pending_sync routine immediately
  (c) sync_compactor unfreezes the snapshot and the new title appears
plus the owner's 2026-12-02 rules: a deleted title still shows and answers
"title deleted", search_extra_titles finds pre-compaction titles, args ride in
as ROUTINE_PARAM_*, and a >120s timeout returns a job handle instead of blocking.

Usage: wire_test.py <path-to-server-binary-or-script> [--keep]
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FAILS: list[str] = []
PASSES = 0


def check(cond: bool, label: str, detail: str = "") -> None:
    global PASSES
    if cond:
        PASSES += 1
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label} {detail}")


class Server:
    def __init__(self, argv: list[str], env: dict):
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self.next_id = 0
        self.notifications: list[dict] = []

    def send_raw(self, payload: dict) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        self.next_id += 1
        rid = self.next_id
        self.send_raw({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        assert self.proc.stdout
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError(f"server closed stdout while waiting for {method}")
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if "id" not in msg:
                self.notifications.append(msg)
                continue
            if msg.get("id") == rid:
                return msg
        raise RuntimeError(f"timeout waiting for {method}")

    def call(self, tool: str, arguments: dict, timeout: float = 60.0) -> dict:
        resp = self.request("tools/call", {"name": tool, "arguments": arguments}, timeout=timeout)
        if "error" in resp:
            raise RuntimeError(f"rpc error: {resp['error']}")
        res = resp["result"]
        text = res["content"][0]["text"]
        if res.get("isError"):
            return {"__error__": text}
        return json.loads(text)

    def tool_names(self) -> list[str]:
        resp = self.request("tools/list")
        return [t["name"] for t in resp["result"]["tools"]]

    def close(self) -> None:
        try:
            assert self.proc.stdin
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    target = argv[1]
    keep = "--keep" in argv
    workdir = Path(tempfile.mkdtemp(prefix="routine-mcp-test-"))
    env = dict(os.environ)
    env["ROUTINE_MCP_DIR"] = str(workdir / "cfg")
    env["PATH"] = env.get("PATH", "") + ":/usr/local/bin"
    argv_target = [target] if target.endswith((".py", "")) and not target.endswith(".go") else [target]
    srv = Server(argv_target, env)
    try:
        init = srv.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "wire_test", "version": "1"}})
        check(init["result"]["serverInfo"]["name"] == "routine-mcp", "initialize returns serverInfo")
        srv.send_raw({"jsonrpc": "2.0", "method": "notifications/initialized"})

        base_tools = srv.tool_names()
        check("run_routine" in base_tools and "sync_compactor" in base_tools, "static dispatchers advertised")
        check(not any(t.startswith("grp__") for t in base_tools), "no title advertised before any group exists")

        # (a) register: pending, no list_changed
        reg = srv.call(
            "register_routine",
            {
                "group": "demo",
                "name": "greet",
                "description": "Say hello to one person by name and print the result, used to smoke-test that the whole routine pipeline and parameter binding works end to end.",
                "runtime": "bash",
                "files": [{"path": "greet.sh", "content": 'echo "hello $ROUTINE_PARAM_NAME"; echo \'{"ok":true}\' >&2\n'}],
                "entrypoint": "greet.sh",
                "params_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
                "verify_args": {"name": "verify"},
            },
        )
        check(reg.get("status") == "active", "verify run promotes the routine to active", str(reg))
        check(reg.get("title_pending") is True, "title is pending until compaction")
        check(srv.tool_names() == base_tools, "tools/list is unchanged after register_routine")
        check(not any(n.get("method") == "notifications/tools/list_changed" for n in srv.notifications), "no list_changed emitted on register")

        # (b) run a pending routine immediately, args via ROUTINE_PARAM_*
        out = srv.call("run_routine", {"group": "demo", "name": "greet", "args": {"name": "bob"}})
        check(out.get("exit_code") == 0, "run_routine exit 0", str(out))
        check("hello bob" in (out.get("stdout") or ""), "args arrive as ROUTINE_PARAM_NAME", str(out))

        # schema enforcement
        bad = srv.call("run_routine", {"group": "demo", "name": "greet", "args": {}})
        check("__error__" in bad and "required" in bad["__error__"], "missing required arg is refused", str(bad))

        # search_extra_titles sees the pre-compaction title
        extra = srv.call("search_extra_titles", {})
        check(any(t["group"] == "demo" for t in extra["pending"]), "search_extra_titles finds the pending title", str(extra))

        # (c) sync publishes the title
        synced = srv.call("sync_compactor", {"force": True})
        check("demo" in (synced.get("frozen_groups") or []), "sync_compactor freezes the new title", str(synced))
        after = srv.tool_names()
        check("grp__demo" in after, "title entry appears after sync", str(after))
        payload = [n for n in srv.notifications if n.get("method") == "notifications/tools/list_changed"]
        check(len(payload) >= 1, "list_changed emitted on sync")

        # a title call with no name lists the group; with a name runs it
        listing = srv.call("grp__demo", {})
        check(any(r["name"] == "greet" for r in listing["routines"]), "title call lists its routines", str(listing))
        ran = srv.call("grp__demo", {"name": "greet", "args": {"name": "ana"}})
        check("hello ana" in (ran.get("stdout") or ""), "title call runs a routine", str(ran))

        # delete a title: still advertised, calls answer 'title deleted'
        srv.call("delete_group", {"group": "demo", "reason": "wire test"})
        check("grp__demo" in srv.tool_names(), "deleted title still advertised until compaction")
        dead = srv.call("run_routine", {"group": "demo", "name": "greet", "args": {"name": "x"}})
        check("__error__" in dead and "title deleted" in dead["__error__"], "call to deleted title answers 'title deleted'", str(dead))
        srv.call("sync_compactor", {"force": True})
        check("grp__demo" not in srv.tool_names(), "deleted title disappears after compaction")

        # long timeout => background job handle, not a blocking call
        srv.call(
            "register_routine",
            {
                "group": "slow",
                "name": "sleepy",
                "description": "Sleep for a moment and then print a marker line, used to prove that a routine whose declared timeout is long runs as a background job with a pollable handle.",
                "runtime": "bash",
                "files": [{"path": "sleepy.sh", "content": "sleep 2; echo woke\n"}],
                "entrypoint": "sleepy.sh",
                "timeout_ms": 300000,
                "verify_args": {},
            },
        )
        started = time.time()
        job = srv.call("run_routine", {"group": "slow", "name": "sleepy", "args": {}})
        elapsed = time.time() - started
        check(job.get("status") == "running" and job.get("job_id", "").startswith("job_"), "long routine returns a job handle", str(job))
        check(elapsed < 2.0, f"long routine did not block the turn ({elapsed:.2f}s)")
        final = {}
        for _ in range(40):
            final = srv.call("routine_job", {"job_id": job["job_id"]})
            if final.get("status") in ("done", "failed"):
                break
            time.sleep(0.25)
        check(final.get("status") == "done", "background job completes", str(final)[:300])

        # ledger telemetry
        stats = srv.call("routine_stats", {})
        check(stats.get("calls", 0) >= 3, "ledger records executions", str(stats)[:300])
    finally:
        srv.close()
        if not keep:
            shutil.rmtree(workdir, ignore_errors=True)

    print(f"\n{PASSES} passed, {len(FAILS)} failed")
    if FAILS:
        for f in FAILS:
            print(f"  - {f}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
