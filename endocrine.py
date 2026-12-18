#!/usr/bin/env python3
"""LIMBIC — endocrine dispatch layer for the agent fleet.

Hormones are STATE that changes valuation, not rewards themselves.
Each signal has: a level (0-100), a set point, a decay rate, and a receptor
sensitivity (adaptive = tolerance). Events fire pulses; levels decay back
toward their set points over time. The derived "knobs" are what a
dispatcher (Ember) actually reads before spawning lanes.

Stdlib only. State lives next to this file:
  hormones.json  — current levels / set points / sensitivities / tolerance
  events.jsonl   — one JSON line per event (append-only)
  personas.json  — persona baselines + per-persona lane trust (modes.py)

The MODES layer (modes.py) adds selectively toggleable states — anxiety
(proactivity), ADHD + hyperfocus, MANIA (a railed surge), AUDITOR
(verification depth), SENTINEL (watchdog trust), LOW POWER
(conservation) — plus named personas, each with its own baseline and
trust table. Every mode has an intensity dial, a duration, and an
off-switch with a timer: a state is only a disorder without those.

The PHARMACOLOGY layer (pharma.py + compounds.json) adds simulated
compounds — caffeine, a stimulant ("focus"), an SSRI (sertraline),
melatonin, alcohol, nicotine, modafinil, and a placebo control — with
dose-response, pharmacokinetics (absorption -> peak -> elimination by
half-life), tolerance, dependence, and withdrawal computed on the same
tick. Dosing is an event: endocrine.py event dose --compound caffeine.

CLI:
  endocrine.py tick
  endocrine.py event <type> [--lane X] [--task-class Y] [--value N] [--predicted N]
  endocrine.py state
  endocrine.py recommend [candidates.json]      (or JSON on stdin)
  endocrine.py mode list | on <name> [--intensity N] [--for DURATION] | off <name>
  endocrine.py persona list | switch <name> | off

GLAND_STATE_DIR / LIMBIC_STATE_DIR env var relocates all state files
(tests use it to run the real CLI against throwaway state).
"""

import argparse
import contextlib
import json
import math
import os
import sys
import uuid
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:  # non-POSIX fallback: no locking
    fcntl = None

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = (os.environ.get("LIMBIC_STATE_DIR")
             or os.environ.get("GLAND_STATE_DIR") or HERE)
STATE_PATH = os.path.join(STATE_DIR, "hormones.json")
EVENTS_PATH = os.path.join(STATE_DIR, "events.jsonl")
PERSONAS_PATH = os.path.join(STATE_DIR, "personas.json")

sys.path.insert(0, HERE)
import modes as modes_mod  # noqa: E402
import pharma as pharma_mod  # noqa: E402

LEVEL_MIN, LEVEL_MAX = 0.0, 100.0
SENS_MIN, SENS_MAX = 0.40, 1.60          # receptor sensitivity hard bounds
TOL_MIN, TOL_MAX = 0.25, 1.00            # per-task-class payout factor bounds

# name -> (set point, decay per hour toward set point, starting sensitivity)
HORMONE_DEFS = {
    "dopamine":     (50.0, 6.0,  1.00),
    "cortisol":     (30.0, 5.0,  1.00),
    "serotonin":    (55.0, 3.0,  1.00),
    "adrenaline":   (10.0, 40.0, 1.00),
    "oxytocin":     (50.0, 2.0,  1.00),
    "testosterone": (45.0, 4.0,  1.00),
    "melatonin":    (20.0, 2.0,  1.00),
}

CORTISOL_CEILING = 85.0      # at/above -> recovery mode
MELATONIN_HIGH = 75.0        # at/above -> recovery mode (consolidate, don't start)

EVENT_TYPES = [
    "task_success", "task_failure", "user_approval", "stall",
    "blocker", "big_opportunity", "lane_landed", "lane_failed",
    # modes layer: cliff projection + bookkeeping (no direct pulses)
    "cliff_projected", "mode_on", "mode_off", "mode_expired",
    "persona_switch", "hyperfocus_on", "hyperfocus_off",
    # pharmacology layer: dosing is an event; withdrawal onsets are
    # fired by the pharma tick itself (apply_tick logs them)
    "dose", "withdrawal",
]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clamp(v, lo, hi):
    if isinstance(v, float) and math.isnan(v):
        return lo
    return max(lo, min(hi, v))


def finite_float(text):
    """argparse type: reject NaN/Inf at the CLI boundary (F-06)."""
    try:
        v = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"not a number: {text!r}")
    if not math.isfinite(v):
        raise argparse.ArgumentTypeError(f"not a finite number: {text!r}")
    return v


def parse_ts_aware(ts):
    """Parse an ISO timestamp, treating a naive stamp as UTC (F-21)."""
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@contextlib.contextmanager
def state_lock():
    """Serialize CLI commands against one state dir (F-03).

    The deployment model is concurrent supervisors logging events;
    without a lock the load->modify->save cycle loses updates. A
    simple flock on a lock file in the state dir is the pragmatic
    fix; library callers (tests, nerve's pulse) do not take it.
    """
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


def atomic_write_json(path, data):
    """Write JSON via a UNIQUE temp file + os.replace (F-03): a
    shared fixed .tmp name lets concurrent writers publish each
    other's half-written content."""
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def default_state():
    hormones = {}
    for name, (sp, decay, sens) in HORMONE_DEFS.items():
        hormones[name] = {
            "level": sp,
            "set_point": sp,
            "decay_per_hour": decay,
            "sensitivity": sens,
        }
    state = {
        "version": 1,
        "created_at": now_iso(),
        "last_tick": now_iso(),
        "hormones": hormones,
        # dopamine payout factor per task class (1.0 = full, decays with repeats)
        "tolerance": {},
        # oxytocin trust per lane (0-100) — the base table, used when no
        # persona is active; each persona keeps its own in personas.json
        "lane_trust": {},
        "event_count": 0,
        # --- MODES layer (modes.py) ---
        "modes": {},                    # name -> activation entry
        "active_persona": None,         # persona name or None
        "hyperfocus": None,             # {task_class, locked_at} or None
        "cliffs": [],                   # projected limits/deadlines
        "mania_cooldown_until": None,   # post-surge recovery window
    }
    # --- PHARMACOLOGY layer (pharma.py): compound registry state ---
    pharma_mod.ensure_pharma(state)
    return state


