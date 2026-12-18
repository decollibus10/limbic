#!/usr/bin/env python3
"""LIMBIC pharmacology test — the five required evidences, with numbers.

Runs the REAL engine (endocrine.apply_tick, which post-integration calls
pharma.apply_pharma_tick) against throwaway state: LIMBIC_STATE_DIR is a
temp dir and every scenario starts from an in-memory default_state() on
a fake clock. Live hormones.json / events.jsonl are never touched.

  (a) caffeine suppresses fatigue across ticks, then a withdrawal dip
      appears after it clears
  (b) nicotine: shrinking spikes (tolerance) + a craving sag between
      doses
  (c) stimulant crash lands dopamine BELOW its pre-dose baseline
  (d) SSRI: ~zero acute change, measurable serotonin set-point drift
      over a long run (+ discontinuation noise after stopping)
  (e) alcohol drops verification depth; rebound cortisol overshoots
      above baseline next cycle (hangxiety)
  plus interactions: stimulant x MANIA surge drain + cortisol ceiling,
  caffeine x melatonin receptor competition, placebo as control.

Output is printed to stdout; the runner captures it to
demo/pharma-test-output.txt.
"""

import json
import os
import random
import sys
import tempfile
from datetime import datetime, timedelta, timezone

os.environ["LIMBIC_STATE_DIR"] = tempfile.mkdtemp(
    prefix="limbic-pharma-test-")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import endocrine as en  # noqa: E402
import pharma as ph  # noqa: E402

START = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
RESULTS = []


def check(tag, cond, detail):
    RESULTS.append((tag, bool(cond)))
    print(f"  [{'PASS' if cond else 'FAIL'}] {tag}: {detail}")


def fresh():
    st = en.default_state()
    st["last_tick"] = START.isoformat(timespec="seconds")
    return st, [START]  # (state, mutable clock)


def step(st, clock, hours):
    clock[0] = clock[0] + timedelta(hours=hours)
    en.apply_tick(st, at=clock[0])


def lvl(st, name):
    return st["hormones"][name]["level"]


def comp(st, name):
    return st["pharma"]["compounds"][name]


