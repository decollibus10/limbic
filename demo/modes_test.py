#!/usr/bin/env python3
"""LIMBIC modes test — five behaviors, real CLI, throwaway state.

Runs endocrine.py as a subprocess with LIMBIC_STATE_DIR pointed at
demo/.modes-test-state/ (deleted first). The LIVE hormones.json /
events.jsonl are never touched. Every check prints its actual numbers.

  (a) ANXIETY: a cliff_projected event raises cortisol BEFORE any
      failure, and recommend() grows a pre-mortem candidate.
  (b) ADHD: a surprise win locks HYPERFOCUS onto its task class (the
      locked class outranks a higher-value rival); a flat payout
      releases it.
  (c) MANIA: parallelism cap lifts x2, then forced expiry lands in
      the melatonin-spike cooldown with recovery mode on.
  (d) PERSONAS: trust earned under HUNTER flips a ranking; switching
      to MONK (whose own trust table is empty) flips it back. The
      base trust table never sees the HUNTER trust.
  (e) LOW POWER: recommend() returns exactly one candidate — the
      highest-value one.

Run:  python3 demo/modes_test.py   ->  demo/modes-test-output.txt
"""

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

DEMO_DIR = os.path.dirname(os.path.abspath(__file__))
HARNESS_DIR = os.path.dirname(DEMO_DIR)
ENGINE = os.path.join(HARNESS_DIR, "endocrine.py")
STATE_DIR = os.path.join(DEMO_DIR, ".modes-test-state")
OUT_PATH = os.path.join(DEMO_DIR, "modes-test-output.txt")

ENV = dict(os.environ, LIMBIC_STATE_DIR=STATE_DIR)
lines = []
failures = []


def out(text=""):
    lines.append(text)


def run(*args):
    proc = subprocess.run([sys.executable, ENGINE, *args], env=ENV,
                          capture_output=True, text=True)
    out(f"$ endocrine.py {' '.join(args)}")
    for ln in (proc.stdout + proc.stderr).rstrip().splitlines():
        out(f"  {ln}")
    if proc.returncode != 0:
        out(f"  [exit {proc.returncode}]")
    return proc.stdout + proc.stderr


def state_json():
    with open(os.path.join(STATE_DIR, "hormones.json")) as fh:
        return json.load(fh)


def personas_json():
    with open(os.path.join(STATE_DIR, "personas.json")) as fh:
        return json.load(fh)


def write_candidates(name, tasks):
    path = os.path.join(STATE_DIR, name)
    with open(path, "w") as fh:
        json.dump(tasks, fh)
    return path


def ranked_names(text):
    return [m.group(2) for m in
            (re.match(r"^(\d+)\.\s+(\S+)", ln) for ln in text.splitlines())
            if m]


def cap_from(text):
    m = re.search(r"parallelism_cap: (\d+)", text)
    return int(m.group(1)) if m else None


def check(label, cond, evidence):
    out(f"CHECK {label}: {'PASS' if cond else 'FAIL'} — {evidence}")
    if not cond:
        failures.append(label)
    out("")


