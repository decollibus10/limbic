#!/usr/bin/env python3
"""LIMBIC modes — selectively toggleable fleet states (the MODES layer).

Design thesis: a state is only a *disorder* when it has no dial and no
off-switch. Every mode here is a state machine with three controls the
real thing lacks:

  - an INTENSITY dial (0-100),
  - a DURATION (every mode auto-expires; nothing runs forever),
  - HARD BOUNDS (ceilings, budgets, and mandatory cooldowns in code).

Modes are engineering states named after human ones. No clinical claims:
"anxiety" here is a proactivity module that feels deadlines in advance,
"mania" is a time-boxed surge with a forced crash, and so on.

This module is pure state logic: it operates on the endocrine state dict
and never imports endocrine.py (no circular import). endocrine.py wires
it into events, scoring, knobs, and the CLI.

State keys owned by this module (all inside hormones.json):
  state["modes"]                {name: {intensity, activated_at,
                                        expires_at, cooldown_until,
                                        events_used (mania)}}
  state["active_persona"]       persona name or None
  state["hyperfocus"]           {task_class, locked_at} or None
  state["cliffs"]               [{label, hours_to_cliff, stakes,
                                   registered_at}]
  state["mania_cooldown_until"] ISO ts while the post-surge crash runs

Persona baselines + per-persona lane trust live in personas.json
(see PERSONA_DEFS / default_personas()).
"""

import json
import math
import os
import uuid
from datetime import datetime, timedelta, timezone

LEVEL_MIN, LEVEL_MAX = 0.0, 100.0

# ---------------------------------------------------------------------------
# Mode definitions. set_point_offsets are at intensity 100 and scale
# linearly with the dial. Durations in minutes.
# ---------------------------------------------------------------------------
MODE_DEFS = {
    "anxiety": {
        "label": "ANXIETY — proactivity",
        "blurb": "Feels cliffs (limits, deadlines) in advance: cliff events "
                 "pre-raise cortisol and recommend() grows pre-mortem "
                 "candidates — 'verify X before the cliff' work, valued by "
                 "stakes x proximity.",
        "default_intensity": 60,
        "default_minutes": 120,
        "max_minutes": 480,
        "cooldown_minutes": 10,
        "set_point_offsets": {"cortisol": 10.0},
    },
    "adhd": {
        "label": "ADHD — divergent + hyperfocus",
        "blurb": "Exploration and novelty weight up, parallelism +1, short "
                 "tasks preferred (slicing). A surprise win locks "
                 "HYPERFOCUS onto that task class until its payouts decay "
                 "below the floor.",
        "default_intensity": 70,
        "default_minutes": 120,
        "max_minutes": 480,
        "cooldown_minutes": 10,
        "set_point_offsets": {"dopamine": 8.0},
    },
    "mania": {
        "label": "MANIA — SURGE",
        "blurb": "Time-boxed surge: dopamine/testosterone set points "
                 "pegged high, parallelism cap x2. HARD RAILS: max 30 min, "
                 "a per-surge event budget, the cortisol ceiling still "
                 "ends it, and expiry forces a melatonin-spike cooldown "
                 "in recovery mode. No exceptions in code.",
        "default_intensity": 80,
        "default_minutes": 30,
        "max_minutes": 30,          # hard max — the rail is the point
        "cooldown_minutes": 30,     # the crash is as long as the surge
        "set_point_offsets": {"dopamine": 35.0, "testosterone": 35.0},
        "event_budget": 12,
    },
    "auditor": {
        "label": "AUDITOR — verification dial (OCD, useful)",
        "blurb": "High-stakes task classes must show N independent "
                 "verification passes in their candidate ('verification' "
                 "field) or recommend() scores them down. Depth scales "
                 "with intensity: 1-33 -> 1 pass, 34-66 -> 2, 67+ -> 3.",
        "default_intensity": 50,
        "default_minutes": 240,
        "max_minutes": 720,
        "cooldown_minutes": 5,
        "set_point_offsets": {"serotonin": 5.0, "cortisol": 5.0},
    },
    "sentinel": {
        "label": "SENTINEL — paranoia, useful",
        "blurb": "Trust decays faster (gains halved, losses x1.5), "
                 "unproven lanes start at a trust penalty, and stall "
                 "events weigh more. Watchdog sensitivity, as a dial.",
        "default_intensity": 60,
        "default_minutes": 240,
        "max_minutes": 720,
        "cooldown_minutes": 10,
        "set_point_offsets": {"cortisol": 8.0},
    },
    "lowpower": {
        "label": "LOW POWER — conservation",
        "blurb": "The 'budget nearly gone' mode: recommend() returns "
                 "ONLY the single highest-value candidate and the "
                 "parallelism cap drops to 1. Safety mode — wins every "
                 "conflict, and switching it on ends a mania surge.",
        "default_intensity": 100,
        "default_minutes": 240,
        "max_minutes": 1440,
        "cooldown_minutes": 5,
        "set_point_offsets": {"melatonin": 10.0, "testosterone": -20.0,
                              "dopamine": -10.0},
    },
}