def load_state():
    if not os.path.exists(STATE_PATH):
        state = default_state()
        save_state(state)
        return state
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            raise ValueError("state is not a JSON object")
    except (json.JSONDecodeError, ValueError) as exc:
        # F-04: an empty/truncated/corrupt state file (killed writer,
        # full disk, F-03's old temp race) must not crash every
        # command. Quarantine it and start from defaults.
        quarantine = STATE_PATH + ".corrupt"
        try:
            os.replace(STATE_PATH, quarantine)
        except OSError:
            quarantine = "(could not quarantine)"
        print(f"warning: corrupt hormones.json ({exc}); quarantined "
              f"to {quarantine}, starting from default state",
              file=sys.stderr)
        state = default_state()
        save_state(state)
        return state
    # migrate: fill ANY missing top-level key from defaults (a
    # JSON-valid but partial state like {} used to die later with
    # KeyError on hormones/lane_trust/event_count/last_tick)
    for key, default in default_state().items():
        state.setdefault(key, default)
    # backfill any hormone entry / field a partial state lacks
    for name, (sp, decay, sens) in HORMONE_DEFS.items():
        entry = state["hormones"].setdefault(name, {
            "level": sp, "set_point": sp, "decay_per_hour": decay,
            "sensitivity": sens})
        entry.setdefault("level", sp)
        entry.setdefault("set_point", sp)
        entry.setdefault("decay_per_hour", decay)
        entry.setdefault("sensitivity", sens)
    # migrate states written before the PHARMACOLOGY layer existed
    pharma_mod.ensure_pharma(state)
    return state


def save_state(state):
    atomic_write_json(STATE_PATH, state)


# ---------------------------------------------------------------------------
# Personas: baselines + per-persona trust live in personas.json. A small
# mtime cache keeps score_task (called per candidate) from re-reading the
# file for every task.
# ---------------------------------------------------------------------------
_personas_cache = {"path": None, "mtime": None, "data": None}


def load_personas():
    try:
        mtime = os.path.getmtime(PERSONAS_PATH)
    except OSError:
        mtime = None
    if (_personas_cache["path"] == PERSONAS_PATH
            and _personas_cache["mtime"] == mtime
            and _personas_cache["data"] is not None):
        return _personas_cache["data"]
    data = modes_mod.load_personas(PERSONAS_PATH)
    try:
        mtime = os.path.getmtime(PERSONAS_PATH)
    except OSError:
        mtime = None
    _personas_cache.update(path=PERSONAS_PATH, mtime=mtime, data=data)
    return data


def save_personas(data):
    modes_mod.save_personas(PERSONAS_PATH, data)
    _personas_cache.update(path=PERSONAS_PATH, mtime=None, data=None)


def trust_table(state, personas=None):
    """The ACTIVE lane-trust table: the active persona's own table, or
    the base table when no persona is switched in. Trust never leaks
    between the two."""
    name = state.get("active_persona")
    if name:
        personas = personas if personas is not None else load_personas()
        entry = personas.get("personas", {}).get(name)
        if entry is not None:
            return entry["lane_trust"]
    return state["lane_trust"]


def set_trust(state, lane, value, personas=None):
    """Write trust into the active table; persists personas.json when a
    persona is active (the caller still saves hormones.json)."""
    name = state.get("active_persona")
    if name:
        personas = personas if personas is not None else load_personas()
        entry = personas.get("personas", {}).get(name)
        if entry is not None:
            entry["lane_trust"][lane] = value
            save_personas(personas)
            return
    state["lane_trust"][lane] = value


NO_HISTORY_PRIOR = 35.0   # stated prior for a task class with no history
# event types whose recorded `value` is a realized outcome usable as
# prediction history for its task class
PREDICTION_EVENT_TYPES = ("task_success", "lane_landed",
                          "task_failure", "lane_failed")


def class_value_history(events_path=None):
    """Per-task-class realized values from the event log:
    {task_class: [value, ...]} over outcome events that carry one."""
    path = EVENTS_PATH if events_path is None else events_path
    history = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return history
    for line in lines:
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("type") not in PREDICTION_EVENT_TYPES:
            continue
        val = rec.get("value")
        if val is None:
            continue
        try:
            val = float(val)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        cls = rec.get("task_class") or "generic"
        history.setdefault(cls, []).append(val)
    return history


def resolve_prediction(task_class, predicted=None):
    """Effective prediction + its source.

    Caller-supplied `predicted` is honored verbatim (source None).
    When it is missing, the prediction is SELF-COMPUTED — never the
    old silent default of predicted = value (which forced surprise
    to exactly +0.0): the per-task-class mean realized value from
    the event log, or the stated no-history prior (35, the prior
    documented in benchmark run 2) for a class with no history."""
    if predicted is not None:
        return float(predicted), None
    cls = task_class or "generic"
    vals = class_value_history().get(cls)
    if vals:
        return (sum(vals) / len(vals),
                f"self-computed: {cls} history mean over "
                f"{len(vals)} prior event(s)")
    return (NO_HISTORY_PRIOR,
            f"self-computed: no-history prior {NO_HISTORY_PRIOR:g} "
            f"(no prior {cls} events)")


SOFT_CAP, SOFT_FLOOR, SOFT_SCALE = 85.0, 15.0, 15.0


def compress_level(level):
    """Anti-saturation: pulses land whole in the mid-range, but any
    part of a pulse that would carry a level past SOFT_CAP (85) or
    below SOFT_FLOOR (15) is compressed by a rational asymptote —
    excess e lands as SCALE*e/(SCALE+e), which approaches the bound
    (100 / 0) but never reaches it. Repeated pulses near a bound get
    diminishing returns and converge below it, so dense event volume
    keeps differentiating between signals instead of pinning them."""
    if level > SOFT_CAP:
        excess = level - SOFT_CAP
        return SOFT_CAP + SOFT_SCALE * excess / (SOFT_SCALE + excess)
    if level < SOFT_FLOOR:
        deficit = SOFT_FLOOR - level
        return SOFT_FLOOR - SOFT_SCALE * deficit / (SOFT_SCALE + deficit)
    return level


