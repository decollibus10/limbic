#!/usr/bin/env python3
"""LIMBIC demo scenario — boredom / tolerance flip.

Throwaway demo: a familiar, low-novelty task (inbox-filing-batch) starts
out winning on raw value, but every success decays its per-class dopamine
tolerance (and its filing prediction is chronically under-predicted, so
the surprise payout shrinks visibly too). Meanwhile dopamine stays high
enough that the novelty term for deep-research-dive keeps climbing.
At some round the ranking should flip: deep-research-dive becomes #1.

This script NEVER touches the live state. It monkeypatches
endocrine.STATE_PATH / endocrine.EVENTS_PATH to files inside demo/
BEFORE any load/save, and starts from a fresh default state.

lane=None everywhere ON PURPOSE: per-lane trust would be divided by
effort in score_task and distort the comparison; the demo isolates the
tolerance/dopamine mechanic.

Run:  python3 scenario.py [--iterations N]
Writes: demo/boredom-trace.txt (and demo/hormones.json / demo/events.jsonl)
Prints: the flip round (or NO FLIP) to stdout.
"""

import argparse
import json
import os
import sys

# ---------------------------------------------------------------------------
# PARAMS — all tunable numbers live here (Lane B may retune these).
# ---------------------------------------------------------------------------
PARAMS = {
    "rounds": 16,
    # Candidate pool — use exactly this starting data.
    "candidates": [
        {"name": "inbox-filing-batch", "lane": None, "task_class": "filing",
         "value": 20, "novelty": 0.0, "effort": 1},
        {"name": "deep-research-dive", "lane": None, "task_class": "research",
         "value": 34, "novelty": 1.0, "effort": 2},
        {"name": "triage-support-queue", "lane": None, "task_class": "triage",
         "value": 26, "novelty": 0.3, "effort": 2},
        {"name": "typo-level-bugfix", "lane": None, "task_class": "quickfix",
         "value": 12, "novelty": 0.1, "effort": 1},
    ],
    # Predicted value used when a task is picked:
    #   filing -> 15 (a small chronic under-prediction, surprise +5, so the
    #                 tolerance decay shows up in the actual payout)
    #   every other class -> predicted = its value (surprise 0)
    "filing_predicted": 15,
    "other_predicted": "value",  # sentinel: predicted = candidate's value
}
# ---------------------------------------------------------------------------

DEMO_DIR = os.path.dirname(os.path.abspath(__file__))
HARNESS_DIR = os.path.dirname(DEMO_DIR)
if HARNESS_DIR not in sys.path:
    sys.path.insert(0, HARNESS_DIR)

import endocrine  # noqa: E402

# Monkeypatch state/event paths to the throwaway demo files BEFORE any
# load/save happens.
endocrine.STATE_PATH = os.path.join(DEMO_DIR, "hormones.json")
endocrine.EVENTS_PATH = os.path.join(DEMO_DIR, "events.jsonl")

TRACE_PATH = os.path.join(DEMO_DIR, "boredom-trace.txt")