# Conflict priority, highest first. Safety modes win: LOW POWER beats
# MANIA outright (activation blocked; switching LOW POWER on ends a
# surge), and no mode can override an active mania cooldown.
MODE_PRIORITY = ["lowpower", "sentinel", "auditor", "anxiety", "adhd",
                 "mania"]

# Hyperfocus (ADHD sub-state) tuning.
HYPERFOCUS_SURPRISE = 15.0   # surprise (actual - predicted) that locks on
HYPERFOCUS_FLOOR = 2.0       # a locked-class win paying less releases

# Anxiety / cliff tuning.
CLIFF_HORIZON_HOURS = 720.0  # log-scale horizon (30 days) for proximity
CLIFF_PROXIMITY_FLOOR = 0.05

# ---------------------------------------------------------------------------
# Personas. Each persona has its OWN set-point offsets and its OWN
# per-lane trust table (in personas.json). Trust earned under one
# persona never leaks into another — or into the base (no-persona) table.
# ---------------------------------------------------------------------------
PERSONA_DEFS = {
    "hunter": {
        "label": "HUNTER",
        "blurb": "Seeking and risk: dopamine/testosterone baselines up, "
                 "cortisol down. Chases novelty and swings bigger.",
        "offsets": {"dopamine": 10.0, "testosterone": 15.0,
                    "cortisol": -5.0},
        "verification_depth": 0,
    },
    "monk": {
        "label": "MONK",
        "blurb": "Patient and steady: serotonin baseline up, cortisol "
                 "and dopamine down. Sticks to the plan, retries calmly.",
        "offsets": {"serotonin": 15.0, "cortisol": -10.0,
                    "dopamine": -5.0, "melatonin": 5.0},
        "verification_depth": 0,
    },
    "auditor": {
        "label": "AUDITOR",
        "blurb": "Verification-heavy baseline: steadier, warier, and a "
                 "standing verification depth of 1 for high-stakes work "
                 "even with the AUDITOR mode off.",
        "offsets": {"serotonin": 10.0, "cortisol": 5.0,
                    "testosterone": -10.0},
        "verification_depth": 1,
    },
}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_ts(ts):
    if not ts:
        return None
    dt = datetime.fromisoformat(ts)
    # F-21: a naive stamp (hand edit, older writer) is read as UTC
    # instead of crashing every comparison against aware stamps.
    return dt if dt.tzinfo is not None else dt.replace(
        tzinfo=timezone.utc)


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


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
    """Mirror of endocrine.pulse (kept local to avoid a circular import)."""
    h = state["hormones"][name]
    h["level"] = clamp(
        compress_level(h["level"] + amount * h["sensitivity"]),
        LEVEL_MIN, LEVEL_MAX)


# ---------------------------------------------------------------------------
# Personas file
# ---------------------------------------------------------------------------
def default_personas():
    return {
        "version": 1,
        "created_at": now_iso(),
        "personas": {
            name: {
                "offsets": dict(d["offsets"]),
                "verification_depth": d["verification_depth"],
                "lane_trust": {},
                "switches": 0,
            } for name, d in PERSONA_DEFS.items()
        },
    }


