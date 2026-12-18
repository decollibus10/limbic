#!/usr/bin/env python3
"""LIMBIC self-test.

F-19 fix: this test used to move the LIVE hormones.json/events.jsonl
aside to .testbak files and restore them in a finally — a SIGKILL,
power loss, or VM death mid-run skipped the finally and left the
live state deleted, its only copy in a .testbak file. It now runs
the real CLI against a THROWAWAY state dir (LIMBIC_STATE_DIR, the
same mechanism every other test uses): live state is never touched,
and there is nothing to restore.

Output is printed to stdout; the runner captures it to test-output.txt.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
STATE_DIR = tempfile.mkdtemp(prefix="limbic-test-run-")
ENV = dict(os.environ, LIMBIC_STATE_DIR=STATE_DIR)

CANDIDATES = [
    {"name": "Repeat the proven filing task", "lane": "claude-mac",
     "task_class": "filing", "value": 30, "novelty": 0.05, "effort": 1},
    {"name": "Novel REA probe on a new target", "lane": "hermes-sf",
     "task_class": "rea-probe", "value": 55, "novelty": 0.95, "effort": 2},
    {"name": "Steady inbox triage sweep", "lane": "hermes-sf",
     "task_class": "triage", "value": 35, "novelty": 0.2, "effort": 1},
    {"name": "Big speculative swarm build", "lane": "codex-sf",
     "task_class": "swarm-build", "value": 80, "novelty": 0.7, "effort": 2},
]

# (type, extra args) — designed so the story is legible in the numbers:
# early identical filing wins (tolerance should bite on the 2nd/3rd),
# one surprise win, failures + a stall (cortisol should climb), an approval.
EVENTS = [
    ("event", ["task_success", "--lane", "claude-mac", "--task-class", "filing",
               "--value", "30", "--predicted", "28"]),
    ("event", ["task_success", "--lane", "claude-mac", "--task-class", "filing",
               "--value", "30", "--predicted", "30"]),
    ("event", ["task_success", "--lane", "claude-mac", "--task-class", "filing",
               "--value", "30", "--predicted", "30"]),
    ("event", ["task_success", "--lane", "hermes-sf", "--task-class", "rea-probe",
               "--value", "60", "--predicted", "25"]),   # surprise win
    ("event", ["user_approval"]),
    ("event", ["task_failure", "--lane", "codex-sf", "--task-class", "swarm-build",
               "--value", "20"]),
    ("event", ["stall", "--lane", "codex-sf", "--task-class", "swarm-build"]),
    ("event", ["task_failure", "--lane", "codex-sf", "--task-class", "swarm-build",
               "--value", "20"]),
    ("event", ["blocker", "--lane", "codex-sf", "--task-class", "swarm-build"]),
    ("event", ["lane_landed", "--lane", "hermes-sf", "--task-class", "triage",
               "--value", "35", "--predicted", "30"]),
    ("event", ["task_success", "--lane", "claude-mac", "--task-class", "filing",
               "--value", "30", "--predicted", "30"]),   # 4th identical win
    ("event", ["big_opportunity", "--task-class", "rea-probe"]),
    ("event", ["lane_failed", "--lane", "codex-sf", "--task-class", "swarm-build",
               "--value", "10"]),
    ("event", ["task_success", "--lane", "hermes-sf", "--task-class", "triage",
               "--value", "35", "--predicted", "33"]),
    ("event", ["user_approval"]),
]


def run(*argv):
    cmd = [PY, os.path.join(HERE, argv[0])] + list(argv[1:])
    out = subprocess.run(cmd, capture_output=True, text=True, cwd=HERE,
                         env=ENV)
    print(f"$ {' '.join(argv)}")
    print(out.stdout, end="")
    if out.stderr:
        print("[stderr] " + out.stderr, end="")
    if out.returncode != 0:
        print(f"[exit {out.returncode}]")
    print()
    return out.stdout


def levels():
    st = json.load(open(os.path.join(STATE_DIR, "hormones.json")))
    return {k: round(v["level"], 1) for k, v in st["hormones"].items()}, st


def main():
    try:
        print("=" * 70)
        print("LIMBIC SELF-TEST — fresh state")
        print("=" * 70)
        run("endocrine.py", "state")
        start_levels, _ = levels()
        print("RECOMMEND @ START:")
        run("endocrine.py", "recommend", _write_candidates())

        print("=" * 70)
        print(f"EVENT SEQUENCE ({len(EVENTS)} events)")
        print("=" * 70)
        for _, argv in EVENTS:
            run("endocrine.py", "event", *argv)

        print("=" * 70)
        print("STATE @ END")
        print("=" * 70)
        run("endocrine.py", "state")
        end_levels, st = levels()
        print("RECOMMEND @ END:")
        run("endocrine.py", "recommend", _write_candidates())

        print("=" * 70)
        print("DREAM DRY-RUN")
        print("=" * 70)
        run("dream.py", "--dry-run")

        print("=" * 70)
        print("CHECKS")
        print("=" * 70)
        tol = st["tolerance"].get("filing", 1.0)
        print(f"dopamine:   {start_levels['dopamine']} -> {end_levels['dopamine']}")
        print(f"cortisol:   {start_levels['cortisol']} -> {end_levels['cortisol']}")
        print(f"serotonin:  {start_levels['serotonin']} -> {end_levels['serotonin']}")
        print(f"oxytocin:   {start_levels['oxytocin']} -> {end_levels['oxytocin']}")
        print(f"filing tolerance after 4 identical wins: {tol:.2f} "
              f"(< 1.00 = tolerance bit: {tol < 1.0})")
        print(f"lane trust: {st['lane_trust']}")
        assert end_levels["dopamine"] != start_levels["dopamine"]
        assert end_levels["cortisol"] > start_levels["cortisol"]
        assert tol < 1.0
        print("ALL CHECKS PASSED")
    finally:
        shutil.rmtree(STATE_DIR, ignore_errors=True)


def _write_candidates():
    p = os.path.join(STATE_DIR, "_test_candidates.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(CANDIDATES, fh)
    return p


if __name__ == "__main__":
    raise SystemExit(main())
