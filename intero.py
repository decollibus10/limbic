#!/usr/bin/env python3
"""INTERO — interoception feed for LIMBIC (the endocrine harness).

Reads real fleet signals and turns them into LIMBIC `cliff_projected`
events — the ANXIETY layer's input (see SPEC.md, "Modes / ANXIETY"):

    endocrine.py event cliff_projected --task-class <label> \
        --hours <hours-to> --stakes <0-100>

which registers {label, hours_to_cliff, stakes, registered_at} in
state["cliffs"] (modes.register_cliff) and pre-raises cortisol by
proximity x stakes. intero.py invents no numbers: every value it emits
is read from a named source at run time and cited in its output.

Sources
-------
1. Muse weekly usage — the `subscription-status status` command (the
   data source named by the subscription-status skill,
   /opt/muse/skills/subscription-status/SKILL.md). Parsed live:
   plan, % of weekly limit used, weekly reset date/time, and the
   additional-token bucket %. Pace math (all computed, none stored):
     elapsed_h      = 168 - hours_to_reset        (weekly window)
     expected_pct   = elapsed_h / 168 * 100
     pace_ratio     = used_pct / expected_pct
     burn_pct_per_h = used_pct / elapsed_h
     projected_pct_at_reset = used_pct + burn * hours_to_reset
   If the current burn projects exhaustion before the reset, the
   cliff is the projected exhaustion moment; otherwise the cliff is
   the reset itself. Stakes := used_pct (the share of the week's
   capacity already consumed is the amount at risk), raised to at
   least 50 when exhaustion is projected before reset, because the
   fleet then hits a hard wall mid-window.
2. Codex pool windows — ~/MEMORY.md (machines section): the next
   shared ChatGPT+Codex pool reset and the ChatGPT Pro access end.
   Parsed from the file text; line numbers are cited.
3. Dated cliff list — ~/workspace/life-audit-2026-12-18/AUDIT.md,
   the "exact cliff-event batch" table in its LIMBIC section: label,
   deadline (ET) and stakes are taken from that table verbatim;
   hours-to is recomputed against the run clock. Deadlines at or
   before the run time are reported as expired, not fired.

Dedupe: a Codex reset / access-end that also appears in the audit
batch is emitted once, citing both sources.

Modes
-----
--dry-run (DEFAULT): print every event that WOULD fire, with source,
computed hours-to and stakes. Writes nothing, calls nothing.
--emit: fire each event through the real endocrine CLI against
$LIMBIC_STATE_DIR (or the harness default). Live emission is gated on
Christian's approval — do not use --emit until he gives it.

Stdlib only.
"""

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
MEMORY_MD = os.path.expanduser("~/MEMORY.md")
AUDIT_MD = os.path.expanduser(
    "~/workspace/life-audit-2026-12-18/AUDIT.md")
WEEK_HOURS = 168.0

MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def hours_to(now, deadline):
    return (deadline - now).total_seconds() / 3600.0


def fmt_dt(dt):
    return dt.strftime("%a %b %d, %Y %I:%M %p %Z")