def load_personas(path):
    if not os.path.exists(path):
        data = default_personas()
        save_personas(path, data)
        return data
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("personas file is not a JSON object")
    except (json.JSONDecodeError, ValueError):
        # F-04: corrupt personas file -> quarantine + defaults,
        # never a raw traceback for every command.
        try:
            os.replace(path, path + ".corrupt")
        except OSError:
            pass
        data = default_personas()
        save_personas(path, data)
        return data
    # backfill any persona added after the file was created
    for name, d in PERSONA_DEFS.items():
        data.setdefault("personas", {}).setdefault(name, {
            "offsets": dict(d["offsets"]),
            "verification_depth": d["verification_depth"],
            "lane_trust": {},
            "switches": 0,
        })
    return data


def save_personas(path, data):
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def persona_offsets(state, personas):
    """Set-point offsets for the active persona ({} when none)."""
    name = state.get("active_persona")
    if not name or not personas:
        return {}
    entry = personas.get("personas", {}).get(name)
    return dict(entry["offsets"]) if entry else {}


# ---------------------------------------------------------------------------
# Mode state helpers
# ---------------------------------------------------------------------------
def active_modes(state):
    """{name: mode-entry} for modes currently switched on."""
    out = {}
    for name, entry in (state.get("modes") or {}).items():
        if entry and entry.get("active"):
            out[name] = entry
    return out


def mode_factor(state, name):
    """Intensity as a 0..1 factor (0.0 when the mode is off)."""
    entry = (state.get("modes") or {}).get(name)
    if entry and entry.get("active"):
        return float(entry.get("intensity", 0)) / 100.0
    return 0.0


def mania_cooldown_active(state, at=None):
    until = parse_ts(state.get("mania_cooldown_until"))
    if not until:
        return False
    return (at or datetime.now(timezone.utc)) < until


def mode_context(state, personas=None):
    """One snapshot of everything modes change, for knobs + scoring."""
    act = active_modes(state)
    auditor_depth = 0
    if "auditor" in act:
        inten = float(act["auditor"].get("intensity", 0))
        # F-16: intensity 0 means NO verification depth — SPEC's
        # table starts at intensity 1.
        if inten > 0:
            auditor_depth = 1 + (1 if inten >= 34 else 0) \
                + (1 if inten >= 67 else 0)
    pdata = None
    pname = state.get("active_persona")
    if personas and pname:
        pdata = personas.get("personas", {}).get(pname)
    if pdata:
        auditor_depth = max(auditor_depth,
                            int(pdata.get("verification_depth", 0)))
        auditor_depth = min(auditor_depth, 3)
    hf = state.get("hyperfocus") or None
    if hf and "adhd" not in act:
        hf = None  # hyperfocus cannot outlive the ADHD mode that made it
    return {
        "active": {k: float(v.get("intensity", 0)) for k, v in act.items()},
        "anxiety_f": mode_factor(state, "anxiety"),
        "adhd_f": mode_factor(state, "adhd"),
        "sentinel_f": mode_factor(state, "sentinel"),
        # F-16: presence alone is not an effect — a mode dialed to
        # 0 must not double caps (MANIA) or single-answer (LOW POWER).
        "mania": mode_factor(state, "mania") > 0,
        "lowpower": mode_factor(state, "lowpower") > 0,
        "verification_depth": auditor_depth,
        "hyperfocus": hf,
        "persona": pname,
        "mania_cooldown": mania_cooldown_active(state),
    }


def effective_set_points(state, personas=None):
    """Base set point + persona offsets + active-mode offsets (dial-scaled)."""
    offsets = persona_offsets(state, personas)
    for name, entry in active_modes(state).items():
        f = float(entry.get("intensity", 0)) / 100.0
        for hormone, off in MODE_DEFS[name]["set_point_offsets"].items():
            offsets[hormone] = offsets.get(hormone, 0.0) + off * f
    out = {}
    for name, h in state["hormones"].items():
        out[name] = clamp(h["set_point"] + offsets.get(name, 0.0),
                          LEVEL_MIN, LEVEL_MAX)
    return out