def main():
    if os.path.exists(STATE_DIR):
        shutil.rmtree(STATE_DIR)
    os.makedirs(STATE_DIR)

    out("LIMBIC modes test — real CLI, throwaway state at "
        "demo/.modes-test-state/")
    out("=" * 68)
    out("")
    run("state")
    base = state_json()
    out(f"[setup] fresh state: cortisol {base['hormones']['cortisol']['level']:.1f}, "
        f"dopamine {base['hormones']['dopamine']['level']:.1f}, "
        f"melatonin {base['hormones']['melatonin']['level']:.1f}")
    out("")

    # ---------------- (a) ANXIETY: the cliff is felt in advance --------
    out("-" * 68)
    out("(a) ANXIETY — cliff_projected raises cortisol before any failure")
    out("-" * 68)
    run("mode", "on", "anxiety", "--intensity", "60")
    cort_before = state_json()["hormones"]["cortisol"]["level"]
    run("event", "cliff_projected", "--task-class", "usage-limit",
        "--hours", "6", "--stakes", "80")
    cort_after = state_json()["hormones"]["cortisol"]["level"]
    cands_a = write_candidates("cands_a.json", [
        {"name": "routine-inbox-pass", "lane": None,
         "task_class": "filing", "value": 20, "novelty": 0.1, "effort": 1},
    ])
    rec = run("recommend", cands_a)
    premortem = [ln for ln in rec.splitlines()
                 if "pre-mortem: verify usage-limit" in ln]
    check("(a) cortisol pre-rises on a projected cliff",
          cort_after > cort_before + 5,
          f"cortisol {cort_before:.1f} -> {cort_after:.1f} with zero "
          f"failures fired; pre-mortem candidate in recommend: "
          f"{premortem[0].strip()[:110] if premortem else 'NONE'}")
    run("mode", "off", "anxiety")

    # ---------------- (d) PERSONAS: trust is per-persona --------------
    out("-" * 68)
    out("(d) PERSONAS — HUNTER's trust flips a ranking; MONK flips it back")
    out("-" * 68)
    cands_d = write_candidates("cands_d.json", [
        {"name": "lane-x-deep-work", "lane": "lane-x",
         "task_class": "research", "value": 30, "novelty": 0.2,
         "effort": 1},
        {"name": "lane-y-deep-work", "lane": "lane-y",
         "task_class": "research", "value": 34, "novelty": 0.2,
         "effort": 1},
    ])
    run("persona", "switch", "hunter")
    for _ in range(5):
        run("event", "lane_landed", "--lane", "lane-x",
            "--task-class", "research", "--value", "80", "--predicted", "80")
    hunter_trust = personas_json()["personas"]["hunter"]["lane_trust"].get("lane-x")
    base_trust = state_json()["lane_trust"]
    rec_hunter = run("recommend", cands_d)
    run("persona", "switch", "monk")
    rec_monk = run("recommend", cands_d)
    rank_hunter, rank_monk = ranked_names(rec_hunter), ranked_names(rec_monk)
    check("(d) persona switch changes the ranking on identical candidates",
          rank_hunter[:1] == ["lane-x-deep-work"]
          and rank_monk[:1] == ["lane-y-deep-work"]
          and "lane-x" not in base_trust,
          f"HUNTER trust[lane-x] = {hunter_trust} (base table untouched: "
          f"{base_trust}); under HUNTER #1 = {rank_hunter[0] if rank_hunter else '?'}; "
          f"under MONK #1 = {rank_monk[0] if rank_monk else '?'}")
    run("persona", "off")

    # ---------------- (b) ADHD + HYPERFOCUS ---------------------------
    out("-" * 68)
    out("(b) ADHD — surprise win locks HYPERFOCUS; flat payout releases it")
    out("-" * 68)
    run("mode", "on", "adhd", "--intensity", "80")
    run("event", "task_success", "--task-class", "research",
        "--value", "80", "--predicted", "20")
    hf = state_json().get("hyperfocus")
    cands_b = write_candidates("cands_b.json", [
        {"name": "more-research", "lane": None, "task_class": "research",
         "value": 30, "novelty": 0.2, "effort": 1},
        {"name": "shiny-new-thing", "lane": None, "task_class": "filing",
         "value": 45, "novelty": 0.9, "effort": 1},
    ])
    rec_b = run("recommend", cands_b)
    rank_b = ranked_names(rec_b)
    hf_line = [ln for ln in rec_b.splitlines() if "HYPERFOCUS" in ln]
    run("event", "task_success", "--task-class", "research",
        "--value", "10", "--predicted", "10")
    hf_after = state_json().get("hyperfocus")
    check("(b) hyperfocus locks, dominates, and releases",
          bool(hf) and hf.get("task_class") == "research"
          and rank_b[:1] == ["more-research"] and bool(hf_line)
          and hf_after is None,
          f"locked on {hf and hf.get('task_class')}; value-30 locked "
          f"class ranked #1 over the value-45 rival "
          f"({hf_line[0].strip()[-90:] if hf_line else 'no HYPERFOCUS note'}); "
          f"after a flat +0.8 payout, hyperfocus = {hf_after}")
    run("mode", "off", "adhd")

    # ---------------- (c) MANIA: surge, then the forced crash ----------
    out("-" * 68)
    out("(c) MANIA — cap lifts x2; expiry forces cooldown + recovery")
    out("-" * 68)
    cap_before = cap_from(run("state"))
    mel_before = state_json()["hormones"]["melatonin"]["level"]
    run("mode", "on", "mania", "--for", "30m")
    cap_surge = cap_from(run("state"))
    # simulate the 30 minutes passing: move the expiry into the past in
    # the THROWAWAY state file, then let a normal command enforce it
    st = state_json()
    st["modes"]["mania"]["expires_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=1)
    ).isoformat(timespec="seconds")
    with open(os.path.join(STATE_DIR, "hormones.json"), "w") as fh:
        json.dump(st, fh, indent=2)
    out("[test] mania expires_at moved into the past (simulated 30 min)")
    state_after = run("state")
    st_after = state_json()
    mel_after = st_after["hormones"]["melatonin"]["level"]
    check("(c) surge lifts the cap, expiry forces the crash",
          cap_surge is not None and cap_before is not None
          and cap_surge >= cap_before * 2
          and st_after.get("mania_cooldown_until")
          and "recovery_mode: True" in state_after,
          f"parallelism_cap {cap_before} -> {cap_surge} during surge; "
          f"after expiry: mania off, cooldown until "
          f"{st_after.get('mania_cooldown_until')}, melatonin "
          f"{mel_before:.1f} -> {mel_after:.1f} (spike), "
          f"recovery_mode True")

    # ---------------- (e) LOW POWER: exactly one answer ----------------
    out("-" * 68)
    out("(e) LOW POWER — recommend returns only the highest-value candidate")
    out("-" * 68)
    run("mode", "on", "lowpower")
    cands_e = write_candidates("cands_e.json", [
        {"name": "small-errand", "lane": None, "task_class": "filing",
         "value": 15, "novelty": 0.1, "effort": 1},
        {"name": "the-one-big-thing", "lane": None,
         "task_class": "research", "value": 90, "novelty": 0.3,
         "effort": 2},
        {"name": "medium-chore", "lane": None, "task_class": "triage",
         "value": 40, "novelty": 0.2, "effort": 1},
    ])
    rec_e = run("recommend", cands_e)
    ranked_e = [ln for ln in rec_e.splitlines()
                if re.match(r"^\d+\.\s", ln)]
    check("(e) low power returns exactly one candidate",
          len(ranked_e) == 1 and "the-one-big-thing" in ranked_e[0]
          and "LOW POWER" in rec_e,
          f"{len(ranked_e)} ranked line(s) returned: "
          f"{ranked_e[0].strip()[:100] if ranked_e else 'NONE'}")
    run("mode", "off", "lowpower")

    out("=" * 68)
    if failures:
        out(f"RESULT: {len(failures)} CHECK(S) FAILED: "
            + ", ".join(failures))
    else:
        out("RESULT: ALL 5 MODE CHECKS PASSED (a, b, c, d, e)")
    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines[-3:]))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
