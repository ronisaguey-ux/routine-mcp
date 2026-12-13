# routine-mcp

Self-crystallizing routine arsenal exposed over MCP. Verified scripts become
permanent, typed, categorized tools; a compaction publishes new **titles**
without paying a mid-session prefix-cache rebuild.

Two runtimes, identical wire behaviour and identical on-disk layout:

| runtime | entry point | deps |
|---|---|---|
| Python 3.11+ | `python/bin/routine-mcp` | stdlib only |
| Go 1.22+ | `go/` → `routine-mcp` | stdlib only |

## The invariant that shapes everything

Only **group titles** are frozen into `tools/list`, because only titles are
injected into the system prompt. Descriptions and per-routine schemas are read
from disk on every call, so they can change at any time. A title appears after a
compaction, never before; a deleted title keeps being advertised until the next
compaction and every call to it answers `title deleted`.

## Tools

`run_routine`, `register_routine`, `update_routine`, `delete_routine`,
`delete_group`, `list_routines`, `inspect_routine`, `routine_stats`,
`routine_job`, `search_extra_titles`, `sync_compactor`, plus one
`grp__<slug>` entry per frozen group title (call it with no args to list the
group, with `name`+`args` to run one).

## Disk layout (`$ROUTINE_MCP_DIR`, default `~/.config/routine-mcp`)

    registry.json          frozen snapshot + pending_sync
    groups/<group>/        <routine>.json manifests + that routine's scripts
    history/               archived versions, with the reason given
    ledger.jsonl           append-only execution telemetry
    blobs/                 full stdout when it exceeds 8 KB head + 8 KB tail
    jobs/                  background job state for timeouts over 120 s

## Rules the code enforces

* args never touch a shell string — `ROUTINE_PARAM_*` env + JSON on stdin, fixed argv
* interpreter whitelist: `bash`, `python3`, `node` and nothing else
* per-routine timeout, default 120 s, hard cap 900 s, process group killed on expiry
* anything over 120 s returns a `job_id` instead of blocking the turn
* a routine goes active only if its verify run exits 0; otherwise it stays a draft
* updates archive the previous version and require a reason
* stdout compressed head+tail with the full text on disk, stderr never truncated on failure
* no automatic retry of a failed side-effectful script

## Test

    python3 tests/wire_test.py python/bin/routine-mcp
    python3 tests/wire_test.py go/routine-mcp

23 checks covering the three contract invariants plus the 2026-12-02 owner rules.

## Our stack

Built inside our own agent stack and recommended alongside it:

- [memory-condom](https://github.com/ronisaguey-ux/memory-condom) — append-only agent memory rendered into AGENTS.md, artifacts for the long text.
- [wake-condom](https://github.com/ronisaguey-ux/wake-condom) — delivers a wake into a pinned agent session, budget-checked and quiet-hours aware.
- [tool-call-compactor](https://github.com/ronisaguey-ux/tool-call-compactor) — one MCP entry point for the agent: grouped tools, budgeted results, a single config line.

This project still runs standalone, but outside that stack you re-wire delivery, model fallback
and the commit gate yourself.