def pulse(state, name, amount):
    """Apply a hormone pulse scaled by receptor sensitivity, with
    the result compressed near the level bounds (see compress_level).

    Pharmacology hook: sustained sertraline adaptation blunts cortisol
    REACTIVITY — positive cortisol pulses land softer while the SSRI
    set-point shift persists."""
    if name == "cortisol" and amount > 0 and state.get("pharma"):
        amount *= pharma_mod.effect_summary(state)[
            "cortisol_reactivity_mult"]
    h = state["hormones"][name]
    h["level"] = clamp(
        compress_level(h["level"] + amount * h["sensitivity"]),
        LEVEL_MIN, LEVEL_MAX)


def apply_tick(state, at=None):
    """Decay every level toward its EFFECTIVE set point (base + persona
    offsets + active-mode offsets) based on elapsed real time. Also the
    housekeeping pass: modes auto-expire here (every command ticks, so
    every command enforces durations) and dead cliffs are pruned."""
    at = at or datetime.now(timezone.utc)
    last = parse_ts_aware(state["last_tick"])
    hours = max(0.0, (at - last).total_seconds() / 3600.0)
    if hours > 0:
        personas = load_personas() if state.get("active_persona") else None
        eff = modes_mod.effective_set_points(state, personas)
        for name, h in state["hormones"].items():
            gap = eff[name] - h["level"]
            step = math.copysign(min(abs(gap), h["decay_per_hour"] * hours), gap)
            h["level"] = clamp(h["level"] + step, LEVEL_MIN, LEVEL_MAX)
        # tolerance slowly washes out (novelty returns with time away)
        for cls in list(state["tolerance"]):
            state["tolerance"][cls] = clamp(
                state["tolerance"][cls] + 0.02 * hours, TOL_MIN, TOL_MAX)
    state["last_tick"] = at.isoformat(timespec="seconds")
    for note in modes_mod.process_expiries(state, at):
        log_event("mode_expired", None, None, None, None, [note])
        state["event_count"] = state.get("event_count", 0) + 1
    modes_mod.prune_cliffs(state, at)
    # pharmacology: concentrations + drug pressure advance on the
    # PHARMA clock (F-01): hours since pharma's own last_tick, not
    # endocrine's — a standalone `pharma.py tick` consumes its
    # interval there, and re-using endocrine's interval here would
    # apply the same PK interval twice.
    ph_last_raw = (state.get("pharma") or {}).get("last_tick")
    if ph_last_raw:
        try:
            ph_hours = max(0.0, (at - parse_ts_aware(ph_last_raw))
                           .total_seconds() / 3600.0)
        except ValueError:
            ph_hours = hours
    else:
        ph_hours = hours
    for ev in pharma_mod.apply_pharma_tick(state, ph_hours, at=at):
        log_event(ev["type"], None, ev.get("compound"), None, None,
                  ev["notes"])
        state["event_count"] = state.get("event_count", 0) + 1
    return hours


def recovery_mode(state):
    h = state["hormones"]
    return (h["cortisol"]["level"] >= CORTISOL_CEILING
            or h["melatonin"]["level"] >= MELATONIN_HIGH
            or modes_mod.mania_cooldown_active(state))


def derived_knobs(state):
    h = {k: v["level"] for k, v in state["hormones"].items()}
    personas = load_personas() if state.get("active_persona") else None
    ctx = modes_mod.mode_context(state, personas)
    pharm = pharma_mod.effect_summary(state)
    trust = trust_table(state, personas)
    lane_order = [lane for lane, _ in sorted(
        trust.items(), key=lambda kv: -kv[1])]
    # parallelism: base from hormones, then mode modifiers in priority
    # order — LOW POWER (safety) has the final word.
    cap = 1 + (h["testosterone"] / 100.0) * 4 - (h["cortisol"] / 100.0) * 2
    cap_ceiling = 5
    if ctx["adhd_f"] >= 0.5:
        cap += 1
    if ctx["mania"]:
        cap *= 2
        cap_ceiling = 10
    if ctx["lowpower"]:
        cap = 1
    knobs = {
        "recovery_mode": recovery_mode(state),
        "parallelism_cap": int(clamp(round(cap), 1, cap_ceiling)),
        "retry_persistence": int(clamp(round(
            1 + (h["serotonin"] / 100.0) * 3
            + (h["cortisol"] / 100.0) * 2), 1, 6)),
        "exploration_bonus": round(clamp(
            (h["dopamine"] - 40) / 60.0 + 0.5 * ctx["adhd_f"]
            + pharm["exploration_delta"], -0.3, 1.5), 3),
        "urgency": round(h["cortisol"] / 100.0, 3),
        "seeking": round(h["dopamine"] / 100.0, 3),
        "risk_appetite": round(h["testosterone"] / 100.0, 3),
        "lane_preference_order": lane_order,
        "lane_trust": {k: round(v, 1) for k, v in trust.items()},
        # --- modes layer ---
        "active_modes": ctx["active"],
        "persona": ctx["persona"],
        "verification_depth": ctx["verification_depth"],
        "hyperfocus": (ctx["hyperfocus"] or {}).get("task_class"),
        "live_cliffs": len(modes_mod.live_cliffs(state)),
        "mania_cooldown": ctx["mania_cooldown"],
        # --- pharmacology layer (pharma.py effect summary) ---
        "active_compounds": pharm["line"],
        "verification_capacity": pharm["verification_depth"],
        "decision_noise": pharm["decision_noise"],
        "fatigue_blocked": pharm["fatigue_blocked"],
        "cortisol_reactivity": pharm["cortisol_reactivity_mult"],
        "surge_drain_multiplier": pharm["surge_drain_multiplier"],
        "seeking_pressure": pharm["seeking_pressure"],
        "dream_pressure": pharm["dream_pressure"],
    }
    return knobs


