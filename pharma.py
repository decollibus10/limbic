#!/usr/bin/env python3
"""LIMBIC pharmacology — simulated compounds for the endocrine layer.

A dosing layer on top of the hormone engine. Compounds are pure state
math — dose-response, pharmacokinetics (absorption -> peak -> elimination
by half-life), tolerance, dependence, withdrawal — computed on the same
tick clock as the hormones. Nothing here is a real substance; it is a
model of how a body *would* push the fleet's signals around, with the
same design rule as the modes layer: every effect is bounded, every
consequence (crash, rebound, craving, withdrawal) is automatic in code
and never optional.

The formulary lives in compounds.json (parameters + profiles). The
mechanics live here. This module never imports endocrine.py (no circular
import): endocrine.py wires pharma into its tick, its event taxonomy,
and its state/recommend output. Standalone, the CLI can dose and inspect
against any state dir (LIMBIC_STATE_DIR / GLAND_STATE_DIR, same
convention as endocrine.py):

  pharma.py compounds
  pharma.py dose <compound> [amount]
  pharma.py tick [hours]        (pharma clock only; hormone set-point
                                 decay stays endocrine.py's job)

State owned by this module (inside hormones.json):
  state["pharma"] = {
    "compounds": {name: {depot, conc, doses_taken, tolerance_factor,
                         dependence, crash_debt, rebound_debt,
                         was_active, in_withdrawal,
                         withdrawal_hours_left, ssri_shift,
                         ssri_sustained_h, discontinuation_hours_left,
                         noise_index, craving, last_dose_at}},
    "last_tick": ISO ts,
    "last_placebo_note": str or None,
  }
"""

import argparse
import contextlib
import json
import math
import os
import random
import sys
import uuid
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:
    fcntl = None

HERE = os.path.dirname(os.path.abspath(__file__))
FORMULARY_PATH = os.path.join(HERE, "compounds.json")
STATE_DIR = (os.environ.get("LIMBIC_STATE_DIR")
             or os.environ.get("GLAND_STATE_DIR") or HERE)
STATE_PATH = os.path.join(STATE_DIR, "hormones.json")
EVENTS_PATH = os.path.join(STATE_DIR, "events.jsonl")

LEVEL_MIN, LEVEL_MAX = 0.0, 100.0
SENS_MIN, SENS_MAX = 0.40, 1.60
SUBSTEP_H = 0.25          # PK integration step (tick-hours)
BASE_VERIFICATION_DEPTH = 3.0

HORMONES = ["dopamine", "cortisol", "serotonin", "adrenaline",
            "oxytocin", "testosterone", "melatonin"]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def load_formulary():
    with open(FORMULARY_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)["compounds"]


FORMULARY = load_formulary()


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
def default_compound_state():
    return {
        "depot": 0.0, "conc": 0.0, "doses_taken": 0,
        "tolerance_factor": 1.0, "dependence": 0.0,
        "crash_debt": 0.0, "rebound_debt": 0.0,
        "was_active": False, "in_withdrawal": False,
        "withdrawal_hours_left": 0.0,
        "ssri_shift": 0.0, "ssri_sustained_h": 0.0,
        "discontinuation_hours_left": 0.0, "noise_index": 0,
        "craving": False, "last_dose_at": None,
    }


def ensure_pharma(state):
    """Create/migrate state["pharma"]; returns the pharma sub-state."""
    ph = state.setdefault("pharma", {})
    comps = ph.setdefault("compounds", {})
    for name in FORMULARY:
        entry = comps.setdefault(name, default_compound_state())
        for k, v in default_compound_state().items():
            entry.setdefault(k, v)
    ph.setdefault("last_tick", None)
    ph.setdefault("last_placebo_note", None)
    return ph


SOFT_CAP, SOFT_FLOOR, SOFT_SCALE = 85.0, 15.0, 15.0


def compress_level(level):
    """Mirror of endocrine.compress_level (anti-saturation)."""
    if level > SOFT_CAP:
        excess = level - SOFT_CAP
        return SOFT_CAP + SOFT_SCALE * excess / (SOFT_SCALE + excess)
    if level < SOFT_FLOOR:
        deficit = SOFT_FLOOR - level
        return SOFT_FLOOR - SOFT_SCALE * deficit / (SOFT_SCALE + deficit)
    return level


