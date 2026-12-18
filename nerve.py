#!/usr/bin/env python3
"""LIMBIC nervous layer — the signal bus + reflex engine.

Sibling to the endocrine layer (endocrine.py). The design split:

  - HORMONES (endocrine.py) are slow, broadcast, and about VALUATION:
    they change how much things are worth over minutes to hours.
  - NERVES (this file) are fast, addressed, and about REACTION: a
    signal arrives, a pre-set reflex arc fires, the outcome is filed
    in the reflex queue. Nerves never decide — they react inside
    rules Christian can read (reflexes.json), audit (signals.jsonl),
    and switch off one arc at a time (`nerve.py arcs disable <id>`).

What v1 arcs DO: fire, record, set harness-internal flags, and
surface items in reflex-queue.md. Actuation beyond that — restarting
a lane, messaging Christian, lifting a freeze — is Ember's job,
triggered by reading the queue. A faster always-on runner is a
separate optional job; this file is the engine it would call.

State (all inside the active state dir — LIMBIC_STATE_DIR /
GLAND_STATE_DIR env, defaulting to this folder, same as endocrine.py):
  signals.jsonl    append-only signal + reflex record log
  nerve-state.json arc overrides (enable/disable), cooldowns, counters
  reflex-queue.md  what the nerves surface: open items + notes
  freeze.json      present while a freeze_dispatch arc has frozen
                   dispatch; endocrine.py recommend refuses while set
  proprioception.json / proprioception.md   output of `sense`

Canonical arc definitions live in reflexes.json next to this file.

CLI:
  nerve.py signal <type> [--source X] [--payload JSON]
  nerve.py run-arcs
  nerve.py sense
  nerve.py arcs [list] | arcs enable <id> | arcs disable <id>
  nerve.py unfreeze
  nerve.py queue
"""

import argparse
import contextlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:
    fcntl = None

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = (os.environ.get("LIMBIC_STATE_DIR")
             or os.environ.get("GLAND_STATE_DIR") or HERE)
SIGNALS_PATH = os.path.join(STATE_DIR, "signals.jsonl")
NERVE_STATE_PATH = os.path.join(STATE_DIR, "nerve-state.json")
QUEUE_PATH = os.path.join(STATE_DIR, "reflex-queue.md")
FREEZE_PATH = os.path.join(STATE_DIR, "freeze.json")
HORMONES_PATH = os.path.join(STATE_DIR, "hormones.json")
HEARTBEAT_PATH = os.path.join(STATE_DIR, "heartbeat.md")
PROPRIO_JSON = os.path.join(STATE_DIR, "proprioception.json")
PROPRIO_MD = os.path.join(STATE_DIR, "proprioception.md")
REFLEXES_PATH = os.path.join(HERE, "reflexes.json")
CLAIMS_PATH = os.path.expanduser("~/workspace/fleet-ops/claims/ACTIVE.md")

KNOWN_SIGNAL_TYPES = [
    "lane_stall", "lane_landed", "lane_blocked_tap", "machine_online",
    "machine_offline", "mail_arrived", "usage_moved", "cortisol_ceiling",
    "deadline_near",
    # Sensory organ (eyes.py — the OBSBOT on Star Forge; see SPEC
    # "Eyes and ears"): derived signals only, raw frames/audio never
    # leave Star Forge except as deleted VM working copies.
    "look_report", "person_present", "person_absent", "motion_detected",
    "room_lit", "room_dark", "listen_report", "sound_spike",
    # WiFi CSI sense (wifi_sense.py — ESP32-S2 on the Flipper dev board;
    # see wifi-sense/DESIGN.md): through-wall motion from channel-state
    # disturbance. Payload carries metric + baseline + after_hours.
    "wifi_motion", "wifi_still",
    # Attached limb (flipper.py — Flipper Zero "Yiger" on Star Forge;
    # see SPEC "Deployment"): presence signals emitted by flipper.py
    # sense from live PnP enumeration over the Star Forge SSH route.
    "flipper_connected", "flipper_absent",
]
ACTIONS = ("surface_tap", "freeze_dispatch", "escalate", "log_only")