OUTCOME_EVENTS = ("task_success", "task_failure", "user_approval", "stall",
                  "blocker", "big_opportunity", "lane_landed", "lane_failed",
                  "cliff_projected")
BOOKKEEPING_EVENTS = ("mode_on", "mode_off", "mode_expired",
                      "persona_switch", "hyperfocus_on", "hyperfocus_off")


def apply_event(state, etype, lane=None, task_class=None, value=None,
                predicted=None, hours_to_cliff=None, stakes=None,
                compound=None, amount=None):
    """Fire one event: hormone pulses + tolerance/trust bookkeeping.

    Returns the pulse notes (what moved and why) for logging/printing.
    Modes layer hooks: SENTINEL scales trust deltas and stall weight,
    ADHD tracks hyperfocus lock/release, cliff_projected registers a
    projected cliff and pre-raises cortisol, and MANIA's budget +
    cortisol-ceiling rails are checked after every outcome event.
    """
    notes = []
    value = 0.0 if value is None else float(value)
    predicted_supplied = predicted is not None
    predicted = value if predicted is None else float(predicted)
    for _label, _num in (("value", value), ("predicted", predicted),
                         ("hours", hours_to_cliff), ("stakes", stakes),
                         ("amount", amount)):
        if _num is not None and not math.isfinite(float(_num)):
            raise ValueError(f"{_label} must be a finite number")
    cls = task_class or "generic"
    personas = load_personas() if state.get("active_persona") else None
    ctx = modes_mod.mode_context(state, personas)
    sentinel_f = ctx["sentinel_f"]

    if etype in ("task_success", "lane_landed"):
        # Dopamine pays on SURPRISE: actual minus predicted, scaled by the
        # per-task-class tolerance factor so repeated identical wins pay less.
        # No caller prediction -> SELF-COMPUTED from class history (or the
        # no-history prior), never silently predicted = value (surprise +0.0).
        if not predicted_supplied:
            predicted, pred_src = resolve_prediction(cls)
            notes.append(f"predicted {predicted:.1f} {pred_src}")
        surprise = value - predicted
        tol = state["tolerance"].get(cls, 1.0)
        gain = max(0.0, surprise) * 0.9 * tol + value * 0.08
        pulse(state, "dopamine", gain)
        notes.append(
            f"dopamine +{gain:.1f} (surprise {surprise:+.1f} x tolerance {tol:.2f})")
        # tolerance: the same win again will pay less next time
        state["tolerance"][cls] = clamp(tol * 0.82, TOL_MIN, TOL_MAX)
        pulse(state, "serotonin", 4.0 + value * 0.05)
        pulse(state, "cortisol", -3.0)
        if lane:
            delta = 6.0 + value * 0.1
            if sentinel_f > 0:
                delta *= 0.5  # SENTINEL: trust is earned slowly
            table = trust_table(state, personas)
            t = clamp(table.get(lane, 50.0) + delta, 0, 100)
            set_trust(state, lane, t, personas)
            pulse(state, "oxytocin", 3.0)
            notes.append(f"trust[{lane}] -> {t:.1f}")
        # --- ADHD hyperfocus: lock on a surprise win, release when the
        # locked class stops paying. Only while ADHD mode is on. ---
        hf = state.get("hyperfocus")
        if ctx["adhd_f"] > 0:
            if hf and hf.get("task_class") == cls:
                if gain < modes_mod.HYPERFOCUS_FLOOR:
                    state["hyperfocus"] = None
                    notes.append(
                        f"HYPERFOCUS released: {cls} payout {gain:.1f} "
                        f"below floor {modes_mod.HYPERFOCUS_FLOOR:g}")
            elif not hf and surprise >= modes_mod.HYPERFOCUS_SURPRISE:
                state["hyperfocus"] = {"task_class": cls,
                                       "locked_at": now_iso()}
                notes.append(
                    f"HYPERFOCUS locked on {cls} (surprise "
                    f"{surprise:+.1f} >= {modes_mod.HYPERFOCUS_SURPRISE:g})")
    elif etype in ("task_failure", "lane_failed"):
        pulse(state, "cortisol", 9.0 + abs(value) * 0.1)
        pulse(state, "dopamine", -5.0)
        pulse(state, "serotonin", -3.0)
        notes.append("cortisol up, dopamine/serotonin down")
        if lane:
            delta = -8.0
            if sentinel_f > 0:
                delta *= 1.5  # SENTINEL: trust is lost fast
            table = trust_table(state, personas)
            t = clamp(table.get(lane, 50.0) + delta, 0, 100)
            set_trust(state, lane, t, personas)
            notes.append(f"trust[{lane}] -> {t:.1f}")
    elif etype == "user_approval":
        pulse(state, "oxytocin", 8.0)
        pulse(state, "serotonin", 5.0)
        pulse(state, "dopamine", 4.0)
        notes.append("oxytocin/serotonin/dopamine up (approval is social reward)")
    elif etype == "stall":
        c_pulse = 7.0 * (1.0 + sentinel_f)  # SENTINEL: stalls weigh more
        pulse(state, "cortisol", c_pulse)
        pulse(state, "melatonin", 3.0)
        notes.append(f"cortisol +{c_pulse:.1f} (stall pressure"
                     + (f", sentinel x{1.0 + sentinel_f:.1f}" if sentinel_f
                        else "")
                     + "), melatonin up (fatigue)")
    elif etype == "blocker":
        pulse(state, "adrenaline", 18.0)
        pulse(state, "cortisol", 6.0)
        notes.append("adrenaline spike + cortisol up (hard blocker)")
    elif etype == "big_opportunity":
        pulse(state, "adrenaline", 22.0)
        pulse(state, "dopamine", 8.0)
        pulse(state, "testosterone", 6.0)
        notes.append("adrenaline spike, dopamine/testosterone up (opportunity)")
    elif etype == "cliff_projected":
        # ANXIETY's input: a projected limit/deadline, felt BEFORE it
        # hits. Cortisol pre-rises with proximity x stakes, amplified by
        # the anxiety dial when the mode is on.
        hours = 24.0 if hours_to_cliff is None else float(hours_to_cliff)
        stk = value if stakes is None else float(stakes)
        if hours < 0:
            raise ValueError("cliff --hours must be >= 0 (a cliff in "
                             "the past is not a projection)")
        if not 0.0 <= stk <= 100.0:
            raise ValueError("cliff --stakes must be within 0-100")
        modes_mod.register_cliff(state, cls, hours, stk)
        prox = modes_mod.cliff_proximity(hours)
        amp = 0.5 + ctx["anxiety_f"]
        c_pulse = prox * stk * 0.25 * amp
        pulse(state, "cortisol", c_pulse)
        pulse(state, "adrenaline", prox * 4.0)
        notes.append(
            f"cliff registered: {cls} in {hours:g}h, stakes {stk:g} "
            f"(proximity {prox:.2f}) — cortisol +{c_pulse:.1f} in advance, "
            f"before anything has failed")
    elif etype == "dose":
        # Pharmacology: dosing is an event. Onset effects land now;
        # the rest arrives through the PK on subsequent ticks.
        ok, dnotes = pharma_mod.dose(
            state, compound, 1.0 if amount is None else float(amount))
        if not ok:
            raise ValueError("; ".join(dnotes))
        notes.extend(dnotes)
    elif etype == "withdrawal":
        # Withdrawal onsets are fired by the pharma tick itself; a
        # manual record is bookkeeping only — consequences are applied
        # by the tick, never by hand.
        notes.append("withdrawal (recorded — consequences are applied "
                     "by the pharma tick, never by hand)")
    elif etype in BOOKKEEPING_EVENTS:
        notes.append(f"{etype} (bookkeeping — no pulses)")
    else:
        raise ValueError(f"unknown event type: {etype}")

    # --- MANIA rails: per-surge event budget + cortisol ceiling. Both
    # end the surge early into the mandatory cooldown. Pharmacology
    # interaction: a stimulant aboard makes the budget drain FASTER
    # (surge_drain_multiplier > 1) — the ceiling check below is
    # untouched and still hard-enforced. ---
    if ctx["mania"] and (etype in OUTCOME_EVENTS or etype == "dose"):
        entry = state["modes"]["mania"]
        drain = pharma_mod.effect_summary(state)["surge_drain_multiplier"]
        used = max(1, int(round(drain)))
        entry["events_used"] = int(entry.get("events_used", 0)) + used
        if used > 1:
            notes.append(f"stimulant aboard: surge budget drains "
                         f"x{drain:.1f} ({used} events per event)")
        budget = modes_mod.MODE_DEFS["mania"]["event_budget"]
        if entry["events_used"] >= budget:
            notes.append(modes_mod.end_mania(
                state, datetime.now(timezone.utc),
                f"event budget hit ({budget} events this surge)"))
        elif state["hormones"]["cortisol"]["level"] >= CORTISOL_CEILING:
            notes.append(modes_mod.end_mania(
                state, datetime.now(timezone.utc),
                "cortisol ceiling hit during surge — ceiling still wins"))

    state["event_count"] += 1
    return notes


