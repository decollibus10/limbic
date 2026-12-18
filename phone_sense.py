#!/usr/bin/env python3
"""phone_sense.py — the phone bridge for LIMBIC's nervous system.

Christian's iPhone 14 Pro Max is a sense organ for the fleet. This bridge
owns SIGNAL SHAPING + INGESTION; the pulls themselves happen through
Ember's agent-side transports, because those transports only exist there:

  - location  <- device.invoke `location.get` on the paired iPhone
                 (returns latitude/longitude/accuracy/address/timestamp)
  - activity  <- /opt/hatch/bin/health-cli query metrics --provider
                 healthkit (step_count, flights_climbed,
                 distance_walking_running_meters)
  - sleep     <- /opt/hatch/bin/health-cli query sessions --provider
                 healthkit --category sleep

The lane running the pull saves the raw JSON, then hands it to this bridge:

  phone_sense.py location  --from-json pull.json [--state-dir DIR]
  phone_sense.py activity  --from-json pull.json [--date YYYY-MM-DD]
  phone_sense.py sleep     --from-json pull.json

Each op builds one nerve signal and emits it through nerve.py into the
target state dir (LIMBIC_STATE_DIR env, or --state-dir, defaulting to
nerve.py's own default). Signals emitted:

  location_update {lat, lon, accuracy_m, address, observed_at, at_home}
  activity_report {date, steps, flights_climbed, distance_m,
                   coverage_complete}
  sleep_report    {status: "ok", sessions, hours_total, latest_end}
                  or {status: "no_data", sessions: 0, hours_total: null}
                  when Apple Health holds no sleep records — the honest
                  gap is itself the signal (Christian's sleep is tracked
                  by his Amazfit Band 7 / Zepp, which does not write
                  sleep into Apple Health as of Dec 18, 2026).

HOME: Christian's recorded home area, 40.3306, -74.2558 (12 Tharp Ln,
Marlboro NJ). at_home = within 0.5 miles (804.672 m) of that center.

Sight and sound are NOT in this bridge: the paired-device command
inventory exposes no camera or microphone capture. They are STAGED via
an iOS Shortcut bridge — see PHONE-SENSES.md in this folder.
"""

import argparse
import json
import math
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HOME_LAT, HOME_LON = 40.3306, -74.2558
HOME_RADIUS_M = 804.672  # 0.5 miles
SOURCE = "phone-14-pro-max"


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def emit(state_dir, signal_type, payload):
    env = dict(os.environ)
    if state_dir:
        env["LIMBIC_STATE_DIR"] = state_dir
    cmd = [sys.executable, os.path.join(HERE, "nerve.py"), "signal",
           signal_type, "--source", SOURCE, "--payload", json.dumps(payload)]
    out = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"nerve.py signal failed: {out.stderr.strip()}")
    return out.stdout.strip()


def unwrap(raw):
    """device.invoke results sometimes arrive wrapped in an envelope."""
    if isinstance(raw, dict) and "payload_json" in raw:
        pj = raw["payload_json"]
        return json.loads(pj) if isinstance(pj, str) else pj
    return raw


def cmd_location(args):
    raw = unwrap(load_json(args.from_json))
    lat, lon = float(raw["latitude"]), float(raw["longitude"])
    dist = haversine_m(HOME_LAT, HOME_LON, lat, lon)
    payload = {
        "lat": lat,
        "lon": lon,
        "accuracy_m": raw.get("accuracy_meters"),
        "address": raw.get("address"),
        "observed_at": raw.get("timestamp"),
        "distance_from_home_m": round(dist, 1),
        "at_home": dist <= HOME_RADIUS_M,
    }
    print(emit(args.state_dir, "location_update", payload))
    print(json.dumps(payload, indent=1))
    return 0


def cmd_activity(args):
    raw = load_json(args.from_json)
    records = raw.get("records", [])
    if not records:
        raise SystemExit("activity pull held no records — nothing to emit.")
    rec = None
    if args.date:
        rec = next((r for r in records if r.get("date") == args.date), None)
        if rec is None:
            raise SystemExit(f"no activity record for {args.date}")
    else:
        rec = records[-1]
    payload = {
        "date": rec.get("date"),
        "steps": rec.get("step_count"),
        "flights_climbed": rec.get("flights_climbed"),
        "distance_m": (round(rec["distance_walking_running_meters"], 1)
                       if rec.get("distance_walking_running_meters") is not None
                       else None),
        "coverage_complete": raw.get("coverage", {}).get("complete"),
    }
    print(emit(args.state_dir, "activity_report", payload))
    print(json.dumps(payload, indent=1))
    return 0


def cmd_sleep(args):
    raw = load_json(args.from_json)
    records = raw.get("records", [])
    if not records:
        payload = {
            "status": "no_data",
            "sessions": 0,
            "hours_total": None,
            "note": ("Apple Health holds zero sleep records for Christian "
                     "(sessions category record_count 0, Dec 18 2026). "
                     "Sleep is tracked on his Amazfit Band 7 / Zepp, which "
                     "does not write sleep into Apple Health."),
        }
    else:
        total_sec = 0.0
        latest_end = None
        for r in records:
            dur = (r.get("sleep_duration_sec")
                   or r.get("duration_sec") or 0)
            total_sec += float(dur)
            end = r.get("end_datetime")
            if end and (latest_end is None or end > latest_end):
                latest_end = end
        payload = {
            "status": "ok",
            "sessions": len(records),
            "hours_total": round(total_sec / 3600.0, 2),
            "latest_end": latest_end,
        }
    print(emit(args.state_dir, "sleep_report", payload))
    print(json.dumps(payload, indent=1))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state-dir", default=None,
                    help="nerve state dir (default: LIMBIC_STATE_DIR / harness)")
    sub = ap.add_subparsers(dest="op", required=True)
    for name in ("location", "activity", "sleep"):
        sp = sub.add_parser(name)
        sp.add_argument("--from-json", required=True,
                        help="raw pull JSON saved by the pulling lane")
        if name == "activity":
            sp.add_argument("--date", default=None,
                            help="record date (default: last record)")
    args = ap.parse_args()
    return {"location": cmd_location,
            "activity": cmd_activity,
            "sleep": cmd_sleep}[args.op](args)


if __name__ == "__main__":
    raise SystemExit(main())