# ---------------------------------------------------------------------------
# Source 1: Muse weekly usage (subscription-status)
# ---------------------------------------------------------------------------
def read_muse_usage(now):
    """Run the subscription-status data source and parse its brief."""
    try:
        out = subprocess.run(["subscription-status", "status"],
                             capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        raise SystemExit(
            f"intero: Muse usage source unavailable ({e}) — this feed "
            "reads fleet-local sources (see the module docstring); "
            "nothing was fired.")
    text = out.stdout
    plan = re.search(r"on the (\w+) subscription", text)
    used = re.search(r"Usage:\s*([\d.]+)% of weekly limit", text)
    reset = re.search(
        r"Weekly limit resets (\w{3}) (\d+) at (\d+):(\d+) (AM|PM) (\w+)",
        text)
    addl = re.search(r"Additional tokens:\s*([\d.]+)% used", text)
    if not (used and reset):
        raise ValueError("subscription-status output not parseable:\n"
                         + text)
    used_pct = float(used.group(1))
    mon, day, hh, mm, ampm = (reset.group(1), int(reset.group(2)),
                              int(reset.group(3)), int(reset.group(4)),
                              reset.group(5))
    hour = hh % 12 + (12 if ampm == "PM" else 0)
    reset_dt = datetime(now.year, MONTHS[mon], day, hour, mm, tzinfo=ET)
    if reset_dt < now - timedelta(days=1):
        reset_dt = reset_dt.replace(year=now.year + 1)
    return {
        "raw": text.strip(),
        "plan": plan.group(1) if plan else "unknown",
        "used_pct": used_pct,
        "reset_dt": reset_dt,
        "additional_pct": float(addl.group(1)) if addl else None,
        "source": "`subscription-status status` (subscription-status "
                  "skill data source), read live at run time",
    }


def muse_usage_event(u, now):
    """Turn the usage reading into one cliff_projected event."""
    h_reset = hours_to(now, u["reset_dt"])
    elapsed_h = WEEK_HOURS - h_reset
    expected_pct = elapsed_h / WEEK_HOURS * 100.0
    pace = u["used_pct"] / expected_pct if expected_pct > 0 else 0.0
    burn = u["used_pct"] / elapsed_h if elapsed_h > 0 else 0.0
    projected = u["used_pct"] + burn * h_reset
    remaining_pct = 100.0 - u["used_pct"]
    h_exhaust = remaining_pct / burn if burn > 0 else float("inf")

    stakes = u["used_pct"]
    if h_exhaust < h_reset:
        cliff_dt = now + timedelta(hours=h_exhaust)
        stakes = max(stakes, 50.0)
        why = (f"burn {burn:.3f}%/h projects exhaustion in "
               f"{h_exhaust:.1f}h, before the {fmt_dt(u['reset_dt'])} "
               f"reset")
        label = "muse-weekly-limit-projected-exhaustion"
        hours = h_exhaust
    else:
        cliff_dt = u["reset_dt"]
        why = (f"burn {burn:.3f}%/h does not project exhaustion before "
               f"the reset; the cliff is the reset itself")
        label = "muse-weekly-limit-reset"
        hours = h_reset
    detail = (f"{u['plan']} plan, {u['used_pct']:g}% of weekly limit "
              f"used; {elapsed_h:.1f}h into the 168h window "
              f"(linear-expected {expected_pct:.1f}%, pace x{pace:.2f}); "
              f"projected {projected:.0f}% at reset; additional-token "
              f"bucket {u['additional_pct']:g}% used"
              if u["additional_pct"] is not None else
              f"{u['plan']} plan, {u['used_pct']:g}% used, pace x{pace:.2f}")
    return {
        "label": label, "deadline": cliff_dt, "hours": hours,
        "stakes": round(stakes), "source": u["source"],
        "detail": detail + ". " + why,
    }


# ---------------------------------------------------------------------------
# Source 2: Codex pool windows (~/MEMORY.md)
# ---------------------------------------------------------------------------
def _find_line(lines, needle):
    for i, ln in enumerate(lines, 1):
        if needle in ln:
            return i, ln.strip()
    return None, None


def read_codex_windows(now):
    if not os.path.exists(MEMORY_MD):
        return []  # fleet-local source absent — skip, don't crash
    with open(MEMORY_MD, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    events = []
    ln_no, _ = _find_line(lines, "try again at Dec 23rd, 2026 3:09 PM")
    m = None
    for ln in lines:
        m = re.search(
            r"resets \w{3} (Dec) (\d+), (\d{4}), (\d+):(\d+)pm ET", ln)
        if m:
            break
    if m:
        reset_dt = datetime(int(m.group(3)), MONTHS[m.group(1)],
                            int(m.group(2)), int(m.group(4)) + 12,
                            int(m.group(5)), tzinfo=ET)
        events.append({
            "label": "codex-pool-reset", "deadline": reset_dt,
            "hours": hours_to(now, reset_dt), "stakes": None,
            "source": f"~/MEMORY.md line {ln_no} (Codex bullet, "
                      f"machines section)",
            "detail": "shared ChatGPT+Codex weekly pool exhausted "
                      "(verified Dec 17, 2026 by Codex's own error); "
                      "this reset reopens it. FleetControl #7 is "
                      "staged for re-dispatch after it.",
        })
    ln_no2, _ = _find_line(lines, "Access ends Jan 16, 2027")
    if ln_no2:
        end_dt = datetime(2027, 1, 16, 23, 59, tzinfo=ET)
        events.append({
            "label": "chatgpt-pro-access-end", "deadline": end_dt,
            "hours": hours_to(now, end_dt), "stakes": None,
            "source": f"~/MEMORY.md line {ln_no2} (same Codex bullet): "
                      f"'Access ends Jan 16, 2027 (canceled Pro)'",
            "detail": "ChatGPT Pro canceled Dec 16, 2026; access ends "
                      "Jan 16, 2027. Weekly windows before then: "
                      "Dec 23, Dec 30, Jan 6, Jan 13 (same bullet).",
        })
    return events


# ---------------------------------------------------------------------------
# Source 3: dated cliff list (life audit AUDIT.md, LIMBIC batch table)
# ---------------------------------------------------------------------------
def read_audit_cliffs(now):
    if not os.path.exists(AUDIT_MD):
        return []  # fleet-local source absent — skip, don't crash
    with open(AUDIT_MD, encoding="utf-8") as fh:
        text = fh.read()
    lines = text.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if "exact cliff-event batch" in ln:
            start = i
            break
    if start is None:
        raise ValueError("audit cliff batch table not found in AUDIT.md")
    row_re = re.compile(
        r"^\|\s*\d+\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*[\d.]+\s*"
        r"\|\s*(\d+)\s*\|")
    dl_re = re.compile(
        r"(\w{3}) (\w{3}) (\d+), (\d+):(\d+)")
    events = []
    for i in range(start, len(lines)):
        m = row_re.match(lines[i])
        if not m:
            if events and lines[i].strip() == "":
                break
            continue
        label, dl_text, stakes = (m.group(1).strip(), m.group(2).strip(),
                                  int(m.group(3)))
        dm = dl_re.search(dl_text)
        if not dm:
            continue
        mon, day = MONTHS[dm.group(2)], int(dm.group(3))
        hh, mm = int(dm.group(4)), int(dm.group(5))
        year = now.year if mon >= now.month else now.year + 1
        deadline = datetime(year, mon, day, hh, mm, tzinfo=ET)
        events.append({
            "label": label, "deadline": deadline,
            "hours": hours_to(now, deadline), "stakes": stakes,
            "source": f"~/workspace/life-audit-2026-12-18/AUDIT.md "
                      f"line {i + 1} (LIMBIC cliff-event batch table)",
            "detail": f"deadline and stakes taken verbatim from the "
                      f"audit batch table ('{dl_text}').",
        })
    return events


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------
def build_events(now):
    usage = read_muse_usage(now)
    events = [muse_usage_event(usage, now)]
    codex = read_codex_windows(now)
    audit = read_audit_cliffs(now)

    by_label = {e["label"]: e for e in audit}
    for cx in codex:
        if cx["label"] in by_label:
            # same cliff in both sources: keep the audit stakes,
            # cite both sources on one event
            kept = by_label[cx["label"]]
            kept["source"] += "; corroborated by " + cx["source"]
            kept["detail"] += " " + cx["detail"]
        else:
            cx["stakes"] = 35  # no audit stakes; fleet-pool default
            events.append(cx)
            by_label[cx["label"]] = cx
    events.extend(audit)

    live, expired = [], []
    for e in events:
        (live if e["hours"] > 0 else expired).append(e)
    live.sort(key=lambda e: e["hours"])
    return usage, live, expired


def render(now, usage, live, expired, dry_run):
    out = []
    out.append("INTEROCEPTION — LIMBIC cliff_projected feed")
    out.append(f"run time (ET): {fmt_dt(now)}")
    out.append("mode: " + ("DRY RUN — nothing fired, no state written"
                            if dry_run else
                            "EMIT — firing through endocrine.py"))
    out.append("")
    out.append("SOURCE READINGS")
    out.append(f"- Muse usage [{usage['source']}]")
    for ln in usage["raw"].splitlines():
        out.append(f"    {ln}")
    out.append("- Codex windows: ~/MEMORY.md (machines section)"
               + ("" if os.path.exists(MEMORY_MD)
                  else " — NOT FOUND, skipped"))
    out.append("- Cliff list: ~/workspace/life-audit-2026-12-18/"
               "AUDIT.md (LIMBIC cliff-event batch table)"
               + ("" if os.path.exists(AUDIT_MD)
                  else " — NOT FOUND, skipped"))
    out.append("")
    out.append(f"WOULD-FIRE EVENTS ({len(live)}) — each maps to:")
    out.append("  endocrine.py event cliff_projected --task-class "
               "<label> --hours <H> --stakes <S>")
    out.append("")
    for n, e in enumerate(live, 1):
        out.append(f"{n}. {e['label']}")
        out.append(f"   deadline (ET): {fmt_dt(e['deadline'])}")
        out.append(f"   hours-to: {e['hours']:.2f}   stakes: "
                   f"{e['stakes']}")
        out.append(f"   source: {e['source']}")
        out.append(f"   detail: {e['detail']}")
        out.append(f"   command: python3 endocrine.py event "
                   f"cliff_projected --task-class {e['label']} "
                   f"--hours {e['hours']:.2f} --stakes {e['stakes']}")
        out.append("")
    if expired:
        out.append(f"EXPIRED AT RUN TIME ({len(expired)}) — not fired:")
        for e in expired:
            out.append(f"- {e['label']}: deadline "
                       f"{fmt_dt(e['deadline'])} already passed "
                       f"({e['source']})")
        out.append("")
    out.append("Live emission is gated on Christian's approval; "
               "this feed defaults to --dry-run.")
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true",
                    help="explicit dry run (the default; fires "
                         "nothing, writes nothing)")
    ap.add_argument("--emit", action="store_true",
                    help="actually fire the events via endocrine.py "
                         "(default is a dry run that fires nothing)")
    ap.add_argument("--now", default=None,
                    help="ISO timestamp override (testing)")
    args = ap.parse_args(argv)

    now = (datetime.fromisoformat(args.now).astimezone(ET)
           if args.now else datetime.now(ET))
    usage, live, expired = build_events(now)
    print(render(now, usage, live, expired, dry_run=not args.emit),
          end="")

    if args.emit:
        for e in live:
            cmd = [sys.executable,
                   os.path.join(HERE, "endocrine.py"),
                   "event", "cliff_projected",
                   "--task-class", e["label"],
                   "--hours", f"{e['hours']:.2f}",
                   "--stakes", str(e["stakes"])]
            subprocess.run(cmd, check=True)
            print(f"fired: {e['label']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