def log_event(etype, lane, task_class, value, predicted, notes):
    rec = {
        "ts": now_iso(),
        "type": etype,
        "lane": lane,
        "task_class": task_class,
        "value": value,
        "predicted": predicted,
        "notes": notes,
    }
    with open(EVENTS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


HIGH_STAKES_VALUE = 50.0   # candidates at/above this value are high-stakes


def score_task(state, task):
    """Score one candidate task under the current endocrine state,
    including every active mode's effect (each noted in the reason)."""
    h = {k: v["level"] for k, v in state["hormones"].items()}
    knobs = derived_knobs(state)
    personas = load_personas() if state.get("active_persona") else None
    ctx = modes_mod.mode_context(state, personas)
    if not isinstance(task, dict):
        raise ValueError(f"candidate is not a JSON object: {task!r}")
    try:
        value = float(task.get("value", 0))
        novelty = float(task.get("novelty", 0))      # 0..1
        effort = float(task.get("effort", 1))       # relative cost
    except (TypeError, ValueError):
        raise ValueError(f"candidate {task.get('name', '?')!r} has a "
                         f"non-numeric value/novelty/effort")
    if not all(math.isfinite(x) for x in (value, novelty, effort)):
        raise ValueError(f"candidate {task.get('name', '?')!r} has a "
                         f"non-finite value/novelty/effort")
    if effort <= 0:
        raise ValueError(f"candidate {task.get('name', '?')!r} has "
                         f"effort {effort:g} — effort must be > 0 "
                         f"(a non-positive effort inverts the ranking)")
    cls = task.get("task_class", "generic")
    lane = task.get("lane")

    # Self-predicting recommend: a candidate without `predicted` gets a
    # history-based prediction computed here (class mean from the event
    # log, or the stated no-history prior) and the reason line SAYS it
    # was self-computed; a caller-supplied prediction is honored as-is.
    pred_raw = task.get("predicted")
    if pred_raw is None:
        eff_predicted, pred_src = resolve_prediction(cls)
    else:
        try:
            eff_predicted = float(pred_raw)
        except (TypeError, ValueError):
            raise ValueError(f"candidate {task.get('name', '?')!r} has a "
                             f"non-numeric predicted field")
        if not math.isfinite(eff_predicted):
            raise ValueError(f"candidate {task.get('name', '?')!r} has a "
                             f"non-finite predicted field")
        pred_src = None

    tol = state["tolerance"].get(cls, 1.0)
    # novelty pays full only while tolerance is low for the class;
    # dopamine scales how much novelty is worth chasing at all.
    # ADHD turns the novelty weight up further.
    novelty_term = novelty * 20.0 * (1.0 - tol + 0.25) * (h["dopamine"] / 50.0)
    if ctx["adhd_f"] > 0:
        novelty_term *= (1.0 + 0.8 * ctx["adhd_f"])
    # trust comes from the ACTIVE table (persona's own, or base)
    table = trust_table(state, personas)
    proven = lane in table if lane else False
    trust = table.get(lane, 50.0) if lane else 50.0
    if lane and not proven and ctx["sentinel_f"] > 0:
        # SENTINEL: a lane with no track record starts distrusted
        trust = 50.0 - 15.0 * ctx["sentinel_f"]
    # Pricing fix (2026-12-18, PRICING-FIX-2026-12-18.md): lane trust
    # is priced at FULL strength — it is added AFTER the effort
    # division below, not inside the divided numerator. Trust is a
    # property of the lane, not of the task's size: dividing it by
    # effort silently halved the trust signal on every effort-2 task,
    # which is how the run-2 benchmark's most-trusted lane (ember,
    # trust 100) finished last on an effort-2 research candidate.
    # The term is also scaled by class familiarity (2 - tol):
    # tolerance only falls when a class has actually been worked and
    # landed, so a lower tolerance means the lane's trust has been
    # earned IN that class and counts for more there (x1.00 for a
    # never-worked class at tol 1.0, up to x1.75 at the 0.25 floor).
    trust_term = ((trust - 50.0) * 0.15 * (h["oxytocin"] / 50.0)
                  * (2.0 - tol))
    # cortisol narrows focus: high-value proven work wins, exploration taxed
    base = value * (0.7 + 0.6 * (h["serotonin"] / 100.0))
    urgency_bonus = value * 0.3 * (h["cortisol"] / 100.0)
    risk_term = novelty * 10.0 * (h["testosterone"] / 100.0 - 0.45)
    extras = []   # (points, note) mode effects, applied pre-effort

    # ADHD slicing: short tasks favored, long tasks taxed
    if ctx["adhd_f"] > 0:
        if effort <= 1:
            extras.append((6.0 * ctx["adhd_f"],
                           f"ADHD slice +{6.0 * ctx['adhd_f']:.1f} "
                           f"(short task)"))
        elif effort >= 3:
            extras.append((-6.0 * ctx["adhd_f"],
                           f"ADHD slice -{6.0 * ctx['adhd_f']:.1f} "
                           f"(long task)"))
    # HYPERFOCUS: the locked class is a magnet; switching away costs
    hf = ctx["hyperfocus"]
    if hf:
        if cls == hf.get("task_class"):
            extras.append((30.0 * ctx["adhd_f"],
                           f"HYPERFOCUS +{30.0 * ctx['adhd_f']:.1f} "
                           f"(locked on {cls})"))
        else:
            extras.append((-15.0 * ctx["adhd_f"],
                           f"HYPERFOCUS -{15.0 * ctx['adhd_f']:.1f} "
                           f"(switching away from {hf.get('task_class')})"))
    # AUDITOR: high-stakes work must show its verification passes
    depth = ctx["verification_depth"]
    if depth > 0 and (task.get("high_stakes") or value >= HIGH_STAKES_VALUE):
        try:
            have = int(task.get("verification", 0))
        except (TypeError, ValueError):
            raise ValueError(f"candidate {task.get('name', '?')!r} has "
                             f"a non-numeric verification field")
        if have < depth:
            pen = 10.0 * (depth - have)
            extras.append((-pen,
                           f"AUDITOR: high-stakes needs {depth} "
                           f"verification pass(es), candidate shows {have} "
                           f"(-{pen:.0f})"))
        else:
            extras.append((2.0,
                           f"AUDITOR: verification satisfied ({have} >= "
                           f"{depth}) +2.0"))

    score = (base + novelty_term + urgency_bonus + risk_term
             + sum(p for p, _ in extras)) / effort + trust_term
    if knobs["recovery_mode"]:
        score -= 25.0  # recovery mode suppresses new starts across the board

    why = (f"value {value:.0f} base {base:.1f} | novelty {novelty_term:+.1f} "
           f"(tol {tol:.2f}) | trust {trust_term:+.1f} (post-effort, "
           f"familiarity x{2.0 - tol:.2f}) | urgency "
           f"{urgency_bonus:+.1f} | risk {risk_term:+.1f} | /effort {effort:g}")
    why += (f" | predicted {eff_predicted:.1f} "
            f"({pred_src or 'caller-supplied'})")
    if lane and not proven and ctx["sentinel_f"] > 0:
        why += f" | SENTINEL: unproven lane, trust treated as {trust:.0f}"
    if ctx["persona"]:
        why += f" | persona {ctx['persona']} (own trust table)"
    for _pts, note in extras:
        why += " | " + note
    if knobs["recovery_mode"]:
        why += " | RECOVERY MODE -25 (new starts suppressed)"
    return round(score, 2), why


def cmd_tick(args):
    state = load_state()
    hours = apply_tick(state)
    save_state(state)
    print(f"tick: {hours:.3f}h elapsed; levels decayed toward set points.")
    cmd_state(args)


def cmd_event(args):
    if args.type not in EVENT_TYPES:
        print(f"unknown event type {args.type!r}; valid: {', '.join(EVENT_TYPES)}",
              file=sys.stderr)
        return 2
    state = load_state()
    apply_tick(state)
    try:
        notes = apply_event(state, args.type, lane=args.lane,
                            task_class=args.task_class, value=args.value,
                            predicted=args.predicted,
                            hours_to_cliff=getattr(args, "hours", None),
                            stakes=getattr(args, "stakes", None),
                            compound=getattr(args, "compound", None),
                            amount=getattr(args, "amount", None))
    except ValueError as exc:
        print(f"event {args.type} refused: {exc}", file=sys.stderr)
        save_state(state)   # F-07: apply_tick may already have logged
        return 2            # expiry/withdrawal events; persist its state
    save_state(state)
    # Log the EFFECTIVE prediction: when the caller supplied none and
    # the event is surprise-bearing, apply_event self-computed one —
    # the log records that number (and the notes say it was
    # self-computed), not the old silent "predicted": null.
    log_predicted = args.predicted
    if log_predicted is None and args.type in ("task_success",
                                               "lane_landed"):
        log_predicted, _src = resolve_prediction(args.task_class)
    log_event(args.type, args.lane, args.task_class, args.value,
              log_predicted, notes)
    print(f"event {args.type}: " + "; ".join(notes))
    return 0


def cmd_state(args):
    state = load_state()
    personas = load_personas() if state.get("active_persona") else None
    eff = modes_mod.effective_set_points(state, personas)
    print("HORMONES (level / set point / sensitivity):")
    for name, hh in state["hormones"].items():
        line = (f"  {name:<13} {hh['level']:6.1f} / {hh['set_point']:5.1f} / "
                f"{hh['sensitivity']:.2f}")
        if abs(eff[name] - hh["set_point"]) > 0.05:
            line += f"  (effective set point {eff[name]:.1f} — modes/persona)"
        print(line)
    if state["tolerance"]:
        print("TOLERANCE (dopamine payout factor per task class):")
        for cls, tol in sorted(state["tolerance"].items()):
            print(f"  {cls:<20} {tol:.2f}")
    print("MODES:")
    for line in modes_mod.describe_modes(state):
        print(line)
    pname = state.get("active_persona")
    print(f"PERSONA: {pname or 'none (base baseline, base trust table)'}")
    hf = state.get("hyperfocus")
    if hf:
        print(f"HYPERFOCUS: locked on {hf.get('task_class')} "
              f"since {hf.get('locked_at')}")
    cliffs = modes_mod.live_cliffs(state)
    if cliffs:
        print("CLIFFS (projected, being felt in advance):")
        for c in cliffs:
            print(f"  {c['label']:<20} in {c['hours_remaining']:6.1f}h  "
                  f"stakes {c['stakes']:g}")
    if state.get("mania_cooldown_until"):
        print(f"MANIA COOLDOWN until {state['mania_cooldown_until']} "
              f"(recovery enforced)")
    print("COMPOUNDS (pharmacology):")
    for line in pharma_mod.describe_compounds(state):
        print(line)
    print(f"  {pharma_mod.effect_summary(state)['line']}")
    print("KNOBS:")
    for k, v in derived_knobs(state).items():
        print(f"  {k}: {v}")
    # NERVOUS layer (nerve.py): open reflex items, one line.
    queue_path = os.path.join(STATE_DIR, "reflex-queue.md")
    open_reflex = 0
    if os.path.exists(queue_path):
        with open(queue_path, "r", encoding="utf-8") as fh:
            open_reflex = sum(1 for ln in fh if ln.startswith("- [ ]"))
    print(f"REFLEXES: {open_reflex} open item(s) in the reflex queue "
          f"(nerve.py)")
    # F-14: event_count only counts apply_event events; the log also
    # holds mode/persona/expiry/withdrawal records. Report the log's
    # actual line count when the log exists.
    logged = state["event_count"]
    if os.path.exists(EVENTS_PATH):
        with open(EVENTS_PATH, "r", encoding="utf-8") as fh:
            logged = sum(1 for ln in fh if ln.strip())
    print(f"events logged: {logged}  last_tick: {state['last_tick']}")


def cmd_recommend(args):
    state = load_state()
    apply_tick(state)
    save_state(state)
    # NERVOUS layer (nerve.py): a reflex arc's freeze_dispatch writes
    # freeze.json into the state dir. While it exists, recommend
    # refuses new starts and says why — the one place a nerve signal
    # binds dispatch, and it binds by refusal, never by choosing work.
    freeze_path = os.path.join(STATE_DIR, "freeze.json")
    if os.path.exists(freeze_path):
        try:
            with open(freeze_path, "r", encoding="utf-8") as fh:
                fz = json.load(fh)
        except (OSError, json.JSONDecodeError):
            fz = {}
        reason = fz.get("reason", "no reason recorded")
        print(f"DISPATCH FROZEN by reflex arc {fz.get('arc', '?')} at "
              f"{fz.get('set_at', '?')} ({reason}) — recommend refuses "
              f"new starts until the freeze is lifted "
              f"(nerve.py unfreeze).")
        return 3
    try:
        if args.file:
            with open(args.file, "r", encoding="utf-8") as fh:
                tasks = json.load(fh)
        else:
            tasks = json.load(sys.stdin)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"recommend: could not read candidates ({exc})",
              file=sys.stderr)
        return 2
    if not isinstance(tasks, list) or \
            any(not isinstance(t, dict) for t in tasks):
        print("recommend: candidates must be a JSON list of objects",
              file=sys.stderr)
        return 2
    knobs = derived_knobs(state)
    if knobs["recovery_mode"]:
        print("RECOVERY MODE: cortisol/melatonin high — new starts suppressed; "
              "finish or rest, don't spawn.")
    # ANXIETY grows its own candidates: pre-mortems for live cliffs
    premortems = modes_mod.premortem_candidates(state)
    tasks = list(tasks) + premortems
    if premortems:
        print(f"ANXIETY: {len(premortems)} pre-mortem candidate(s) grown "
              f"from live cliffs.")
    scored = []
    for t in tasks:
        try:
            s, why = score_task(state, t)
        except ValueError as exc:
            print(f"recommend: {exc}", file=sys.stderr)
            return 2
        scored.append((s, t, why))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        # F-05: LOW POWER used to crash here on max([]); an empty
        # candidate set is a plain no-op either way.
        print("no candidates to recommend.")
        return 0
    if modes_mod.mode_factor(state, "lowpower") > 0:
        # LOW POWER: exactly one answer — the single highest-value
        # candidate — and no new parallel starts.
        s, t, why = max(scored, key=lambda x: (float(x[1].get("value", 0)),
                                               x[0]))
        print("LOW POWER: returning ONLY the single highest-value "
              "candidate; new parallel starts suppressed.")
        print(f"1. {t.get('name','?')} [{t.get('lane','?')}/"
              f"{t.get('task_class','generic')}] score {s:.2f} — {why}")
        return 0
    for rank, (s, t, why) in enumerate(scored, 1):
        print(f"{rank}. {t.get('name','?')} [{t.get('lane','?')}/"
              f"{t.get('task_class','generic')}] score {s:.2f} — {why}")
    return 0


