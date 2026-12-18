#!/usr/bin/env python3
"""test_mcp.py — a minimal real MCP client for limbic_mcp.py.

Spawns the server over stdio, performs the initialize handshake, lists
tools, and calls every tool once against a THROWAWAY state dir
(LIMBIC_STATE_DIR), so the canonical live state is never touched.

Usage: python3 test_mcp.py [state-dir]
Default state dir: /tmp/limbic-mcp-test (wiped + recreated each run).
Prints a transcript; exit 0 only if every check passes.
"""

import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "limbic_mcp.py")
STATE_DIR = sys.argv[1] if len(sys.argv) > 1 else "/tmp/limbic-mcp-test"


class McpClient:
    def __init__(self, env):
        self.proc = subprocess.Popen(
            [sys.executable, SERVER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, env=env, cwd=HERE,
        )
        self.next_id = 0

    def request(self, method, params=None):
        self.next_id += 1
        req = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            req["params"] = params
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"server closed stdout on {method}")
        return json.loads(line)

    def notify(self, method):
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


def check(label, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f" — {detail}" if detail else ""))
    return ok


def main():
    if os.path.exists(STATE_DIR):
        shutil.rmtree(STATE_DIR)
    os.makedirs(STATE_DIR)
    env = dict(os.environ, LIMBIC_STATE_DIR=STATE_DIR)
    client = McpClient(env)
    results = []
    try:
        # 1. Handshake
        resp = client.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "limbic-test-client", "version": "1.0.0"},
        })
        result = resp.get("result", {})
        results.append(check(
            "initialize handshake",
            result.get("serverInfo", {}).get("name") == "limbic"
            and result.get("protocolVersion") == "2024-11-05",
            f"server={result.get('serverInfo')} protocol={result.get('protocolVersion')}",
        ))
        client.notify("notifications/initialized")

        # 2. Ping
        resp = client.request("ping")
        results.append(check("ping", resp.get("result") == {}))

        # 3. Tools list
        resp = client.request("tools/list")
        names = [t["name"] for t in resp.get("result", {}).get("tools", [])]
        expected = ["limbic_state", "limbic_recommend", "limbic_event",
                    "limbic_signal", "limbic_tick", "limbic_modes"]
        results.append(check("tools/list", names == expected, ", ".join(names)))

        def call(name, arguments=None):
            resp = client.request("tools/call",
                                  {"name": name, "arguments": arguments or {}})
            r = resp.get("result", {})
            text = "\n".join(c.get("text", "") for c in r.get("content", []))
            return r.get("isError", False), text

        # 4. One call per tool
        err, text = call("limbic_tick")
        results.append(check("limbic_tick", not err and "levels decayed" in text,
                             text.splitlines()[0] if text else ""))

        err, text = call("limbic_state")
        results.append(check("limbic_state",
                             not err and "dopamine" in text and '"levels"' in text,
                             "rendered state + JSON levels summary returned"))

        err, text = call("limbic_event", {
            "type": "task_success", "lane": "ember",
            "task_class": "build", "value": 40})
        results.append(check("limbic_event", not err and "task_success" in text,
                             text.splitlines()[0] if text else ""))

        err, text = call("limbic_recommend", {"candidates": [
            {"name": "deep-work", "value": 50, "effort": 1,
             "lane": "ember", "task_class": "build"},
            {"name": "filing", "value": 30, "effort": 2,
             "lane": "hermes", "task_class": "research"},
        ]})
        results.append(check("limbic_recommend",
                             not err and "deep-work" in text and "score" in text,
                             text.splitlines()[0] if text else ""))

        err, text = call("limbic_signal", {
            "type": "lane_stall", "source": "mcp-test",
            "payload": {"lane": "test"}, "run_arcs": True})
        results.append(check("limbic_signal",
                             not err and "run-arcs" in text,
                             "signal posted + arcs run"))

        err, text = call("limbic_modes")
        results.append(check("limbic_modes",
                             not err and "lowpower" in text and "hunter" in text,
                             "mode list + persona list returned"))

        # 5. Unknown tool is an error result, not a crash
        err, text = call("limbic_nope")
        results.append(check("unknown tool handled", err and "unknown tool" in text))

        # 6. Throwaway state really was used (and is NOT the live folder)
        seeded = os.path.join(STATE_DIR, "hormones.json")
        results.append(check("throwaway state written",
                             os.path.exists(seeded)
                             and os.path.abspath(STATE_DIR) != os.path.abspath(HERE),
                             STATE_DIR))
    finally:
        client.close()

    print(f"\n{sum(results)}/{len(results)} checks passed; state dir: {STATE_DIR}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
