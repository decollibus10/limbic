#!/usr/bin/env python3
"""limbic_mcp.py — LIMBIC as an MCP server (stdio, stdlib only).

Wraps the LIMBIC harness CLIs (endocrine.py + nerve.py, in this folder) as
Model Context Protocol tools so any MCP-capable agent on the fleet —
Claude Code, Codex, Hermes, Ember's own lanes — can consult the fleet's
limbic state directly instead of Ember shelling the CLI on their behalf.

Tools (v1):
  limbic_state     current hormone levels, modes, persona, derived knobs
  limbic_recommend rank candidate tasks (value/effort/lane/task_class)
  limbic_event     fire an endocrine event (task_success, lane_failed, ...)
  limbic_signal    post a nerve signal (optionally run the reflex arcs)
  limbic_tick      advance decay toward set points
  limbic_modes     mode + persona status (read-only; toggling modes stays
                   an Ember/CLI decision in v1 — see README.md)

STATE: the server passes LIMBIC_STATE_DIR through to the harness CLIs.
Default (no env var) is this folder — the CANONICAL live state on Ember's
VM. On satellites, point LIMBIC_STATE_DIR at a labeled scratch dir for
testing only; a satellite's local levels are never the fleet's real mood
(see DEPLOY.md). Tests for this server run against a throwaway dir.

Protocol: MCP over stdio, newline-delimited JSON-RPC 2.0. Stdlib only,
like the rest of the harness — no MCP SDK dependency. stdout is protocol
only; all diagnostics go to stderr.

Run:  python3 limbic_mcp.py
"""

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ENDOCRINE = os.path.join(HERE, "endocrine.py")
NERVE = os.path.join(HERE, "nerve.py")
HORMONES = "hormones.json"

SERVER_NAME = "limbic"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2024-11-05"
CALL_TIMEOUT = 60

EVENT_TYPES = [
    "task_success", "task_failure", "user_approval", "stall",
    "blocker", "big_opportunity", "lane_landed", "lane_failed",
    "cliff_projected", "mode_on", "mode_off", "mode_expired",
    "persona_switch", "hyperfocus_on", "hyperfocus_off",
    "dose", "withdrawal",
]