def predicted_for(task):
    """Predicted value for a picked task, per PARAMS."""
    if task["task_class"] == "filing":
        return PARAMS["filing_predicted"]
    return task["value"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--iterations", type=int, default=1,
                    help="honest retune count stamped into the trace header")
    args = ap.parse_args(argv)

    # Fresh default state: delete any previous demo state/events, then let
    # load_state() create a fresh default at the patched paths.
    for path in (endocrine.STATE_PATH, endocrine.EVENTS_PATH):
        if os.path.exists(path):
            os.remove(path)

    rounds = PARAMS["rounds"]
    candidates = PARAMS["candidates"]

    lines = []
    lines.append("LIMBIC demo — boredom / tolerance flip scenario")
    lines.append("=" * 60)
    lines.append("")
    lines.append("Scenario: each round, score all candidates under the current")
    lines.append("endocrine state, take the #1 pick, and fire a task_success")
    lines.append("event for it. inbox-filing-batch starts ahead, but repeated")
    lines.append("filing successes decay the filing tolerance factor (x0.82 per")
    lines.append("success, floor 0.25), shrinking its measured dopamine payout;")
    lines.append("filing is also chronically under-predicted (predicted 15 vs")
    lines.append("value 20, surprise +5). As dopamine stays up, the novelty term")
    lines.append("for deep-research-dive (novelty 1.0) rises, until the ranking")
    lines.append("flips and deep-research-dive becomes the pick.")
    lines.append("")
    lines.append("PARAMS:")
    lines.append(json.dumps(PARAMS, indent=2))
    lines.append("")
    lines.append("Isolation note: lane=None everywhere ON PURPOSE — per-lane")
    lines.append("trust would be divided by effort in score_task and distort")
    lines.append("the comparison; the demo isolates the tolerance/dopamine")
    lines.append("mechanic.")
    lines.append("")
    lines.append(f"iterations: {args.iterations}")
    lines.append("")

    flip_round = None
    flip_dopamine = None  # dopamine level at recommendation time, flip round
    filing_payouts = []   # measured dopamine payouts, in pick order

    for round_no in range(1, rounds + 1):
        state = endocrine.load_state()
        endocrine.apply_tick(state)

        # Levels / tolerance at recommendation time (before the event).
        dopamine = state["hormones"]["dopamine"]["level"]
        serotonin = state["hormones"]["serotonin"]["level"]
        cortisol = state["hormones"]["cortisol"]["level"]
        filing_tol_before = state["tolerance"].get("filing", 1.0)

        # Score ALL candidates and rank descending.
        scored = []
        for task in candidates:
            score, _why = endocrine.score_task(state, task)
            scored.append((score, task))
        scored.sort(key=lambda item: -item[0])

        pick_score, pick = scored[0]
        predicted = predicted_for(pick)

        # Measure the pick's ACTUAL dopamine payout from state.
        dopamine_before = state["hormones"]["dopamine"]["level"]
        notes = endocrine.apply_event(
            state, "task_success", lane=None,
            task_class=pick["task_class"], value=pick["value"],
            predicted=predicted)
        dopamine_after = state["hormones"]["dopamine"]["level"]
        payout = dopamine_after - dopamine_before
        filing_tol_after = state["tolerance"].get("filing", 1.0)

        endocrine.log_event("task_success", None, pick["task_class"],
                            pick["value"], predicted, notes)
        endocrine.save_state(state)

        is_flip = (flip_round is None
                   and pick["name"] == "deep-research-dive")
        if is_flip:
            flip_round = round_no
            flip_dopamine = dopamine

        if pick["task_class"] == "filing":
            filing_payouts.append(payout)

        # --- trace for this round ---
        lines.append(f"Round {round_no}")
        lines.append(
            f"  dopamine {dopamine:.1f} | serotonin {serotonin:.1f} | "
            f"cortisol {cortisol:.1f} | filing tolerance {filing_tol_before:.2f}")
        lines.append("  ranked:")
        for rank, (score, task) in enumerate(scored, 1):
            lines.append(
                f"    {rank}. {task['name']} [{task['task_class']}] "
                f"score {score:.2f}")
        lines.append(f"  pick: {pick['name']}")
        if pick["task_class"] == "filing":
            lines.append(
                f"  filing dopamine payout: +{payout:.2f} | "
                f"filing tolerance after event: {filing_tol_after:.2f}")
        if is_flip:
            lines.append(
                f"*** FLIP: round {round_no} — pick changed from "
                f"inbox-filing-batch to deep-research-dive ***")
        lines.append("")

    if flip_round is None:
        lines.append("*** NO FLIP in 16 rounds ***")
        lines.append("")

    # --- footer summary ---
    lines.append("-" * 60)
    lines.append("Summary")
    if filing_payouts:
        lines.append(
            f"  filing payout on first pick: +{filing_payouts[0]:.2f}")
        lines.append(
            f"  filing payout on last pick: +{filing_payouts[-1]:.2f}")
    else:
        lines.append("  filing payout on first pick: n/a (filing never picked)")
        lines.append("  filing payout on last pick: n/a (filing never picked)")
    if flip_round is not None:
        lines.append(f"  flip round: {flip_round}")
        lines.append(
            f"  dopamine level at flip round: {flip_dopamine:.1f}")
    else:
        lines.append("  flip round: none")
        lines.append("  dopamine level at flip round: n/a")
    lines.append("")

    with open(TRACE_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))

    if flip_round is not None:
        print(f"FLIP: round {flip_round}")
    else:
        print("NO FLIP")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