def main():
    print("=" * 70)
    print("LIMBIC PHARMACOLOGY TEST — throwaway state, fake clock")
    print(f"state dir: {os.environ['LIMBIC_STATE_DIR']} (live state "
          f"untouched)")
    print("=" * 70)

    # ------------------------------------------------------------------
    print("\n(a) CAFFEINE — fatigue suppressed on board, withdrawal after")
    arms = {}
    for label, dosed in (("control", False), ("caffeine", True)):
        st, clock = fresh()
        for h in range(10):
            if dosed and h in (0, 3, 6):
                ph.dose(st, "caffeine", 1.0, at=clock[0])
            en.pulse(st, "melatonin", 3.0)   # fatigue input (stall-like)
            step(st, clock, 1.0)
        arms[label] = (st, clock)
        print(f"  {label:<9} melatonin after 10h of fatigue input: "
              f"{lvl(st, 'melatonin'):.1f}")
    mel_c = lvl(arms["control"][0], "melatonin")
    mel_x = lvl(arms["caffeine"][0], "melatonin")
    check("a1", mel_x < mel_c - 8,
          f"caffeine held melatonin at {mel_x:.1f} vs control {mel_c:.1f} "
          f"under identical fatigue input")
    st, clock = arms["caffeine"]
    cort_start = lvl(st, "cortisol")
    wd_seen, cort_peak, dopa_min, expl_min = False, cort_start, 99.0, 9.9
    for _ in range(30):
        step(st, clock, 1.0)
        cs = comp(st, "caffeine")
        if cs["in_withdrawal"]:
            wd_seen = True
            cort_peak = max(cort_peak, lvl(st, "cortisol"))
            dopa_min = min(dopa_min, lvl(st, "dopamine"))
            expl_min = min(expl_min,
                           en.derived_knobs(st)["exploration_bonus"])
    print(f"  clearance: withdrawal fired={wd_seen}, cortisol peaked "
          f"{cort_peak:.1f} (from {cort_start:.1f}), dopamine dipped to "
          f"{dopa_min:.1f}, exploration_bonus to {expl_min:.3f}")
    check("a2", wd_seen, "withdrawal window opened after clearance "
          f"(dependence {comp(st, 'caffeine')['dependence']:.2f})")
    check("a3", cort_peak > cort_start + 2,
          f"withdrawal cortisol bump {cort_start:.1f} -> {cort_peak:.1f}")
    check("a4", dopa_min < 48 and expl_min < 0.12,
          f"withdrawal dip: dopamine {dopa_min:.1f}, exploration "
          f"{expl_min:.3f} (baseline 0.167) — the headache")
    ev_path = os.path.join(os.environ["LIMBIC_STATE_DIR"], "events.jsonl")
    wd_logged = 0
    if os.path.exists(ev_path):
        with open(ev_path) as fh:
            wd_logged = sum(1 for line in fh
                            if json.loads(line)["type"] == "withdrawal")
    check("a5", wd_logged >= 1,
          f"pharma tick logged {wd_logged} withdrawal event(s) to "
          f"events.jsonl")

    # ------------------------------------------------------------------
    print("\n(b) NICOTINE — tolerance shrinks the spike, craving sags "
          "between doses")
    st, clock = fresh()
    spikes, troughs, craving_seen = [], [], False
    for k in range(6):
        before = lvl(st, "dopamine")
        ph.dose(st, "nicotine", 1.0, at=clock[0])
        spikes.append(lvl(st, "dopamine") - before)
        step(st, clock, 1.0)
        troughs.append(lvl(st, "dopamine"))
        craving_seen = craving_seen or comp(st, "nicotine")["craving"]
    print("  per-dose dopamine spikes: "
          + " -> ".join(f"{s:+.2f}" for s in spikes))
    print("  between-dose troughs:     "
          + " -> ".join(f"{t:.1f}" for t in troughs))
    print(f"  tolerance factor after 6 doses: "
          f"{comp(st, 'nicotine')['tolerance_factor']:.3f}, dependence "
          f"{comp(st, 'nicotine')['dependence']:.2f}, craving seen: "
          f"{craving_seen}, seeking_pressure "
          f"{ph.effect_summary(st)['seeking_pressure']:.2f}")
    check("b1", all(spikes[i] > spikes[i + 1] for i in range(5)),
          f"spikes strictly shrinking ({spikes[0]:+.2f} -> "
          f"{spikes[-1]:+.2f})")
    check("b2", comp(st, "nicotine")["tolerance_factor"] < 0.35,
          f"tolerance factor "
          f"{comp(st, 'nicotine')['tolerance_factor']:.3f} (fastest in "
          f"the formulary)")
    check("b3", craving_seen and troughs[-1] < troughs[0] - 1.5,
          f"craving sag: trough {troughs[0]:.1f} -> {troughs[-1]:.1f} "
          f"while baseline is 50")

    # ------------------------------------------------------------------
    print("\n(c) FOCUS (stimulant) — the crash undershoots baseline")
    st, clock = fresh()
    base = lvl(st, "dopamine")
    ph.dose(st, "focus", 2.0, at=clock[0])
    peak, crash_min, debt_peak = base, 999.0, 0.0
    for i in range(48):
        step(st, clock, 0.25)
        debt_peak = max(debt_peak, comp(st, "focus")["crash_debt"])
        if i < 16:
            peak = max(peak, lvl(st, "dopamine"))
        elif comp(st, "focus")["conc"] < 0.25:
            crash_min = min(crash_min, lvl(st, "dopamine"))
    print(f"  baseline {base:.1f} -> peak {peak:.1f} -> crash floor "
          f"{crash_min:.1f} (crash debt peaked {debt_peak:.1f})")
    check("c1", peak > 65, f"dopamine peaked at {peak:.1f}")
    check("c2", crash_min < base - 3,
          f"crash landed dopamine at {crash_min:.1f}, BELOW the "
          f"pre-dose baseline {base:.1f}")

    # ------------------------------------------------------------------
    print("\n(d) SERTRALINE (SSRI) — no acute effect, slow set-point "
          "drift")
    st, clock = fresh()
    start = {n: lvl(st, n) for n in start_hormones(st)}
    ph.dose(st, "sertraline", 1.0, at=clock[0])
    step(st, clock, 1.0)
    acute = max(abs(lvl(st, n) - start[n]) for n in start)
    print(f"  max acute level change 1h after first dose: {acute:.2f}")
    check("d1", acute <= 1.5, f"acute change {acute:.2f} (nothing "
          f"happens at first — that is the point)")
    sp0 = st["hormones"]["serotonin"]["set_point"]
    for _day in range(14):
        ph.dose(st, "sertraline", 1.0, at=clock[0])
        for _h in range(24):
            step(st, clock, 1.0)
    sp1 = st["hormones"]["serotonin"]["set_point"]
    shift = comp(st, "sertraline")["ssri_shift"]
    mult = ph.effect_summary(st)["cortisol_reactivity_mult"]
    print(f"  after 14 days of daily doses: serotonin set point "
          f"{sp0:.1f} -> {sp1:.1f} (shift +{shift:.1f}), level "
          f"{lvl(st, 'serotonin'):.1f}, cortisol reactivity x{mult:.2f}")
    check("d2", sp1 - sp0 >= 8,
          f"set point drifted +{sp1 - sp0:.1f} over the long run")
    check("d3", mult <= 0.70,
          f"cortisol reactivity blunted to x{mult:.2f}")
    noise_seen = False
    for _ in range(24):  # up to 6 more days, undosed
        step(st, clock, 6.0)
        if any(abs(hh["sensitivity"] - 1.0) > 0.01
               for hh in st["hormones"].values()):
            noise_seen = True
            break
    check("d4", noise_seen,
          "discontinuation sensitivity noise appeared after stopping "
          "sustained use")

    # ------------------------------------------------------------------
    print("\n(e) ALCOHOL — verification depth drops, hangxiety overshoots")
    st, clock = fresh()
    cort0 = lvl(st, "cortisol")
    depth0 = ph.effect_summary(st)["verification_depth"]
    ph.dose(st, "alcohol", 2.0, at=clock[0])
    depth_min, cort_min, cort_after = 9.9, 999.0, -1.0
    for i in range(40):
        step(st, clock, 0.25)
        t = (i + 1) * 0.25
        if t <= 3.0:
            depth_min = min(depth_min,
                            ph.effect_summary(st)["verification_depth"])
            cort_min = min(cort_min, lvl(st, "cortisol"))
        if t >= 3.5:
            cort_after = max(cort_after, lvl(st, "cortisol"))
    print(f"  verification depth {depth0:.1f} -> {depth_min:.1f} on "
          f"board; cortisol {cort0:.1f} -> {cort_min:.1f} drinking, "
          f"then {cort_after:.1f} after clearance")
    check("e1", depth_min <= 1.2,
          f"verification depth fell to {depth_min:.1f} (from "
          f"{depth0:.1f})")
    check("e2", cort_min < cort0 - 3,
          f"cortisol suppressed to {cort_min:.1f} while drinking")
    check("e3", cort_after > cort0 + 3,
          f"rebound overshoot: cortisol {cort_after:.1f} vs baseline "
          f"{cort0:.1f} — the hangxiety, on schedule")

    # ------------------------------------------------------------------
    print("\n(interactions)")
    st, clock = fresh()
    st["modes"]["mania"] = {
        "active": True, "intensity": 80,
        "activated_at": START.isoformat(timespec="seconds"),
        "expires_at": (START + timedelta(hours=2)).isoformat(
            timespec="seconds"),
        "cooldown_until": None, "events_used": 0}
    ph.dose(st, "focus", 1.0, at=clock[0])
    step(st, clock, 0.5)
    drain = ph.effect_summary(st)["surge_drain_multiplier"]
    en.apply_event(st, "task_success", lane="ember", task_class="probe",
                   value=10, predicted=10)
    used = st["modes"]["mania"]["events_used"]
    print(f"  stimulant x MANIA: drain x{drain:.2f}; one outcome event "
          f"consumed {used} budget (not 1)")
    check("i1", drain > 1.5 and used >= 2,
          f"surge budget drains faster on a stimulant (x{drain:.2f})")
    st2, _clock2 = fresh()
    st2["modes"]["mania"] = dict(st["modes"]["mania"], events_used=0)
    st2["hormones"]["cortisol"]["level"] = 90.0
    en.apply_event(st2, "task_success", lane="ember", task_class="probe",
                   value=10, predicted=10)
    ended = (not st2["modes"]["mania"]["active"]
             and st2.get("mania_cooldown_until"))
    check("i2", bool(ended),
          "cortisol ceiling (90 >= 85) ended the surge into cooldown — "
          "the ceiling is still hard-enforced on stimulants")

    mel = {}
    for label, caf in (("melatonin only", 0.0), ("melatonin + caffeine",
                                                  2.0)):
        st, clock = fresh()
        ph.dose(st, "melatonin", 1.0, at=clock[0])
        if caf:
            ph.dose(st, "caffeine", caf, at=clock[0])
        step(st, clock, 1.0)
        mel[label] = lvl(st, "melatonin")
    print(f"  receptor competition: melatonin {mel['melatonin only']:.1f} "
          f"solo vs {mel['melatonin + caffeine']:.1f} with caffeine "
          f"aboard")
    check("i3", mel["melatonin + caffeine"] < mel["melatonin only"] - 5,
          "caffeine wins the fatigue receptor by concentration")

    st, clock = fresh()
    before = {n: lvl(st, n) for n in start_hormones(st)}
    ph.dose(st, "placebo", 1.0, at=clock[0], rng=random.Random(7))
    moved = max(abs(lvl(st, n) - before[n]) for n in before)
    note = ph.effect_summary(st)["placebo_note"]
    print(f"  placebo: max level movement {moved:.2f}; note: {note}")
    check("i4", moved <= 2.0 and bool(note),
          "placebo = belief nudge only, recorded for the dream journal")

    # ------------------------------------------------------------------
    print("\n" + "=" * 70)
    failed = [t for t, ok in RESULTS if not ok]
    if failed:
        print(f"RESULT: {len(failed)} CHECK(S) FAILED: {failed}")
        return 1
    print(f"RESULT: ALL {len(RESULTS)} PHARMA CHECKS PASSED "
          f"(a-e + interactions)")
    print("=" * 70)
    return 0


def start_hormones(st):
    return list(st["hormones"].keys())


if __name__ == "__main__":
    raise SystemExit(main())