def pulse(state, name, amount):
    """Hormone pulse scaled by receptor sensitivity (mirrors endocrine)."""
    h = state["hormones"][name]
    h["level"] = clamp(
        compress_level(h["level"] + amount * h["sensitivity"]),
        LEVEL_MIN, LEVEL_MAX)


def drift(state, name, rate_per_h, dt):
    """Continuous pressure on a level, unscaled (like set-point decay)."""
    h = state["hormones"][name]
    h["level"] = clamp(h["level"] + rate_per_h * dt, LEVEL_MIN, LEVEL_MAX)


def strength(cs, cdef):
    """Current effect strength: concentration x tolerance, capped."""
    return clamp(cs["conc"] * cs["tolerance_factor"], 0.0, 2.5)


# ---------------------------------------------------------------------------
# Dosing
# ---------------------------------------------------------------------------
def dose(state, name, amount=1.0, at=None, rng=None):
    """Administer a dose. Returns (ok, notes). Onset effects (melatonin
    spike, nicotine spike, placebo belief nudge) land immediately;
    everything else arrives through the PK in apply_pharma_tick."""
    at = at or datetime.now(timezone.utc)
    rng = rng if rng is not None else random.Random()
    if name not in FORMULARY:
        return False, [f"unknown compound {name!r}; formulary: "
                       f"{', '.join(sorted(FORMULARY))}"]
    cdef = FORMULARY[name]
    ph = ensure_pharma(state)
    cs = ph["compounds"][name]
    notes = []

    # F-15/F-06: a non-positive or non-finite amount is REFUSED, not
    # silently clamped into a real minimum dose.
    if not math.isfinite(float(amount)) or float(amount) <= 0:
        return False, [f"{name}: amount must be a positive finite "
                       f"number, got {amount!r} — dose refused"]
    amount = clamp(float(amount), 0.1, 3.0)
    cap = cdef["conc_cap"]
    if cs["conc"] >= cap:
        return False, [f"{name}: already at the concentration cap "
                       f"({cap:g}) — dose refused"]
    cs["depot"] += amount
    if cs["conc"] + cs["depot"] > cap:
        cs["depot"] = cap - cs["conc"]
        notes.append(f"{name}: dose trimmed to the concentration cap "
                     f"({cap:g})")
    cs["doses_taken"] += 1
    cs["last_dose_at"] = at.isoformat(timespec="seconds")
    # tolerance and dependence are charged at dosing time, automatically
    cs["tolerance_factor"] = max(
        cdef["tolerance_floor"],
        cs["tolerance_factor"] * cdef["tolerance_per_dose"])
    cs["dependence"] = clamp(
        cs["dependence"] + cdef["dependence_per_dose"], 0.0, 1.0)
    notes.append(f"{name} dosed x{amount:g} (dose #{cs['doses_taken']}, "
                 f"tolerance x{cs['tolerance_factor']:.2f}, "
                 f"dependence {cs['dependence']:.2f})")

    fx = cdef.get("fx", {})
    if "onset_melatonin" in fx:
        amt = fx["onset_melatonin"] * cs["tolerance_factor"]
        pulse(state, "melatonin", amt)
        notes.append(f"melatonin +{amt:.1f} (onset spike)")
    if "onset_dopamine" in fx:
        amt = fx["onset_dopamine"] * cs["tolerance_factor"]
        pulse(state, "dopamine", amt)
        notes.append(f"dopamine +{amt:.1f} (onset spike, "
                     f"x{cs['tolerance_factor']:.2f} tolerance)")
    if name == "placebo":
        target = rng.choice(HORMONES)
        nudge = fx.get("belief_nudge", 1.5) * rng.choice([-1.0, 1.0])
        pulse(state, target, nudge)
        note = (f"placebo administered — belief nudge only: "
                f"{target} {nudge:+.1f}. No pharmacology occurred. "
                f"(dose #{cs['doses_taken']})")
        ph["last_placebo_note"] = note
        notes.append(note)
    return True, notes