TOOLS = [
    {
        "name": "limbic_state",
        "description": (
            "Current LIMBIC state: hormone levels vs set points, active "
            "modes, persona, pharmacology, and the derived dispatch knobs "
            "(parallelism cap, retry persistence, exploration bonus, "
            "recovery-mode flag, per-lane trust). Read this before "
            "dispatching work."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "limbic_recommend",
        "description": (
            "Rank candidate tasks against the current limbic state. Each "
            "candidate: {name, value (0-100), effort (>0), lane, "
            "task_class, optional predicted, optional verification}. "
            "Returns the ranked list with per-candidate score breakdowns. "
            "In recovery mode (cortisol/melatonin ceiling) new starts are "
            "suppressed and the tool says so."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "candidates": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "value": {"type": "number"},
                            "effort": {"type": "number"},
                            "lane": {"type": "string"},
                            "task_class": {"type": "string"},
                            "predicted": {"type": "number"},
                            "verification": {"type": "integer"},
                        },
                        "required": ["name", "value", "effort"],
                    },
                }
            },
            "required": ["candidates"],
        },
    },
    {
        "name": "limbic_event",
        "description": (
            "Fire an endocrine event into the fleet's state. Events move "
            "hormone levels and per-lane trust, and append to events.jsonl. "
            "For cliff_projected pass hours (until the cliff) and stakes "
            "(0-100). For dose pass compound and amount."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": EVENT_TYPES},
                "lane": {"type": "string"},
                "task_class": {"type": "string"},
                "value": {"type": "number"},
                "predicted": {"type": "number"},
                "hours": {"type": "number"},
                "stakes": {"type": "number"},
                "compound": {"type": "string"},
                "amount": {"type": "number"},
            },
            "required": ["type"],
        },
    },
    {
        "name": "limbic_signal",
        "description": (
            "Post a signal to the LIMBIC nerve bus (signals.jsonl). "
            "Optionally run the reflex arcs afterwards (run_arcs=true) so "
            "matching arcs fire immediately. Signals are fast/addressed; "
            "hormone events are slow/broadcast — use limbic_event for "
            "outcomes, limbic_signal for occurrences."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string"},
                "source": {"type": "string"},
                "payload": {"type": "object"},
                "run_arcs": {"type": "boolean", "default": False},
            },
            "required": ["type"],
        },
    },
    {
        "name": "limbic_tick",
        "description": (
            "Advance time decay: hormone levels drift toward their set "
            "points, expired modes/cliffs are retired, pharmacology "
            "concentrations decay. The heartbeat cron normally does this; "
            "call it before reading state if the last tick is stale."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "limbic_modes",
        "description": (
            "Mode and persona status: which modes exist, which are on "
            "(with intensity/duration), the persona roster, and which "
            "persona is active. Read-only in v1."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def log(*args):
    print("[limbic_mcp]", *args, file=sys.stderr, flush=True)


def state_dir():
    return (os.environ.get("LIMBIC_STATE_DIR")
            or os.environ.get("GLAND_STATE_DIR") or HERE)


def run_cli(script, argv, stdin_text=None):
    """Run a harness CLI in the active state dir; return (rc, out, err)."""
    env = dict(os.environ)
    env["LIMBIC_STATE_DIR"] = state_dir()
    proc = subprocess.run(
        [sys.executable, script, *argv],
        input=stdin_text, capture_output=True, text=True,
        timeout=CALL_TIMEOUT, cwd=HERE, env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


def text_result(text, is_error=False):
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def cli_result(script, argv, stdin_text=None):
    try:
        rc, out, err = run_cli(script, argv, stdin_text)
    except subprocess.TimeoutExpired:
        return text_result(f"{os.path.basename(script)} timed out "
                           f"after {CALL_TIMEOUT}s", True)
    body = out.strip()
    if err.strip():
        body = (body + "\n" if body else "") + err.strip()
    return text_result(body or "(no output)", is_error=(rc != 0))


def tool_state(_args):
    result = cli_result(ENDOCRINE, ["state"])
    # Attach the machine-readable levels alongside the rendered text.
    path = os.path.join(state_dir(), HORMONES)
    try:
        with open(path, encoding="utf-8") as fh:
            hormones = json.load(fh)
        levels = {
            name: round(h["level"], 2)
            for name, h in hormones.get("hormones", {}).items()
        }
        summary = {
            "levels": levels,
            "active_persona": hormones.get("active_persona"),
            "modes": hormones.get("modes"),
            "lane_trust": hormones.get("lane_trust"),
            "event_count": hormones.get("event_count"),
            "last_tick": hormones.get("last_tick"),
            "state_dir": state_dir(),
        }
        result["content"].append(
            {"type": "text", "text": json.dumps(summary, indent=2)})
    except (OSError, ValueError) as exc:
        log("state summary unavailable:", exc)
    return result


def tool_recommend(args):
    candidates = args.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return text_result("candidates must be a non-empty array", True)
    return cli_result(ENDOCRINE, ["recommend"],
                      stdin_text=json.dumps(candidates))


def tool_event(args):
    argv = ["event", str(args["type"])]
    for key, flag in (("lane", "--lane"), ("task_class", "--task-class"),
                      ("value", "--value"), ("predicted", "--predicted"),
                      ("hours", "--hours"), ("stakes", "--stakes"),
                      ("compound", "--compound"), ("amount", "--amount")):
        if args.get(key) is not None:
            argv += [flag, str(args[key])]
    return cli_result(ENDOCRINE, argv)


def tool_signal(args):
    argv = ["signal", str(args["type"])]
    if args.get("source"):
        argv += ["--source", str(args["source"])]
    if args.get("payload") is not None:
        argv += ["--payload", json.dumps(args["payload"])]
    result = cli_result(NERVE, argv)
    if args.get("run_arcs") and not result["isError"]:
        arcs = cli_result(NERVE, ["run-arcs"])
        result["content"].append(
            {"type": "text", "text": "run-arcs:\n" + arcs["content"][0]["text"]})
        result["isError"] = arcs["isError"]
    return result


def tool_tick(_args):
    return cli_result(ENDOCRINE, ["tick"])


def tool_modes(_args):
    rc1 = cli_result(ENDOCRINE, ["mode", "list"])
    rc2 = cli_result(ENDOCRINE, ["persona", "list"])
    combined = {
        "content": rc1["content"] + rc2["content"],
        "isError": rc1["isError"] or rc2["isError"],
    }
    return combined


TOOL_FUNCS = {
    "limbic_state": tool_state,
    "limbic_recommend": tool_recommend,
    "limbic_event": tool_event,
    "limbic_signal": tool_signal,
    "limbic_tick": tool_tick,
    "limbic_modes": tool_modes,
}


def handle(request):
    """Return a JSON-RPC response dict, or None for notifications."""
    method = request.get("method", "")
    req_id = request.get("id")
    if req_id is None:
        return None  # notification — nothing to answer
    if method == "initialize":
        params = request.get("params") or {}
        version = params.get("protocolVersion") or DEFAULT_PROTOCOL
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        name = params.get("name", "")
        func = TOOL_FUNCS.get(name)
        if func is None:
            return {"jsonrpc": "2.0", "id": req_id, "result":
                    text_result(f"unknown tool: {name}", True)}
        try:
            result = func(params.get("arguments") or {})
        except Exception as exc:  # a tool bug must not kill the server
            log("tool", name, "raised:", repr(exc))
            result = text_result(f"tool {name} failed: {exc}", True)
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def main():
    log(f"serving {SERVER_NAME} {SERVER_VERSION}; state_dir={state_dir()}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            log("unparseable input line skipped")
            continue
        response = handle(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