# Signal -> endocrine event mapping. A tap-block is not just filed, it
# is FELT: the endocrine `blocker` event pulses adrenaline (+18) and
# cortisol (+6) through the existing event path. Other signal types
# stay nerve-local in v1 — Ember logs endocrine outcome events at
# dispatch time, and double-logging them here would corrupt the
# hormone bookkeeping.
SIGNAL_EVENT_MAP = {"lane_blocked_tap": "blocker"}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_ts(ts):
    try:
        dt = datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None
    if dt is not None and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)   # F-21: naive = UTC
    return dt


@contextlib.contextmanager
def state_lock():
    """Serialize nerve CLI commands against the shared state dir
    (F-03/F-10) — same lock file endocrine.py uses."""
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
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Files: signals log, nerve state, queue, freeze
# ---------------------------------------------------------------------------
def read_signals():
    if not os.path.exists(SIGNALS_PATH):
        return []
    out = []
    with open(SIGNALS_PATH, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue   # F-04: one partial last line must not
    return out             # kill every reader of the signal log


def append_signal(rec):
    """Append one record; seq == its 1-based line number in the log."""
    seq = 0
    if os.path.exists(SIGNALS_PATH):
        with open(SIGNALS_PATH, "r", encoding="utf-8") as fh:
            seq = sum(1 for _ in fh)
    rec = {"seq": seq + 1, **rec}
    with open(SIGNALS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


def load_nerve_state():
    if os.path.exists(NERVE_STATE_PATH):
        try:
            with open(NERVE_STATE_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
        # F-04: corrupt nerve state -> quarantine + defaults
        try:
            os.replace(NERVE_STATE_PATH, NERVE_STATE_PATH + ".corrupt")
        except OSError:
            pass
    return {"processed_seq": 0, "arcs": {}}


def save_nerve_state(state):
    atomic_write_json(NERVE_STATE_PATH, state)


def ensure_queue():
    if not os.path.exists(QUEUE_PATH):
        with open(QUEUE_PATH, "w", encoding="utf-8") as fh:
            fh.write("# Reflex queue — what the nerves surface\n\n"
                     "Open items are `- [ ]` lines (Ember works these; "
                     "a faster runner is optional). `(note)` lines are "
                     "log_only records, not work items.\n\n## OPEN\n")


def queue_append(line):
    ensure_queue()
    with open(QUEUE_PATH, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def open_item_count():
    if not os.path.exists(QUEUE_PATH):
        return 0
    with open(QUEUE_PATH, "r", encoding="utf-8") as fh:
        return sum(1 for ln in fh if ln.startswith("- [ ]"))


def load_arcs(nerve_state=None):
    """Canonical definitions from reflexes.json, merged with this state
    dir's enable/disable overrides."""
    with open(REFLEXES_PATH, "r", encoding="utf-8") as fh:
        defs = json.load(fh)["arcs"]
    overrides = (nerve_state or {}).get("arcs", {})
    for arc in defs:
        ov = overrides.get(arc["id"], {})
        if "enabled" in ov:
            arc["enabled"] = bool(ov["enabled"])
        arc["_last_fired"] = ov.get("last_fired")
        arc["_fires"] = ov.get("fires", 0)
        arc["_suppressed"] = ov.get("suppressed", 0)
    return defs


def payload_summary(payload):
    if not payload:
        return "(no payload)"
    text = json.dumps(payload, sort_keys=True)
    return text if len(text) <= 180 else text[:177] + "..."


def condition_matches(condition, payload):
    """Arc condition: null matches everything. Otherwise a dict of
    payload-field checks — plain keys are equality, min_<field> /
    max_<field> are numeric bounds."""
    if not condition:
        return True
    if not isinstance(payload, dict):
        payload = {}   # F-09 defense in depth (cmd_signal rejects too)
    for key, want in condition.items():
        try:
            if key.startswith("min_"):
                got = payload.get(key[4:])
                if got is None or float(got) < float(want):
                    return False
            elif key.startswith("max_"):
                got = payload.get(key[4:])
                if got is None or float(got) > float(want):
                    return False
            elif payload.get(key) != want:
                return False
        except (TypeError, ValueError):
            return False   # F-09: non-numeric bound value = no match,
    return True            # never a run-arcs crash


# ---------------------------------------------------------------------------
# signal
# ---------------------------------------------------------------------------
def endocrine_pulse(stype, payload):
    """Fire the mapped endocrine event (see SIGNAL_EVENT_MAP) through
    endocrine.py's own event path. Never lets a pulse failure break
    signal logging — the signal is the record; the pulse is a bonus."""
    etype = SIGNAL_EVENT_MAP.get(stype)
    if not etype:
        return None
    try:
        sys.path.insert(0, HERE)
        import endocrine
        state = endocrine.load_state()
        endocrine.apply_tick(state)
        notes = endocrine.apply_event(state, etype,
                                      lane=(payload or {}).get("lane"))
        endocrine.save_state(state)
        endocrine.log_event(etype, (payload or {}).get("lane"), None,
                            None, None, notes)
        return "; ".join(notes)
    except Exception as exc:  # noqa: BLE001 — nerve must not die on this
        return f"endocrine pulse failed ({exc})"


def cmd_signal(args):
    payload = None
    if args.payload:
        try:
            payload = json.loads(args.payload)
        except json.JSONDecodeError as exc:
            print(f"bad --payload JSON: {exc}", file=sys.stderr)
            return 2
    if payload is not None and not isinstance(payload, dict):
        # F-09: a non-object payload is stored only to crash run-arcs
        # later on payload.get(...) — refuse it at the door.
        print("bad --payload: must be a JSON object", file=sys.stderr)
        return 2
    rec = append_signal({
        "ts": now_iso(),
        "source": args.source or "cli",
        "type": args.type,
        "payload": payload,
    })
    note = ""
    if args.type not in KNOWN_SIGNAL_TYPES:
        note = " (unlisted type — logged; arcs fire only on matches)"
    print(f"signal #{rec['seq']} logged: {args.type} "
          f"from {rec['source']}{note}")
    pulse = endocrine_pulse(args.type, payload)
    if pulse:
        print(f"endocrine pulse ({SIGNAL_EVENT_MAP[args.type]}): {pulse}")
        if pulse.startswith("endocrine pulse failed"):
            # F-20: the promised pulse did NOT happen — a caller
            # chaining on exit status must not believe it did.
            return 1
    return 0


# ---------------------------------------------------------------------------
# run-arcs: the reflex engine
# ---------------------------------------------------------------------------
def fire_arc(arc, sig, nerve_state):
    """Execute one arc's fixed action. Returns a one-line description.
    v1 actuation boundary: arcs record, flag, freeze (a harness-internal
    file), and surface queue items. Nothing leaves the harness."""
    ts = now_iso()
    summary = (f"{sig['type']} from {sig.get('source', '?')}: "
               f"{payload_summary(sig.get('payload'))}")
    action = arc["action"]
    if action == "surface_tap":
        queue_append(f"- [ ] {ts} · {arc['id']} · SURFACE_TAP "
                     f"PRIORITY — {summary}")
        did = "tap surfaced in the reflex queue with a priority flag"
    elif action == "escalate":
        queue_append(f"- [ ] {ts} · {arc['id']} · ESCALATE URGENT — "
                     f"{summary}")
        did = "escalated as an URGENT reflex-queue item"
    elif action == "freeze_dispatch":
        freeze = {
            "set_at": ts,
            "arc": arc["id"],
            "reason": f"{arc['name']} — triggered by {sig['type']}",
            "signal_seq": sig.get("seq"),
        }
        atomic_write_json(FREEZE_PATH, freeze)   # F-02: never leave
        # a half-written freeze behind for unfreeze to choke on
        queue_append(f"- [ ] {ts} · {arc['id']} · FREEZE_DISPATCH — "
                     f"dispatch frozen ({summary}); endocrine.py "
                     f"recommend refuses until nerve.py unfreeze")
        did = "freeze.json set — recommend now refuses new starts"
    elif action == "log_only":
        queue_append(f"- (note) {ts} · {arc['id']} · LOG_ONLY — {summary}")
        did = "note written to the reflex queue (not an open item)"
    else:  # reflexes.json is ours, but never trust a file blindly
        did = f"unknown action {action!r} — ignored"
    rec = append_signal({
        "ts": ts,
        "source": "nerve",
        "type": "reflex_fired",
        "payload": {"arc": arc["id"], "action": action,
                    "signal_seq": sig.get("seq"),
                    "signal_type": sig["type"], "did": did},
    })
    entry = nerve_state["arcs"].setdefault(arc["id"], {})
    entry["last_fired"] = sig["ts"]
    entry["fires"] = entry.get("fires", 0) + 1
    return f"FIRED {arc['id']} ({action}) on signal #{sig.get('seq')} " \
           f"{sig['type']} — {did} [reflex record #{rec['seq']}]"


def cmd_run_arcs(args):
    nerve_state = load_nerve_state()
    arcs = load_arcs(nerve_state)
    signals = read_signals()
    processed = nerve_state.get("processed_seq", 0)
    fresh = [s for s in signals
             if s.get("seq", 0) > processed and s.get("type")
             not in ("reflex_fired", "reflex_suppressed")]
    if not fresh:
        print(f"run-arcs: no new signals since seq {processed}; "
              f"{open_item_count()} open reflex item(s).")
        return 0
    lines = []
    for sig in fresh:
        matched = [a for a in arcs
                   if a["trigger_type"] == sig["type"]
                   and condition_matches(a.get("condition"),
                                         sig.get("payload"))]
        if not matched:
            lines.append(f"signal #{sig.get('seq')} {sig['type']}: "
                         f"no arc matches — logged, ignored")
            continue
        for arc in matched:
            if not arc["enabled"]:
                lines.append(f"signal #{sig.get('seq')} {sig['type']}: "
                             f"arc {arc['id']} is DISABLED — skipped")
                continue
            last = parse_ts(arc.get("_last_fired"))
            sig_ts = parse_ts(sig["ts"]) or datetime.now(timezone.utc)
            if last and (sig_ts - last).total_seconds() < float(
                    arc.get("cooldown_secs", 0)):
                entry = nerve_state["arcs"].setdefault(arc["id"], {})
                entry["suppressed"] = entry.get("suppressed", 0) + 1
                append_signal({
                    "ts": now_iso(), "source": "nerve",
                    "type": "reflex_suppressed",
                    "payload": {"arc": arc["id"],
                                "signal_seq": sig.get("seq"),
                                "reason": "cooldown"},
                })
                lines.append(f"signal #{sig.get('seq')} {sig['type']}: "
                             f"arc {arc['id']} SUPPRESSED by cooldown "
                             f"({arc.get('cooldown_secs')}s) — not "
                             f"re-fired")
                continue
            lines.append(fire_arc(arc, sig, nerve_state))
            arc["_last_fired"] = sig["ts"]
    # F-10: mark processed only up to the newest signal that existed
    # when this run STARTED. Re-reading the log length here used to
    # count (and silently skip) real signals appended by another
    # process during the run. Reflex records appended above carry
    # higher seqs but are type-filtered out of `fresh` next run.
    nerve_state["processed_seq"] = max(
        [processed] + [s.get("seq", 0) for s in signals])
    save_nerve_state(nerve_state)
    for ln in lines:
        print(ln)
    print(f"run-arcs done: {len(fresh)} signal(s) evaluated, "
          f"{open_item_count()} open reflex item(s).")
    return 0


def cmd_unfreeze(args):
    if not os.path.exists(FREEZE_PATH):
        print("no freeze is set — dispatch is not frozen.")
        return 0
    try:
        with open(FREEZE_PATH, "r", encoding="utf-8") as fh:
            freeze = json.load(fh)
        if not isinstance(freeze, dict):
            freeze = {}
    except (OSError, json.JSONDecodeError) as exc:
        # F-02: a corrupt/partial freeze must still be liftable —
        # this command is the ONLY recovery path.
        print(f"warning: freeze.json is unreadable ({exc}); "
              f"lifting it anyway")
        freeze = {}
    os.remove(FREEZE_PATH)
    rec = append_signal({
        "ts": now_iso(), "source": args.source or "cli",
        "type": "dispatch_unfrozen",
        "payload": freeze,
    })
    print(f"freeze lifted (was set by arc {freeze.get('arc', '?')} at "
          f"{freeze.get('set_at', '?')}); recorded as signal "
          f"#{rec['seq']}. recommend accepts new starts again.")
    return 0


# ---------------------------------------------------------------------------
# arcs list / enable / disable
# ---------------------------------------------------------------------------
def cmd_arcs(args):
    nerve_state = load_nerve_state()
    if args.action in ("enable", "disable"):
        arcs = load_arcs(nerve_state)
        if args.id not in [a["id"] for a in arcs]:
            print(f"unknown arc {args.id!r}; valid: "
                  f"{', '.join(a['id'] for a in arcs)}", file=sys.stderr)
            return 2
        entry = nerve_state["arcs"].setdefault(args.id, {})
        entry["enabled"] = (args.action == "enable")
        save_nerve_state(nerve_state)
        print(f"arc {args.id} {'ENABLED' if args.action == 'enable' else 'DISABLED'}"
              f" (override saved in nerve-state.json)")
        return 0
    arcs = load_arcs(nerve_state)
    print("REFLEX ARCS (reflexes.json; nerves react, they never decide):")
    for a in arcs:
        state = "ON " if a["enabled"] else "OFF"
        print(f"  [{state}] {a['id']:<22} {a['trigger_type']:<18} -> "
              f"{a['action']:<16} cooldown {a.get('cooldown_secs', 0)}s "
              f"| fires {a.get('_fires', 0)}, suppressed "
              f"{a.get('_suppressed', 0)}")
        print(f"        {a['name']}")
    print(f"open reflex items: {open_item_count()}")
    return 0


def cmd_queue(args):
    ensure_queue()
    with open(QUEUE_PATH, "r", encoding="utf-8") as fh:
        sys.stdout.write(fh.read())
    return 0


# ---------------------------------------------------------------------------
# sense: proprioception — the body reporting where its own limbs are,
# from on-disk records only. No network probing in v1; anything the
# records don't support is UNKNOWN, said plainly. One exception: the
# Flipper RF limb, whose presence only a live probe can settle — it is
# probed through flipper.py's own status route (PnP enumeration over
# Star Forge SSH), and reads UNKNOWN whenever that probe fails.
# ---------------------------------------------------------------------------
def _age_str(ts, at):
    if not ts:
        return "UNKNOWN"
    delta = (at - ts).total_seconds()
    if delta < 90:
        return f"{delta:.0f}s ago"
    if delta < 5400:
        return f"{delta / 60:.0f}m ago"
    if delta < 172800:
        return f"{delta / 3600:.1f}h ago"
    return f"{delta / 86400:.1f}d ago"


def sense_limbic(at):
    if not os.path.exists(HORMONES_PATH):
        return {"status": "UNKNOWN", "note": "no hormones.json in the "
                "state dir — the endocrine layer has not run here"}
    try:
        with open(HORMONES_PATH, "r", encoding="utf-8") as fh:
            s = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {"status": "UNKNOWN", "note": "hormones.json is "
                "corrupt/unreadable — endocrine.py state quarantines "
                "and resets it"}
    events_path = os.path.join(STATE_DIR, "events.jsonl")
    if os.path.exists(events_path):
        with open(events_path, "r", encoding="utf-8") as fh:
            s["event_count"] = sum(1 for ln in fh if ln.strip())
    h = s.get("hormones", {})
    levels = {k: round(v.get("level", 0), 1) for k, v in h.items()}
    recovery = (levels.get("cortisol", 0) >= 85
                or levels.get("melatonin", 0) >= 75)
    return {
        "status": "ok",
        "event_count": s.get("event_count"),
        "last_tick": s.get("last_tick"),
        "last_seen": _age_str(parse_ts(s.get("last_tick")), at),
        "levels": levels,
        "recovery_mode": recovery,
        "active_persona": s.get("active_persona"),
    }


def sense_heartbeat(at):
    path = HEARTBEAT_PATH
    if not os.path.exists(path) and STATE_DIR != HERE:
        alt = os.path.join(HERE, "heartbeat.md")
        if os.path.exists(alt):
            path = alt
    if not os.path.exists(path):
        return {"status": "UNKNOWN",
                "note": "no heartbeat.md on disk — the heartbeat "
                        "writer has not left a record v1 can read"}
    with open(path, "r", encoding="utf-8") as fh:
        lines = [ln.strip() for ln in fh if ln.strip()]
    last = lines[-1] if lines else ""
    m = re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?", last)
    ts = parse_ts(m.group(0).replace(" ", "T")) if m else None
    if ts and ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return {"status": "ok" if ts else "UNKNOWN",
            "last_line": last[:160],
            "last_seen": _age_str(ts, at),
            "lines": len(lines)}


def sense_claims(at):
    if not os.path.exists(CLAIMS_PATH):
        return {"status": "UNKNOWN", "note": f"no claims file at "
                f"{CLAIMS_PATH}"}
    with open(CLAIMS_PATH, "r", encoding="utf-8") as fh:
        text = fh.read()
    active_section = text.split("## ACTIVE", 1)[-1].split("## DONE", 1)[0]
    lanes = []
    for ln in active_section.splitlines():
        ln = ln.strip()
        if "|" in ln and not ln.startswith("#"):
            m = re.search(r"\d{4}-\d{2}-\d{2}( \d{2}:\d{2})?", ln)
            lanes.append({"claim": ln[:140],
                          "last_seen": m.group(0) if m else "UNKNOWN"})
    return {"status": "ok", "active_lanes": lanes,
            "active_count": len(lanes)}


def sense_flipper(at):
    """Flipper RF limb, via flipper.py's own status probe (live PnP
    enumeration on Star Forge). Present/absent only when the probe
    actually answered; any probe failure is UNKNOWN — never a guess."""
    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import flipper
        status, _code = flipper.gather_status()
    except Exception as exc:  # noqa: BLE001 — proprioception must not die
        return {"status": "UNKNOWN",
                "note": f"flipper.py status probe failed ({exc})"}
    if not isinstance(status, dict) or status.get("present") is None:
        err = (status or {}).get("probe_error", "no probe result")
        return {"status": "UNKNOWN",
                "note": f"Star Forge unreachable — Flipper presence "
                        f"cannot be settled ({err})"}
    lv = status.get("last_verified_cli") or {}
    return {
        "status": "connected" if status["present"] else "absent",
        "present": bool(status["present"]),
        "mode": status.get("mode"),
        "serial_port": status.get("serial_port"),
        "host": status.get("host"),
        "checked_at": status.get("checked_at"),
        "cli_reachable": status.get("cli_reachable"),
        "name": lv.get("hardware_name"),
        "firmware": lv.get("firmware_version"),
        "last_verified_cli": lv.get("verified_at"),
    }


def cmd_sense(args):
    at = datetime.now(timezone.utc)
    signals = read_signals()
    last_sig = signals[-1] if signals else None
    snap = {
        "generated_at": now_iso(),
        "limbic": sense_limbic(at),
        "heartbeat": sense_heartbeat(at),
        "fleet_claims": sense_claims(at),
        "flipper": sense_flipper(at),
        "reflex_queue_open": open_item_count(),
        "dispatch_frozen": os.path.exists(FREEZE_PATH),
        "signals": {
            "count": len(signals),
            "last": ({"type": last_sig.get("type"),
                      "ts": last_sig.get("ts"),
                      "last_seen": _age_str(parse_ts(last_sig.get("ts")),
                                            at)}
                     if last_sig else None),
        },
        "machines": {
            "status": "UNKNOWN",
            "note": "v1 reads on-disk records only and does no network "
                    "probing — machine last-seen is UNKNOWN unless a "
                    "record on disk says otherwise",
        },
    }
    with open(PROPRIO_JSON, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, indent=2)
        fh.write("\n")

    lb, hb, cl = snap["limbic"], snap["heartbeat"], snap["fleet_claims"]
    fl = snap["flipper"]
    md = ["# Proprioception — where the body's limbs are",
          f"_generated {snap['generated_at']} by nerve.py sense "
          f"(on-disk records only, no network probing — except the "
          f"Flipper limb, probed live via flipper.py)_", ""]
    if lb.get("status") == "ok":
        lv = ", ".join(f"{k} {v:g}" for k, v in lb["levels"].items())
        md.append(f"- **LIMBIC (endocrine layer):** alive — "
                  f"{lb['event_count']} events logged, last tick "
                  f"{lb['last_seen']}. Levels: {lv}. Recovery mode: "
                  f"{'ON' if lb['recovery_mode'] else 'off'}. Persona: "
                  f"{lb['active_persona'] or 'none'}.")
    else:
        md.append(f"- **LIMBIC (endocrine layer):** UNKNOWN — "
                  f"{lb.get('note')}")
    if hb.get("status") == "ok":
        md.append(f"- **Heartbeat:** last beat {hb['last_seen']} "
                  f"({hb['lines']} line(s) on record).")
    else:
        md.append(f"- **Heartbeat:** UNKNOWN — {hb.get('note')}")
    if cl.get("status") == "ok":
        md.append(f"- **Fleet lanes (claims board):** "
                  f"{cl['active_count']} active claim(s).")
        for lane in cl["active_lanes"]:
            md.append(f"  - {lane['claim']} — last seen "
                      f"{lane['last_seen']}")
    else:
        md.append(f"- **Fleet lanes (claims board):** UNKNOWN — "
                  f"{cl.get('note')}")
    if fl.get("status") == "connected":
        md.append(f"- **Flipper Zero \"Yiger\" (RF limb):** CONNECTED — "
                  f"{fl.get('mode')} mode on {fl.get('serial_port')} "
                  f"({fl.get('host')}); firmware {fl.get('firmware')} "
                  f"(device facts last CLI-verified "
                  f"{fl.get('last_verified_cli')}).")
    elif fl.get("status") == "absent":
        md.append(f"- **Flipper Zero \"Yiger\" (RF limb):** ABSENT — "
                  f"live PnP enumeration via {fl.get('host')} found no "
                  f"Flipper in normal or DFU mode.")
    else:
        md.append(f"- **Flipper Zero \"Yiger\" (RF limb):** UNKNOWN — "
                  f"{fl.get('note')}")
    md.append(f"- **Reflex queue:** {snap['reflex_queue_open']} open "
              f"item(s). Dispatch frozen: "
              f"{'YES' if snap['dispatch_frozen'] else 'no'}.")
    if snap["signals"]["last"]:
        ls = snap["signals"]["last"]
        md.append(f"- **Signal bus:** {snap['signals']['count']} "
                  f"record(s); last was {ls['type']} "
                  f"{ls['last_seen']}.")
    else:
        md.append("- **Signal bus:** no signals recorded yet.")
    md.append(f"- **Machines:** UNKNOWN — {snap['machines']['note']}.")
    text = "\n".join(md) + "\n"
    with open(PROPRIO_MD, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(text)
    print(f"(snapshot written to {PROPRIO_JSON} + {PROPRIO_MD})")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="nerve.py", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sg = sub.add_parser("signal")
    sg.add_argument("type")
    sg.add_argument("--source")
    sg.add_argument("--payload", help="JSON object")
    sub.add_parser("run-arcs")
    sub.add_parser("sense")
    uf = sub.add_parser("unfreeze")
    uf.add_argument("--source")
    sub.add_parser("queue")
    ar = sub.add_parser("arcs")
    ar.add_argument("action", nargs="?", default="list",
                    choices=["list", "enable", "disable"])
    ar.add_argument("id", nargs="?")
    args = ap.parse_args(argv)
    with state_lock():
        if args.cmd == "signal":
            return cmd_signal(args)
        if args.cmd == "run-arcs":
            return cmd_run_arcs(args)
        if args.cmd == "sense":
            return cmd_sense(args)
        if args.cmd == "unfreeze":
            return cmd_unfreeze(args)
        if args.cmd == "queue":
            return cmd_queue(args)
        if args.cmd == "arcs":
            return cmd_arcs(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