def parse_duration(text):
    """'30m' / '2h' / '45s' / '90' (bare = minutes) -> minutes (float).

    Raises ValueError on garbage, non-finite, or non-positive
    durations (F-12) — callers turn that into a clean exit 2."""
    if text is None:
        return None
    text = str(text).strip().lower()
    mult = 1.0
    if text.endswith("h"):
        mult, text = 60.0, text[:-1]
    elif text.endswith("s"):
        mult, text = 1.0 / 60.0, text[:-1]
    elif text.endswith("m"):
        text = text[:-1]
    try:
        minutes = float(text) * mult
    except ValueError:
        raise ValueError(f"bad duration {text!r} — use e.g. 30m, 2h, 45s")
    if not math.isfinite(minutes) or minutes <= 0:
        raise ValueError(f"duration must be positive, got {text!r}")
    return minutes


def cmd_mode(args):
    state = load_state()
    apply_tick(state)
    if args.action == "list":
        save_state(state)
        print("MODES (dial + duration + off-switch; safety modes win):")
        for line in modes_mod.describe_modes(state):
            print(line)
        for name in modes_mod.MODE_PRIORITY:
            print(f"    {modes_mod.MODE_DEFS[name]['blurb']}")
        return 0
    if args.action == "on":
        try:
            ok, msg = modes_mod.activate_mode(
                state, args.name, intensity=args.intensity,
                minutes=parse_duration(args.for_))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            save_state(state)
            return 2
        if not ok:
            print(msg, file=sys.stderr)
            save_state(state)
            return 2
        state["event_count"] = state.get("event_count", 0) + 1
        save_state(state)
        log_event("mode_on", None, args.name, args.intensity, None, [msg])
        print(msg)
        return 0
    if args.action == "off":
        ok, msg = modes_mod.deactivate_mode(state, args.name)
        if not ok:
            print(msg, file=sys.stderr)
            save_state(state)
            return 2
        state["event_count"] = state.get("event_count", 0) + 1
        save_state(state)
        log_event("mode_off", None, args.name, None, None, [msg])
        print(msg)
        return 0
    return 2