# ---------------------------------------------------------------------------
# Tick: pharmacokinetics + effects
# ---------------------------------------------------------------------------
def _pk_step(cs, cdef, dt):
    """One absorption/elimination substep (first-order both ways)."""
    if cs["depot"] > 0:
        moved = cs["depot"] * (1.0 - math.exp(-cdef["absorb_k_per_h"] * dt))
        cs["depot"] -= moved
        cs["conc"] += moved
    if cs["conc"] > 0:
        cs["conc"] *= 0.5 ** (dt / cdef["half_life_h"])
    cs["conc"] = clamp(cs["conc"], 0.0, cdef["conc_cap"])
    if cs["conc"] < 1e-4:
        cs["conc"] = 0.0


def _start_withdrawal(state, name, cs, cdef, events, at):
    cs["in_withdrawal"] = True
    cs["withdrawal_hours_left"] = cdef["withdrawal_hours"]
    wfx = cdef.get("withdrawal_fx", {})
    if "cortisol_onset" in wfx:
        pulse(state, "cortisol", wfx["cortisol_onset"])
    events.append({
        "ts": at.isoformat(timespec="seconds") if at else now_iso(),
        "type": "withdrawal", "compound": name,
        "notes": [f"{name} withdrawal: dependence "
                  f"{cs['dependence']:.2f}, window "
                  f"{cdef['withdrawal_hours']:g}h"],
    })


