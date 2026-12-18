#!/usr/bin/env python3
"""LIMBIC nervous-layer test — five behaviors, real CLIs, throwaway state.

Runs nerve.py + endocrine.py as subprocesses with LIMBIC_STATE_DIR
pointed at demo/.nerve-test-state/ (deleted first). The LIVE
hormones.json / events.jsonl / signals are never touched.

  (a) a lane_blocked_tap signal -> run-arcs -> the tap is in
      reflex-queue.md in the same run, flagged PRIORITY — and the
      signal pulsed adrenaline through the endocrine `blocker` event.
  (b) cortisol_ceiling -> freeze.json set -> endocrine recommend
      REFUSES a candidate citing the freeze -> nerve.py unfreeze ->
      recommend works again.
  (c) a duplicate lane_blocked_tap inside the arc's cooldown does NOT
      re-fire (still exactly one queue item; a reflex_suppressed
      record exists).
  (d) sense produces a snapshot with the LIMBIC limb + heartbeat
      freshness — and honest UNKNOWNs (machines).
  (e) an unmatched signal type is logged and ignored cleanly.
  plus: arcs disable/enable smoke (stall-watch off -> no escalation;
  back on -> escalation fires).

Run:  python3 demo/nerve_test.py   ->  demo/nerve-test-output.txt
"""

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone

DEMO_DIR = os.path.dirname(os.path.abspath(__file__))
HARNESS_DIR = os.path.dirname(DEMO_DIR)
ENGINE = os.path.join(HARNESS_DIR, "endocrine.py")
NERVE = os.path.join(HARNESS_DIR, "nerve.py")
STATE_DIR = os.path.join(DEMO_DIR, ".nerve-test-state")
OUT_PATH = os.path.join(DEMO_DIR, "nerve-test-output.txt")

ENV = dict(os.environ, LIMBIC_STATE_DIR=STATE_DIR)
lines = []
failures = []


def out(text=""):
    lines.append(text)


def run(script, *args):
    proc = subprocess.run([sys.executable, script, *args], env=ENV,
                          capture_output=True, text=True)
    name = os.path.basename(script)
    out(f"$ {name} {' '.join(args)}")
    for ln in (proc.stdout + proc.stderr).rstrip().splitlines():
        out(f"  {ln}")
    if proc.returncode != 0:
        out(f"  [exit {proc.returncode}]")
    return proc


def check(label, ok, evidence=""):
    mark = "PASS" if ok else "FAIL"
    out(f"CHECK [{mark}] {label}" + (f" — {evidence}" if evidence else ""))
    if not ok:
        failures.append(label)


def read_file(name):
    with open(os.path.join(STATE_DIR, name)) as fh:
        return fh.read()


def hormones():
    return json.loads(read_file("hormones.json"))


def signals():
    return [json.loads(ln) for ln in
            read_file("signals.jsonl").splitlines() if ln.strip()]