def cmd_persona(args):
    state = load_state()
    apply_tick(state)
    personas = load_personas()
    if args.action == "list":
        save_state(state)
        current = state.get("active_persona")
        print("PERSONAS (each: own baseline offsets, own trust table):")
        for name, d in modes_mod.PERSONA_DEFS.items():
            entry = personas["personas"][name]
            mark = " <= active" if name == current else ""
            offs = ", ".join(f"{k} {v:+g}" for k, v in d["offsets"].items())
            print(f"  {name:<8} offsets: {offs} | trust entries: "
                  f"{len(entry['lane_trust'])} | switches: "
                  f"{entry['switches']}{mark}")
            print(f"           {d['blurb']}")
        if not current:
            print("  (none active — base baseline, base trust table)")
        return 0
    if args.action == "switch":
        name = (args.name or "").lower()
        if name not in modes_mod.PERSONA_DEFS:
            print(f"unknown persona {args.name!r}; valid: "
                  f"{', '.join(modes_mod.PERSONA_DEFS)}", file=sys.stderr)
            save_state(state)   # F-07: the tick above may have logged
            return 2            # expiry events; keep state consistent
        state["active_persona"] = name
        personas["personas"][name]["switches"] += 1
        save_personas(personas)
        state["event_count"] = state.get("event_count", 0) + 1
        save_state(state)
        msg = (f"persona switched to {name} — its baseline offsets and "
               f"its own trust table now apply")
        log_event("persona_switch", None, name, None, None, [msg])
        print(msg)
        return 0
    if args.action == "off":
        state["active_persona"] = None
        state["event_count"] = state.get("event_count", 0) + 1
        save_state(state)
        msg = "persona off — back to base baseline and base trust table"
        log_event("persona_switch", None, None, None, None, [msg])
        print(msg)
        return 0
    return 2