def apply_pharma_tick(state, hours, at=None, rng=None):
    """Advance every compound by `hours` tick-hours and apply effects to
    the hormone levels. Returns event dicts the caller should log
    (withdrawal / discontinuation onsets). Mirrors endocrine's tick: the
    caller owns set-point decay; pharma owns concentrations and drug
    pressure on the levels."""
    rng = rng if rng is not None else random.Random()
    ph = ensure_pharma(state)
    events = []
    hours = max(0.0, float(hours))
    if hours == 0:
        return events
    steps = max(1, int(math.ceil(hours / SUBSTEP_H)))
    dt = hours / steps

    for _ in range(steps):
        # --- PK for every compound first, then combined effects ---
        for name, cdef in FORMULARY.items():
            _pk_step(ph["compounds"][name], cdef, dt)
        s = {name: strength(ph["compounds"][name], cdef)
             for name, cdef in FORMULARY.items()}

        # --- fatigue receptor: melatonin compound vs caffeine/modafinil.
        # Winner takes the signal by concentration-weighted strength. ---
        mel_rate = (FORMULARY["melatonin"]["fx"]["melatonin_drift"]
                    * s["melatonin"])
        block = max(
            FORMULARY["caffeine"]["fx"]["melatonin_block"] * s["caffeine"],
            FORMULARY["modafinil"]["fx"]["melatonin_block"]
            * s["modafinil"])
        if mel_rate or block:
            drift(state, "melatonin", mel_rate - block, dt)
        if s["caffeine"]:
            drift(state, "adrenaline",
                  FORMULARY["caffeine"]["fx"]["adrenaline_drift"]
                  * s["caffeine"], dt)

        # --- focus (stimulant): up now, crash debt accrues silently ---
        cs = ph["compounds"]["focus"]
        fx = FORMULARY["focus"]["fx"]
        if s["focus"]:
            drift(state, "dopamine", fx["dopamine_drift"] * s["focus"], dt)
            drift(state, "adrenaline",
                  fx["adrenaline_drift"] * s["focus"], dt)
        if cs["conc"] >= 0.5:
            cs["crash_debt"] += cs["conc"] * fx["crash_accrual_per_h"] * dt
        elif cs["conc"] < 0.25 and cs["crash_debt"] > 0:
            release = min(cs["crash_debt"], fx["crash_release_per_h"] * dt)
            drift(state, "dopamine", -release / dt, dt)
            cs["crash_debt"] -= release

        # --- alcohol: calm now, rebound debt for later ---
        cs = ph["compounds"]["alcohol"]
        fx = FORMULARY["alcohol"]["fx"]
        if s["alcohol"]:
            drift(state, "cortisol", fx["cortisol_drift"] * s["alcohol"],
                  dt)
            drift(state, "testosterone",
                  fx["testosterone_drift"] * s["alcohol"], dt)
        if cs["conc"] >= 0.4:
            cs["rebound_debt"] += (cs["conc"] * fx["rebound_accrual_per_h"]
                                   * dt)
        elif (cs["conc"] < FORMULARY["alcohol"]["active_threshold"]
              and cs["rebound_debt"] > 0):
            release = min(cs["rebound_debt"],
                          fx["rebound_release_per_h"] * dt)
            drift(state, "cortisol", release / dt, dt)
            cs["rebound_debt"] -= release

        # --- nicotine craving loop: the sag between doses ---
        cs = ph["compounds"]["nicotine"]
        fx = FORMULARY["nicotine"]["fx"]
        cs["craving"] = (cs["conc"] < fx["craving_threshold"]
                         and cs["dependence"] >= fx["craving_min_dependence"])
        if cs["craving"]:
            drift(state, "dopamine",
                  fx["craving_dopamine_drift"] * cs["dependence"], dt)

        # --- sertraline: adaptation, not a pulse ---
        cs = ph["compounds"]["sertraline"]
        fx = FORMULARY["sertraline"]["fx"]
        if cs["conc"] >= FORMULARY["sertraline"]["active_threshold"]:
            cs["ssri_sustained_h"] += dt
            room = min(fx["setpoint_shift_cap"] - cs["ssri_shift"],
                       fx["setpoint_ceiling"]
                       - state["hormones"]["serotonin"]["set_point"])
            add = min(fx["setpoint_drift_per_h"] * dt, max(0.0, room))
            if add > 0:
                state["hormones"]["serotonin"]["set_point"] += add
                cs["ssri_shift"] += add
        elif (cs["ssri_shift"] >= fx["discontinuation_min_shift"]
              and cs["conc"] < 0.10
              and cs["discontinuation_hours_left"] <= 0
              and cs["ssri_sustained_h"] > 0):
            cs["discontinuation_hours_left"] = fx["discontinuation_hours"]
            cs["ssri_sustained_h"] = 0.0
            events.append({
                "ts": at.isoformat(timespec="seconds") if at else now_iso(),
                "type": "withdrawal", "compound": "sertraline",
                "notes": ["sertraline discontinuation: sensitivity noise "
                          f"for {fx['discontinuation_hours']:g}h after a "
                          f"+{cs['ssri_shift']:.1f} set-point adaptation"],
            })

        # --- per-compound activity flags + withdrawal windows ---
        for name, cdef in FORMULARY.items():
            cs = ph["compounds"][name]
            if cs["conc"] >= cdef["active_threshold"]:
                cs["was_active"] = True
            if (cs["was_active"] and not cs["in_withdrawal"]
                    and cdef["withdrawal_hours"] > 0
                    and cs["conc"] < cdef["active_threshold"]
                    and cs["dependence"] >= cdef["withdrawal_dependence"]):
                _start_withdrawal(state, name, cs, cdef, events, at)
            if cs["in_withdrawal"]:
                wfx = cdef.get("withdrawal_fx", {})
                for key, rate in wfx.items():
                    if key.endswith("_drift"):
                        drift(state, key[:-len("_drift")], rate, dt)
                cs["withdrawal_hours_left"] -= dt
                if cs["withdrawal_hours_left"] <= 0:
                    cs["in_withdrawal"] = False
                    cs["was_active"] = False
                    cs["withdrawal_hours_left"] = 0.0

        # --- sertraline discontinuation noise, per substep (F-17):
        # deterministic rotation so tests can reproduce it ---
        cs = ph["compounds"]["sertraline"]
        if cs["discontinuation_hours_left"] > 0:
            idx = cs["noise_index"]
            target = HORMONES[idx % len(HORMONES)]
            h = state["hormones"][target]
            factor = 1.10 if idx % 2 == 0 else 0.90
            h["sensitivity"] = clamp(h["sensitivity"] * factor,
                                     SENS_MIN, SENS_MAX)
            cs["noise_index"] = idx + 1
            cs["discontinuation_hours_left"] = max(
                0.0, cs["discontinuation_hours_left"] - dt)

    # (F-17: discontinuation noise is applied per substep inside the
    # loop above — one jitter per 0.25h of simulated time, so the
    # result no longer depends on how the caller slices the tick.)

    # --- slow recovery: tolerance returns, dependence fades ---
    for name, cdef in FORMULARY.items():
        cs = ph["compounds"][name]
        if cs["conc"] < cdef["active_threshold"]:
            cs["tolerance_factor"] = min(
                1.0, cs["tolerance_factor"]
                + cdef["tolerance_recovery_per_h"] * hours)
        cs["dependence"] = clamp(
            cs["dependence"] - cdef["dependence_decay_per_h"] * hours,
            0.0, 1.0)

    if at is not None:
        ph["last_tick"] = at.isoformat(timespec="seconds")
    return events