def activate_mode(state, name, intensity=None, minutes=None, at=None):
    """Switch a mode on. Returns (ok, message). Enforces the rails:
    cooldowns, LOW POWER > MANIA, mania's hard duration max."""
    at = at or datetime.now(timezone.utc)
    if name not in MODE_DEFS:
        return False, f"unknown mode {name!r}"
    d = MODE_DEFS[name]
    modes = state.setdefault("modes", {})
    entry = modes.get(name) or {}

    cd_until = parse_ts(entry.get("cooldown_until"))
    if cd_until and at < cd_until:
        return False, (f"{name} is in cooldown until "
                       f"{entry['cooldown_until']} — the off-switch has a "
                       f"timer too")
    if name == "mania":
        if mania_cooldown_active(state, at):
            return False, ("mania is blocked: the post-surge cooldown is "
                           f"still running until "
                           f"{state['mania_cooldown_until']}")
        if mode_factor(state, "lowpower") > 0:
            return False, ("mania is blocked: LOW POWER is on and safety "
                           "modes win")

    if intensity is not None and not math.isfinite(float(intensity)):
        return False, f"intensity must be a finite number, got {intensity!r}"
    if minutes is not None and (not math.isfinite(float(minutes))
                                or float(minutes) <= 0):
        return False, (f"duration must be positive, got {minutes!r} — "
                       f"a mode that is already expired is not switched on")
    intensity = (d["default_intensity"] if intensity is None
                 else clamp(float(intensity), 0, 100))
    minutes = (d["default_minutes"] if minutes is None
               else float(minutes))
    minutes = min(minutes, d["max_minutes"])   # hard cap, mania included
    expires = at + timedelta(minutes=minutes)

    notes = []
    if name == "lowpower" and mode_factor(state, "mania") > 0:
        notes.append(end_mania(state, at,
                               "LOW POWER switched on — safety wins"))
    modes[name] = {
        "active": True,
        "intensity": intensity,
        "activated_at": at.isoformat(timespec="seconds"),
        "expires_at": expires.isoformat(timespec="seconds"),
        "cooldown_until": entry.get("cooldown_until"),
        "events_used": 0,
    }
    msg = (f"{name} ON at intensity {intensity:g} for {minutes:g} min "
           f"(expires {modes[name]['expires_at']})")
    if notes:
        msg += "; " + "; ".join(notes)
    return True, msg


def deactivate_mode(state, name, at=None, reason="switched off"):
    """Switch a mode off and start its reactivation cooldown."""
    at = at or datetime.now(timezone.utc)
    entry = (state.get("modes") or {}).get(name)
    if not entry or not entry.get("active"):
        return False, f"{name} is not on"
    if name == "mania":
        return True, end_mania(state, at, reason)
    entry["active"] = False
    cd = at + timedelta(minutes=MODE_DEFS[name]["cooldown_minutes"])
    entry["cooldown_until"] = cd.isoformat(timespec="seconds")
    if name == "adhd" and state.get("hyperfocus"):
        state["hyperfocus"] = None
        return True, f"{name} OFF ({reason}); hyperfocus released"
    return True, f"{name} OFF ({reason})"


def end_mania(state, at, reason):
    """End a surge: the crash is mandatory and not negotiable in code —
    melatonin spike, recovery cooldown as long as the max surge, and the
    mode's own reactivation cooldown set to match."""
    entry = (state.get("modes") or {}).get("mania") or {}
    entry["active"] = False
    cd_minutes = MODE_DEFS["mania"]["cooldown_minutes"]
    until = at + timedelta(minutes=cd_minutes)
    entry["cooldown_until"] = until.isoformat(timespec="seconds")
    state["mania_cooldown_until"] = until.isoformat(timespec="seconds")
    pulse(state, "melatonin", 30.0)   # the crash, felt immediately
    return (f"MANIA SURGE ENDED ({reason}) — melatonin spike, recovery "
            f"cooldown until {state['mania_cooldown_until']}")


def process_expiries(state, at=None):
    """Auto-expire any mode whose duration ran out. Returns log notes.
    Called from endocrine.apply_tick, so every command enforces it."""
    at = at or datetime.now(timezone.utc)
    notes = []
    for name, entry in list((state.get("modes") or {}).items()):
        if not entry or not entry.get("active"):
            continue
        exp = parse_ts(entry.get("expires_at"))
        if exp and at >= exp:
            _ok, msg = deactivate_mode(state, name, at,
                                       reason="duration expired")
            notes.append(msg)
    if state.get("mania_cooldown_until"):
        if not mania_cooldown_active(state, at):
            state["mania_cooldown_until"] = None
            notes.append("mania cooldown over — recovery lifted")
    return notes


