#!/usr/bin/env python3
"""LIMBIC daydream pass — the fleet's self-improvement sleep.

Reads events.jsonl since the last dream, replays them, and slowly retunes
the endocrine engine: receptor sensitivities and set points drift a few
percent toward what the recent history suggests would have served better.
Every adjustment is bounded twice over:
  - per dream: no parameter moves more than MAX_STEP (3%) of its range;
  - absolute: sensitivities stay in [0.40, 1.60], set points in safe bands.

A dream NEVER dispatches work, sends, spends, or touches anything outside
this folder. It writes:
  dream-journal.md  — one human-readable entry per dream
  dream-lessons.md  — proposed lessons; a lesson is PROMOTED only after it
                      appears in 3 separate dreams (swarm-lessons rule)
  dream-state.json  — watermark: events consumed, dream count

Usage: dream.py [--dry-run]
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import endocrine as en  # noqa: E402

# F-08: dream's own files live in the ACTIVE STATE DIR (the same
# LIMBIC_STATE_DIR endocrine resolved), not unconditionally in this
# folder — a throwaway-state dream used to mutate the live journal
# and advance the live watermark. With no env var, STATE_DIR == HERE
# and behavior is unchanged.
STATE_DIR = en.STATE_DIR
DREAM_STATE = os.path.join(STATE_DIR, "dream-state.json")
JOURNAL = os.path.join(STATE_DIR, "dream-journal.md")
LESSONS = os.path.join(STATE_DIR, "dream-lessons.md")

MAX_STEP_SENS = 0.03     # sensitivity points per dream (range is 1.20 wide)
MAX_STEP_SETPOINT = 2.0  # set-point points per dream (range is 100 wide)
SETPOINT_BANDS = {       # absolute safe bands for set points
    "dopamine": (35, 65), "cortisol": (15, 45), "serotonin": (40, 70),
    "adrenaline": (5, 25), "oxytocin": (35, 65), "testosterone": (30, 60),
    "melatonin": (10, 35),
}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_dream_state():
    if os.path.exists(DREAM_STATE):
        try:
            with open(DREAM_STATE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass   # F-04: corrupt dream state -> defaults, no crash
    return {"events_consumed": 0, "dream_count": 0, "last_dream": None}


def _event_lines():
    if not os.path.exists(en.EVENTS_PATH):
        return []
    with open(en.EVENTS_PATH, "r", encoding="utf-8") as fh:
        return [ln for ln in fh if ln.strip()]


def read_new_events(consumed):
    lines = _event_lines()
    if consumed > len(lines):
        # F-08: the log was truncated/rotated/replaced with a shorter
        # file — positional consumption would yield [] forever and
        # silently lose every event until the log regrew. Restart
        # consumption from the top of the new log.
        consumed = 0
    out = []
    for ln in lines[consumed:]:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue   # F-04: one partial line must not kill the dream
    return out


def propose_lessons(stats):
    lessons = []
    if stats["repeat_win_share"] >= 0.5 and stats["successes"] >= 3:
        lessons.append(
            "Repeated same-class wins dominate the log — tolerance is doing "
            "its job; keep novelty in the candidate mix or seeking stalls.")
    if stats["failure_rate"] >= 0.4 and stats["events"] >= 5:
        lessons.append(
            "Failure rate is high — cortisol set point may be too low to "
            "trigger recovery early enough; rest sooner, not harder.")
    if stats["stalls"] >= 2:
        lessons.append(
            "Stalls cluster — dispatch smaller first steps so a stall is "
            "cheap information instead of a long block.")
    if stats["approvals"] >= 1 and stats["successes"] >= 2:
        lessons.append(
            "User approvals track landed work — surface finished artifacts "
            "early; approval is the cheapest trust signal in the system.")
    if stats["lane_concentration"] >= 0.8 and stats["lanes_used"] >= 2:
        lessons.append(
            "One lane is carrying the fleet — trust is concentrating; "
            "rotate a second proven lane before the main one fatigues.")
    if not lessons:
        lessons.append(
            "Quiet window — no pattern strong enough to tune on; holding "
            "parameters steady is also a decision.")
    return lessons


def update_lessons(new_lessons, dream_no):
    """Append tonight's lessons; promote any seen in 3 separate dreams."""
    seen = {}   # lesson text -> set of dream numbers
    if os.path.exists(LESSONS):
        with open(LESSONS, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("- [dream"):
                    try:
                        head, text = line.split("]", 1)
                        n = int(head.replace("- [dream", "").strip())
                        seen.setdefault(text.strip(), set()).add(n)
                    except ValueError:
                        pass
    for text in new_lessons:
        seen.setdefault(text, set()).add(dream_no)
    promoted = [t for t, ds in seen.items() if len(ds) >= 3]
    with open(LESSONS, "a", encoding="utf-8") as fh:
        for text in new_lessons:
            tag = "PROMOTED" if text in promoted else "proposed"
            fh.write(f"- [dream {dream_no}] ({tag}) {text}\n")
    return promoted


def dream(dry_run=False):
    dstate = load_dream_state()
    events = read_new_events(dstate["events_consumed"])
    dream_no = dstate["dream_count"] + 1
    state = en.load_state()

    stats = {
        "events": len(events),
        "successes": sum(1 for e in events
                         if e["type"] in ("task_success", "lane_landed")),
        "failures": sum(1 for e in events
                        if e["type"] in ("task_failure", "lane_failed")),
        "stalls": sum(1 for e in events if e["type"] == "stall"),
        "approvals": sum(1 for e in events if e["type"] == "user_approval"),
    }
    stats["failure_rate"] = (stats["failures"] / stats["events"]
                             if stats["events"] else 0.0)
    wins_by_class = {}
    for e in events:
        if e["type"] in ("task_success", "lane_landed"):
            wins_by_class[e.get("task_class") or "generic"] = \
                wins_by_class.get(e.get("task_class") or "generic", 0) + 1
    stats["repeat_win_share"] = (max(wins_by_class.values()) / stats["successes"]
                                 if stats["successes"] else 0.0)
    lanes = [e["lane"] for e in events if e.get("lane")]
    stats["lanes_used"] = len(set(lanes))
    stats["lane_concentration"] = (max((lanes.count(l) for l in set(lanes)),
                                       default=0) / len(lanes) if lanes else 0.0)

    # --- retune: small, bounded, and explained ---------------------------
    changes = []
    H = state["hormones"]

    def nudge_sens(name, delta, why):
        old = H[name]["sensitivity"]
        new = en.clamp(old + en.clamp(delta, -MAX_STEP_SENS, MAX_STEP_SENS),
                       en.SENS_MIN, en.SENS_MAX)
        if abs(new - old) > 1e-9:
            H[name]["sensitivity"] = round(new, 3)
            changes.append(f"{name} sensitivity {old:.2f} -> {new:.2f} ({why})")

    def nudge_setpoint(name, delta, why):
        lo, hi = SETPOINT_BANDS[name]
        old = H[name]["set_point"]
        new = en.clamp(old + en.clamp(delta, -MAX_STEP_SETPOINT,
                                      MAX_STEP_SETPOINT), lo, hi)
        if abs(new - old) > 1e-9:
            H[name]["set_point"] = round(new, 2)
            changes.append(f"{name} set point {old:.1f} -> {new:.1f} ({why})")

    if stats["events"]:
        if stats["failure_rate"] >= 0.4:
            nudge_sens("cortisol", +MAX_STEP_SENS,
                       "high failure rate — hear stress sooner")
            nudge_setpoint("cortisol", +1.0,
                           "high failure rate — recovery should trigger earlier")
        if stats["repeat_win_share"] >= 0.5 and stats["successes"] >= 3:
            nudge_sens("dopamine", -MAX_STEP_SENS,
                       "same-class wins dominating — deepen tolerance")
        if stats["successes"] >= 3 and stats["failure_rate"] < 0.25:
            nudge_setpoint("serotonin", +1.0,
                           "steady landing streak — patience is paying off")
        if stats["stalls"] >= 2:
            nudge_setpoint("melatonin", +1.0,
                           "repeated stalls — fatigue pressure should bite sooner")
        if stats["approvals"] >= 2:
            nudge_sens("oxytocin", +MAX_STEP_SENS,
                       "approvals are flowing — weight trust signals a bit more")

    lessons = propose_lessons(stats)
    promoted = []
    if not dry_run:
        if changes:
            en.save_state(state)
        promoted = update_lessons(lessons, dream_no)
        entry = [f"\n## Dream {dream_no} — {now_iso()}"
                 + (" (dry run)" if dry_run else ""),
                 f"Replayed {stats['events']} events "
                 f"({stats['successes']} successes, {stats['failures']} failures, "
                 f"{stats['stalls']} stalls, {stats['approvals']} approvals)."]
        entry.append("Tuning: " + ("; ".join(changes) if changes
                                   else "no parameter moved (within bounds / no signal)."))
        entry.append("Lesson: " + lessons[0])
        if promoted:
            entry.append("Promoted to standing rule: " + "; ".join(promoted))
        with open(JOURNAL, "a", encoding="utf-8") as fh:
            fh.write("\n".join(entry) + "\n")
        # Watermark = the log's actual current length (correct both
        # normally and after an F-08 truncation reset).
        dstate["events_consumed"] = len(_event_lines())
        dstate["dream_count"] = dream_no
        dstate["last_dream"] = now_iso()
        tmp = f"{DREAM_STATE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(dstate, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, DREAM_STATE)

    print(f"dream {dream_no}: replayed {stats['events']} events "
          f"(success {stats['successes']}, fail {stats['failures']}, "
          f"stall {stats['stalls']}, approval {stats['approvals']})")
    print("tuning: " + ("; ".join(changes) if changes else "none"))
    print("lesson: " + lessons[0])
    if promoted:
        print("PROMOTED: " + "; ".join(promoted))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dream.py")
    ap.add_argument("--dry-run", action="store_true",
                    help="replay and report, change nothing")
    args = ap.parse_args(argv)
    with en.state_lock():
        return dream(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
