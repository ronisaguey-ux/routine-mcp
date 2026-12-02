"""JSON-RPC 2.0 over stdio: framing, initialize, tools/list, tools/call.

Everything a call DOES lives in tools.py; this file only speaks the protocol and
makes sure the one legal list change (after sync_compactor) is announced.
"""
from __future__ import annotations

import json
import sys

from . import util
from .tools import PROTOCOL_VERSION, SERVER_INFO, call_tool, tool_list
from .util import RoutineError


# ── wire ─────────────────────────────────────────────────────────────────────

def handle(msg: dict) -> dict | None:
    method = msg.get("method")
    msg_id = msg.get("id")
    is_notification = "id" not in msg

    def reply(result=None, error=None) -> dict | None:
        if is_notification:
            return None
        out: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
        if error is not None:
            out["error"] = error
        else:
            out["result"] = result
        return out

    if method == "initialize":
        return reply(
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": SERVER_INFO,
                "instructions": (
                    "Routine arsenal. Group titles are the only thing frozen into this list; "
                    "call a grp__<group> entry to see its routines, run_routine to execute one, "
                    "search_extra_titles for titles created since the last compaction."
                ),
            }
        )
    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return reply({})
    if method == "tools/list":
        return reply({"tools": tool_list()})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            value = call_tool(str(name), arguments)
            # The one legal moment to change the advertised list: a sync publicly
            # adopts the new snapshot, so the notification rides along with it.
            if name == "sync_compactor" and isinstance(value, dict) and value.get("changed"):
                notify_list_changed()
        except RoutineError as exc:
            return reply({"content": [{"type": "text", "text": f"ERROR: {exc}"}], "isError": True})
        except Exception as exc:  # never take the server down over one bad call
            return reply(
                {
                    "content": [
                        {
                            "type": "text",
                            "text": f"ERROR: {type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}",
                        }
                    ],
                    "isError": True,
                }
            )
        return reply({"content": [{"type": "text", "text": json.dumps(value, indent=2, sort_keys=True)}]})
    if method == "resources/list":
        return reply({"resources": []})
    if method == "prompts/list":
        return reply({"prompts": []})
    return reply(error={"code": -32601, "message": f"method not found: {method}"})


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def serve() -> int:
    util.ensure_dirs()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}})
            continue
        if isinstance(msg, list):
            for item in msg:
                out = handle(item) if isinstance(item, dict) else None
                if out:
                    _emit(out)
            continue
        out = handle(msg)
        if out:
            _emit(out)
    return 0


def notify_list_changed() -> None:
    """Only sync_compactor path calls this; it is the one legal tools/list change."""
    _emit({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