# ---------------------------------------------------------------------------
# Cliffs (anxiety's input): projected limits / deadlines, felt in advance
# ---------------------------------------------------------------------------
def cliff_proximity(hours_remaining):
    """Log-scale proximity over CLIFF_HORIZON_HOURS (30 days).

    The old linear term clamped at a 72h window: anything >= ~65h
    out got the identical flat floor response (0.10), so a cliff 3
    days out was indistinguishable from one 4.5 days out. Proximity
    is now 1 - log1p(h)/log1p(horizon): 1.0 at the cliff, then a
    graded log falloff — 0.70 at 6h, 0.51 at 24h, 0.35 at 72h,
    0.29 at 107h, 0.22 at 1 week — floored at 0.05 at the horizon.
    Distant cliffs register proportionally; the near response stays
    the same order of magnitude."""
    h = max(0.0, float(hours_remaining))
    prox = 1.0 - math.log1p(h) / math.log1p(CLIFF_HORIZON_HOURS)
    return clamp(prox, CLIFF_PROXIMITY_FLOOR, 1.0)


def register_cliff(state, label, hours_to_cliff, stakes, at=None):
    if float(hours_to_cliff) < 0:
        raise ValueError("cliff hours must be >= 0")
    if not 0.0 <= float(stakes) <= 100.0:
        raise ValueError("cliff stakes must be within 0-100")
    at = at or datetime.now(timezone.utc)
    state.setdefault("cliffs", []).append({
        "label": label or "cliff",
        "hours_to_cliff": float(hours_to_cliff),
        "stakes": float(stakes),
        "registered_at": at.isoformat(timespec="seconds"),
    })


def live_cliffs(state, at=None):
    """Cliffs still in the future, with remaining hours computed."""
    at = at or datetime.now(timezone.utc)
    out = []
    for c in state.get("cliffs") or []:
        reg = parse_ts(c["registered_at"])
        elapsed = max(0.0, (at - reg).total_seconds() / 3600.0)
        remaining = c["hours_to_cliff"] - elapsed
        if remaining > 0:
            out.append({**c, "hours_remaining": round(remaining, 2)})
    return out


def prune_cliffs(state, at=None):
    state["cliffs"] = [
        {"label": c["label"], "hours_to_cliff": c["hours_to_cliff"],
         "stakes": c["stakes"], "registered_at": c["registered_at"]}
        for c in live_cliffs(state, at)
    ]


def premortem_candidates(state, at=None):
    """Synthetic 'verify X before the cliff' candidates, generated by
    ANXIETY mode from live cliffs. Value scales with stakes x proximity
    x the anxiety dial — the closer and bigger the cliff, the more the
    pre-mortem is worth doing now."""
    f = mode_factor(state, "anxiety")
    if f <= 0:
        return []
    out = []
    for c in live_cliffs(state, at):
        prox = cliff_proximity(c["hours_remaining"])
        value = c["stakes"] * prox * (0.4 + 0.6 * f)
        out.append({
            "name": f"pre-mortem: verify {c['label']} before the cliff",
            "lane": None,
            "task_class": "pre-mortem",
            "value": round(value, 1),
            "novelty": 0.2,
            "effort": 1,
            "_premortem": True,
        })
    return out


def describe_modes(state, at=None):
    """Human-readable mode table for `mode list` / `state`."""
    at = at or datetime.now(timezone.utc)
    lines = []
    modes = state.get("modes") or {}
    for name in MODE_PRIORITY:
        d = MODE_DEFS[name]
        entry = modes.get(name) or {}
        if entry.get("active"):
            exp = parse_ts(entry["expires_at"])
            left = max(0.0, (exp - at).total_seconds() / 60.0) if exp else 0
            status = (f"ON  intensity {entry.get('intensity', 0):g}  "
                      f"{left:.0f} min left")
        elif entry.get("cooldown_until") and \
                parse_ts(entry["cooldown_until"]) > at:
            status = f"off (cooldown until {entry['cooldown_until']})"
        else:
            status = "off"
        lines.append(f"  {name:<9} {status:<46} {d['label']}")
    return lines