def main(argv=None):
    ap = argparse.ArgumentParser(prog="endocrine.py", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    ev = sub.add_parser("event")
    ev.add_argument("type", choices=EVENT_TYPES)
    ev.add_argument("--lane")
    ev.add_argument("--task-class", dest="task_class")
    ev.add_argument("--value", type=finite_float)
    ev.add_argument("--predicted", type=finite_float)
    ev.add_argument("--hours", type=finite_float,
                    help="cliff_projected: hours until the cliff")
    ev.add_argument("--stakes", type=finite_float,
                    help="cliff_projected: what the cliff costs (0-100)")
    ev.add_argument("--compound",
                    help="dose: compound name from compounds.json")
    ev.add_argument("--amount", type=finite_float,
                    help="dose: amount in standard-dose units")
    sub.add_parser("state")
    rec = sub.add_parser("recommend")
    rec.add_argument("file", nargs="?")
    md = sub.add_parser("mode")
    md.add_argument("action", choices=["list", "on", "off"])
    md.add_argument("name", nargs="?", choices=list(modes_mod.MODE_DEFS))
    md.add_argument("--intensity", type=finite_float)
    md.add_argument("--for", dest="for_", metavar="DURATION",
                    help="30m / 2h / 45s / 90 (minutes); capped per mode")
    ps = sub.add_parser("persona")
    ps.add_argument("action", choices=["list", "switch", "off"])
    ps.add_argument("name", nargs="?")
    args = ap.parse_args(argv)
    with state_lock():
        if args.cmd == "tick":
            cmd_tick(args)
        elif args.cmd == "event":
            return cmd_event(args)
        elif args.cmd == "state":
            state = load_state()
            apply_tick(state)
            save_state(state)
            cmd_state(args)
        elif args.cmd == "recommend":
            return cmd_recommend(args)
        elif args.cmd == "mode":
            return cmd_mode(args)
        elif args.cmd == "persona":
            return cmd_persona(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