# ---------------------------------------------------------------------------
# Summary — the interface endocrine reads each tick
# ---------------------------------------------------------------------------
def effect_summary(state):
    """One snapshot of what the pharmacology is currently doing: active
    compounds, knob-level modifiers, and a one-line human summary."""
    ph = ensure_pharma(state)
    s = {name: strength(ph["compounds"][name], cdef)
         for name, cdef in FORMULARY.items()}
    block = max(FORMULARY["caffeine"]["fx"]["melatonin_block"]
                * s["caffeine"],
                FORMULARY["modafinil"]["fx"]["melatonin_block"]
                * s["modafinil"])
    ssri = ph["compounds"]["sertraline"]
    blunt = (1.0 - FORMULARY["sertraline"]["fx"]["cortisol_blunt_max"]
             * min(1.0, ssri["ssri_shift"]
                   / FORMULARY["sertraline"]["fx"]["setpoint_shift_cap"])
             ) if ssri["ssri_shift"] > 0 else 1.0
    mania_on = bool(((state.get("modes") or {}).get("mania") or {})
                    .get("active"))
    nic = ph["compounds"]["nicotine"]

    active = []
    tags = {}
    for name in FORMULARY:
        cs = ph["compounds"][name]
        if cs["conc"] > 0.01 or cs["in_withdrawal"] or cs["craving"]:
            active.append(name)
            t = []
            if cs["conc"] > 0.01:
                t.append(f"conc {cs['conc']:.2f}")
            if cs["in_withdrawal"]:
                t.append("WITHDRAWAL")
            if cs["craving"]:
                t.append("CRAVING")
            if cs["crash_debt"] > 0.5:
                t.append(f"crash debt {cs['crash_debt']:.0f}")
            if cs["rebound_debt"] > 0.5:
                t.append(f"rebound debt {cs['rebound_debt']:.0f}")
            tags[name] = t
    line_parts = [f"{n} ({', '.join(tags[n])})" for n in active]
    line = ("active: " + " · ".join(line_parts)) if line_parts \
        else "no active compounds"
    return {
        "active": active,
        "tags": tags,
        "line": line,
        "verification_depth": round(max(
            0.5, BASE_VERIFICATION_DEPTH
            + FORMULARY["alcohol"]["fx"]["verification_delta"]
            * s["alcohol"]), 2),
        "decision_noise": round(
            FORMULARY["alcohol"]["fx"]["decision_noise"] * s["alcohol"], 3),
        "exploration_delta": round(
            FORMULARY["focus"]["fx"]["exploration_delta"] * s["focus"], 3),
        "fatigue_blocked": block >= 2.0,
        "dream_pressure": round(
            state["hormones"]["melatonin"]["level"] / 100.0
            * (1.0 + 0.5 * s["melatonin"]), 3),
        "cortisol_reactivity_mult": round(blunt, 3),
        "surge_drain_multiplier": round(
            (1.0 + 1.0 * s["focus"]) if mania_on else 1.0, 2),
        "seeking_pressure": round(
            nic["dependence"] if nic["craving"] else 0.0, 3),
        "placebo_note": ph.get("last_placebo_note"),
    }