def main():
    if os.path.exists(STATE_DIR):
        shutil.rmtree(STATE_DIR)
    os.makedirs(STATE_DIR)
    out("LIMBIC nervous-layer test — throwaway state at "
        f"{STATE_DIR}")
    out("")

    cands = os.path.join(STATE_DIR, "candidates.json")
    with open(cands, "w") as fh:
        json.dump([{"name": "ordinary-work", "lane": "lane-a",
                    "task_class": "filing", "value": 40, "novelty": 0.3,
                    "effort": 1}], fh)

    # --- (a) tap-block surfaces in the same run + adrenaline pulse ---
    out("== (a) lane_blocked_tap -> surface_tap in the same run ==")
    run(NERVE, "signal", "lane_blocked_tap", "--source", "supervisor",
        "--payload", '{"lane": "claude-mac", "detail": "Trust dialog"}')
    h = hormones()
    adren = h["hormones"]["adrenaline"]["level"]
    out(f"adrenaline after signal: {adren:.1f} (set point 10; the "
        f"endocrine blocker event pulses +18)")
    run(NERVE, "run-arcs")
    queue = read_file("reflex-queue.md")
    tap_lines = [ln for ln in queue.splitlines()
                 if "SURFACE_TAP" in ln and "claude-mac" in ln]
    check("(a) tap is in reflex-queue.md in the same run, PRIORITY",
          len(tap_lines) == 1 and "PRIORITY" in tap_lines[0],
          tap_lines[0] if tap_lines else "no tap line found")
    check("(a) signal pulsed adrenaline via the blocker event",
          adren > 20.0, f"adrenaline {adren:.1f}")

    # --- (c) duplicate inside cooldown does not re-fire --------------
    out("")
    out("== (c) duplicate tap signal inside cooldown ==")
    run(NERVE, "signal", "lane_blocked_tap", "--source", "supervisor",
        "--payload", '{"lane": "claude-mac", "detail": "Trust dialog"}')
    run(NERVE, "run-arcs")
    queue = read_file("reflex-queue.md")
    tap_lines = [ln for ln in queue.splitlines() if "SURFACE_TAP" in ln]
    suppressed = [s for s in signals()
                  if s["type"] == "reflex_suppressed"]
    check("(c) duplicate suppressed by cooldown — still 1 queue item",
          len(tap_lines) == 1 and len(suppressed) == 1,
          f"tap items {len(tap_lines)}, suppressed records "
          f"{len(suppressed)}")

    # --- (b) cortisol ceiling -> freeze -> recommend refuses ---------
    out("")
    out("== (b) cortisol_ceiling -> freeze -> recommend refuses ==")
    run(NERVE, "signal", "cortisol_ceiling", "--source", "endocrine",
        "--payload", '{"cortisol": 91.0}')
    run(NERVE, "run-arcs")
    frozen = os.path.exists(os.path.join(STATE_DIR, "freeze.json"))
    check("(b) freeze.json set by the cortisol-freeze arc", frozen)
    proc = run(ENGINE, "recommend", cands)
    refused = proc.returncode == 3 and "DISPATCH FROZEN" in proc.stdout
    check("(b) recommend refuses while frozen, citing the freeze",
          refused, f"exit {proc.returncode}")
    run(NERVE, "unfreeze")
    proc = run(ENGINE, "recommend", cands)
    check("(b) after unfreeze, recommend ranks again",
          proc.returncode == 0 and "ordinary-work" in proc.stdout,
          f"exit {proc.returncode}")

    # --- (d) sense: snapshot with LIMBIC limb, heartbeat, UNKNOWNs ---
    out("")
    out("== (d) sense — proprioception from on-disk records ==")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(os.path.join(STATE_DIR, "heartbeat.md"), "w") as fh:
        fh.write(f"- {stamp} tick ok — levels nominal\n")
    proc = run(NERVE, "sense")
    snap = json.loads(read_file("proprioception.json"))
    check("(d) LIMBIC limb present with event_count",
          snap["limbic"].get("status") == "ok"
          and isinstance(snap["limbic"].get("event_count"), int),
          f"event_count {snap['limbic'].get('event_count')}")
    check("(d) heartbeat freshness read from heartbeat.md",
          snap["heartbeat"].get("status") == "ok",
          f"last_seen {snap['heartbeat'].get('last_seen')}")
    check("(d) machines honestly UNKNOWN (no network probing in v1)",
          snap["machines"].get("status") == "UNKNOWN"
          and "UNKNOWN" in proc.stdout)

    # --- (e) unmatched signal type: logged, ignored, no crash --------
    out("")
    out("== (e) unmatched signal type ==")
    before = open(os.path.join(STATE_DIR, "reflex-queue.md")).read()
    run(NERVE, "signal", "mystery_hiccup", "--source", "test",
        "--payload", '{"what": "nothing known"}')
    proc = run(NERVE, "run-arcs")
    after = open(os.path.join(STATE_DIR, "reflex-queue.md")).read()
    check("(e) unmatched type logged + ignored cleanly (exit 0, "
          "queue unchanged)",
          proc.returncode == 0 and "no arc matches" in proc.stdout
          and before == after)

    # --- arcs disable/enable smoke ------------------------------------
    out("")
    out("== arcs disable/enable smoke (stall-watch) ==")
    run(NERVE, "arcs", "disable", "stall-watch")
    run(NERVE, "signal", "lane_stall", "--source", "watchdog",
        "--payload", '{"lane": "lane-a"}')
    run(NERVE, "run-arcs")
    queue = read_file("reflex-queue.md")
    check("disabled arc does not fire",
          "ESCALATE" not in queue)
    run(NERVE, "arcs", "enable", "stall-watch")
    run(NERVE, "signal", "lane_stall", "--source", "watchdog",
        "--payload", '{"lane": "lane-a"}')
    run(NERVE, "run-arcs")
    queue = read_file("reflex-queue.md")
    esc = [ln for ln in queue.splitlines() if "ESCALATE" in ln]
    check("re-enabled arc fires (stall escalated, URGENT)",
          len(esc) == 1 and "URGENT" in esc[0],
          esc[0] if esc else "no escalate line")

    # --- state output carries the REFLEXES line -----------------------
    out("")
    out("== endocrine state shows the reflex line ==")
    proc = run(ENGINE, "state")
    check("state prints 'REFLEXES: N open item(s)'",
          "REFLEXES:" in proc.stdout
          and "open item(s)" in proc.stdout)

    out("")
    if failures:
        out(f"RESULT: {len(failures)} CHECK(S) FAILED: "
            + ", ".join(failures))
    else:
        out("RESULT: ALL NERVE CHECKS PASSED (a, b, c, d, e + arcs "
            "disable/enable + state line)")
    with open(OUT_PATH, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