def describe_compounds(state):
    """Formulary + live per-compound state, for the CLI / state output."""
    ph = ensure_pharma(state)
    lines = []
    for name, cdef in FORMULARY.items():
        cs = ph["compounds"][name]
        bits = [f"conc {cs['conc']:.2f}", f"doses {cs['doses_taken']}",
                f"tol x{cs['tolerance_factor']:.2f}",
                f"dep {cs['dependence']:.2f}"]
        if cs["in_withdrawal"]:
            bits.append("WITHDRAWAL")
        if cs["craving"]:
            bits.append("CRAVING")
        lines.append(f"  {name:<11} hl {cdef['half_life_h']:>5g}h  "
                     f"{' | '.join(bits)}")
    return lines


# ---------------------------------------------------------------------------
# Standalone CLI (state files in STATE_DIR, same convention as endocrine)
# ---------------------------------------------------------------------------
def _load_state():
    if not os.path.exists(STATE_PATH):
        raise SystemExit(f"no hormones.json in {STATE_DIR} — run "
                         f"endocrine.py state first")
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as exc:
        # F-04: graceful, not a traceback — endocrine.py's load_state
        # quarantines + resets; point the operator at it.
        raise SystemExit(f"hormones.json in {STATE_DIR} is corrupt "
                         f"({exc}) — run endocrine.py state to "
                         f"quarantine it and reset")


def _save_state(state):
    tmp = f"{STATE_PATH}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, STATE_PATH)


@contextlib.contextmanager
def _state_lock():
    """Same lock file endocrine.py uses, so the two CLIs serialize
    against each other (F-03)."""
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(os.path.join(STATE_DIR, ".limbic.lock"),
                 os.O_CREAT | os.O_RDWR)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _finite_float(text):
    try:
        v = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(v):
        raise argparse.ArgumentTypeError(
            f"not a finite number: {text!r}")
    return v


def _log_events(events):
    if not events:
        return
    with open(EVENTS_PATH, "a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pharma.py", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dose")
    d.add_argument("compound", choices=sorted(FORMULARY))
    d.add_argument("amount", nargs="?", type=_finite_float, default=1.0)
    sub.add_parser("compounds")
    t = sub.add_parser("tick")
    t.add_argument("hours", nargs="?", type=_finite_float)
    args = ap.parse_args(argv)

    with _state_lock():
        return _main_locked(args)
    return 0


def _main_locked(args):
    state = _load_state()
    ensure_pharma(state)
    if args.cmd == "dose":
        ok, notes = dose(state, args.compound, args.amount)
        _save_state(state)
        if ok:
            # F-15 / SPEC: "Dosing is an event" — the standalone CLI
            # must append the same record the endocrine path does,
            # or the dream pass never sees standalone doses.
            with open(EVENTS_PATH, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "ts": now_iso(), "type": "dose", "lane": None,
                    "task_class": args.compound, "value": None,
                    "predicted": None, "notes": notes}) + "\n")
        for n in notes:
            print(n)
        return 0 if ok else 2
    if args.cmd == "compounds":
        for line in describe_compounds(state):
            print(line)
        print(effect_summary(state)["line"])
        return 0
    if args.cmd == "tick":
        hours = args.hours
        if hours is not None and hours < 0:
            print("tick hours must be >= 0", file=sys.stderr)
            return 2
        if hours is None:
            # F-01: the pharma clock is ph["last_tick"] — the field
            # apply_pharma_tick actually updates. The top-level
            # last_tick is endocrine's clock; using it here recomputed
            # the same interval on every standalone tick. Fall back
            # to it only before the first pharma tick ever ran.
            last = ensure_pharma(state).get("last_tick") \
                or state.get("last_tick")
            if last:
                last_dt = datetime.fromisoformat(last)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                hours = max(0.0, (datetime.now(timezone.utc)
                                  - last_dt).total_seconds() / 3600.0)
            else:
                hours = 0.0
        events = apply_pharma_tick(state, hours,
                                   at=datetime.now(timezone.utc))
        _save_state(state)
        _log_events(events)
        for ev in events:
            print(f"event {ev['type']}: " + "; ".join(ev["notes"]))
        print(f"pharma tick: {hours:.3f}h; "
              f"{effect_summary(state)['line']}")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
