#!/usr/bin/env python3
"""
eyes.py - OBSBOT eyes+ears bridge for the fleet nervous system.

The OBSBOT Tiny 2 Lite lives on Star Forge and only opens inside Christian's
interactive session, so a "look" / "listen" works like this:

  1. Trigger C:\\Users\\c10de\\obsbot\\sense.py on Star Forge via the
     ObsBotSense one-shot scheduled task (interactive session, Dec 17 pattern).
     sense.py captures frames, runs the vision description LOCALLY on Star
     Forge (Ollama qwen3-vl:8b), samples mic levels with ffmpeg, deletes the
     temp audio, and writes sense_result.json.
  2. Pull the result JSON + frames back here as WORKING COPIES.
  3. Frame-difference the center frame against the previous look's reference
     thumbnail (a 160x90 grayscale derivative - the only visual artifact kept).
  4. Emit sense signals as JSON lines. Working-copy frames are then DELETED.
     Raw frames/audio never leave Star Forge except as these deleted working
     copies; only derived signals travel.

Signals emitted:
  look:    look_report (always), person_present | person_absent,
           room_lit | room_dark, motion_detected (only when differencing trips)
  listen:  listen_report (always), sound_spike (peak >= -20 dBFS)

Usage:
  python3 eyes.py look   [--state-dir DIR] [--out signals.jsonl]
  python3 eyes.py listen [--window 10] [--state-dir DIR] [--out signals.jsonl]
  python3 eyes.py sense  [--window 10] [--state-dir DIR] [--out signals.jsonl]
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

import numpy as np
from PIL import Image

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - zoneinfo is stdlib on py3.9+
    ET = None


def after_hours_now():
    """True during the night-watch window 23:00-06:00 ET. The sensory
    organ stamps this on alert signals; nerve.py's night-watch arcs key
    off it (the arc engine's conditions are payload-field checks)."""
    if ET is None:
        return None
    hour = datetime.now(ET).hour
    return hour >= 23 or hour < 6

SF_HOST = "c10de@100.115.149.127"
SF_SENSE_DIR = "C:/Users/c10de/obsbot/sense"
SSH_OPTS = [
    "-o", "ProxyCommand=python3 /home/hatch/workspace/pxconn2.py %h %p",
    "-o", "IdentitiesOnly=yes",
    "-i", os.path.expanduser("~/.ssh/id_ed25519"),
    "-o", "UserKnownHostsFile=" + os.path.expanduser("~/.ssh/known_hosts"),
    "-o", "ConnectTimeout=25",
]
HARNESS_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE_DIR = os.path.join(HARNESS_DIR, ".eyes-state")

LIT_MEAN_BRIGHTNESS = 40.0     # Dec 17: dark room ~3/255, lit room far above
MOTION_MEAN_DIFF = 6.0         # mean abs diff (0-255) vs previous look
MOTION_FRAC_CHANGED = 0.02     # fraction of pixels changing by > 25
SPIKE_PEAK_DBFS = -20.0        # listen: peak at/above this counts as a spike
REF_W, REF_H = 160, 90
POLL_TIMEOUT_S = 420


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def ssh(remote_cmd, timeout=60):
    env = dict(os.environ, PXPORT="3130")
    return subprocess.run(["ssh", *SSH_OPTS, SF_HOST, remote_cmd],
                          capture_output=True, text=True, timeout=timeout, env=env)


def scp_from(remote_path, local_path, timeout=120):
    env = dict(os.environ, PXPORT="3130")
    return subprocess.run(["scp", *SSH_OPTS, f"{SF_HOST}:{remote_path}", local_path],
                          capture_output=True, text=True, timeout=timeout, env=env)


def trigger_sense(mode, window):
    cmd = ("powershell -NoProfile -ExecutionPolicy Bypass "
           f"-File C:\\Users\\c10de\\obsbot\\run_sense.ps1 -Mode {mode} -Window {window}")
    res = ssh(cmd, timeout=90)
    if res.returncode != 0:
        raise RuntimeError(f"sense trigger failed: {res.stderr.strip()[-300:]}")
    return res.stdout.strip()


def wait_for_result(triggered_at):
    """Poll Star Forge until sense_done.flag exists, then pull result JSON."""
    deadline = time.time() + POLL_TIMEOUT_S
    while time.time() < deadline:
        res = ssh("if exist C:\\Users\\c10de\\obsbot\\sense\\sense_done.flag "
                  "(echo DONE) else (echo WAIT)", timeout=45)
        if "DONE" in res.stdout:
            with tempfile.NamedTemporaryFile("r", suffix=".json", delete=False) as tf:
                tmp = tf.name
            try:
                got = scp_from(f"{SF_SENSE_DIR}/sense_result.json", tmp)
                if got.returncode == 0:
                    try:
                        with open(tmp, encoding="utf-8") as fh:
                            result = json.load(fh)
                        started = datetime.fromisoformat(result["ts"])
                    except (json.JSONDecodeError, OSError, KeyError,
                            ValueError):
                        # F-18: a result file still being written
                        # (partial JSON) is a retry, not a crash.
                        result = None
                    if result is not None:
                        if started.tzinfo is None:
                            # F-18: naive stamps (Star Forge local
                            # clock) attach the trigger's tz instead
                            # of raising TypeError mid-poll.
                            started = started.replace(
                                tzinfo=triggered_at.tzinfo)
                        if started >= triggered_at:
                            return result
            finally:
                os.unlink(tmp)
        time.sleep(4)
    raise TimeoutError(f"sense job produced no result within {POLL_TIMEOUT_S}s")


def gray_thumb(path):
    img = Image.open(path).convert("L").resize((REF_W, REF_H))
    return np.asarray(img, dtype=np.float32)


def diff_vs_reference(center_path, state_dir):
    """Return (mean_abs_diff, frac_changed, note). Keeps only the thumb."""
    cur = gray_thumb(center_path)
    ref_path = os.path.join(state_dir, "ref_center.npy")
    diff = None
    if os.path.exists(ref_path):
        ref = np.load(ref_path)
        d = np.abs(cur - ref)
        diff = (round(float(d.mean()), 2),
                round(float((d > 25).mean()), 4),
                "vs previous look")
    else:
        diff = (None, None, "no previous reference - baseline stored")
    os.makedirs(state_dir, exist_ok=True)
    np.save(ref_path, cur)
    return diff


def build_signals(mode, result, diff):
    signals = []

    def emit(type_, payload):
        signals.append({"ts": now_iso(), "type": type_,
                        "source": "obsbot", "payload": payload})

    if mode in ("look", "sense") and result.get("captures"):
        vision = result.get("vision") or {}
        bright = (result.get("brightness") or {}).get("center")
        mean_diff, frac_changed, diff_note = diff if diff else (None, None, "n/a")
        emit("look_report", {
            "scene_text": vision.get("text"),
            "vision_error": vision.get("error"),
            "brightness_center": bright,
            "diff_mean_abs": mean_diff,
            "diff_frac_changed": frac_changed,
            "diff_note": diff_note,
            "camera_home": result.get("camera_home"),
            "frames": ["center", "left", "right"],
        })
        if vision.get("person_present") is True:
            emit("person_present", {"via": "qwen3-vl:8b on Star Forge"})
        elif vision.get("person_present") is False:
            emit("person_absent", {"via": "qwen3-vl:8b on Star Forge"})
        if bright is not None:
            emit("room_lit" if bright >= LIT_MEAN_BRIGHTNESS else "room_dark",
                 {"brightness_center": bright, "threshold": LIT_MEAN_BRIGHTNESS})
        if (mean_diff is not None and mean_diff >= MOTION_MEAN_DIFF
                and frac_changed >= MOTION_FRAC_CHANGED):
            emit("motion_detected", {"mean_abs_diff": mean_diff,
                                     "frac_changed": frac_changed,
                                     "after_hours": after_hours_now()})
    if mode in ("listen", "sense") and result.get("audio"):
        audio = result["audio"]
        emit("listen_report", {
            "mean_db": audio.get("mean_db"),
            "peak_db": audio.get("peak_db"),
            "window_s": audio.get("window_s"),
            "spike_threshold_dbfs": SPIKE_PEAK_DBFS,
            "device": audio.get("device"),
        })
        peak = audio.get("peak_db")
        if peak is not None and peak >= SPIKE_PEAK_DBFS:
            emit("sound_spike", {"peak_db": peak,
                                 "mean_db": audio.get("mean_db"),
                                 "after_hours": after_hours_now()})
    return signals


def run(mode, window, state_dir, out_path, keep_work=False):
    triggered_at = datetime.now().astimezone()
    note = trigger_sense(mode, window)
    result = wait_for_result(triggered_at)

    workdir = tempfile.mkdtemp(prefix="eyes-work-")
    diff = None
    try:
        if mode in ("look", "sense") and result.get("captures"):
            center_local = os.path.join(workdir, "look_center.jpg")
            got = scp_from(f"{SF_SENSE_DIR}/look_center.jpg", center_local)
            if got.returncode == 0 and os.path.exists(center_local):
                diff = diff_vs_reference(center_local, state_dir)
            else:
                # F-18(3): a failed frame pull is a failed look, not
                # a note inside an otherwise-successful one.
                raise RuntimeError(
                    f"frame pull failed: {got.stderr.strip()[-200:]}")
    finally:
        if not keep_work:
            shutil.rmtree(workdir, ignore_errors=True)  # working copies deleted

    signals = build_signals(mode, result, diff)
    lines = [json.dumps(s) for s in signals]
    for line in lines:
        print(line)
    if out_path:
        with open(out_path, "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
    if result.get("errors"):
        print(json.dumps({"ts": now_iso(), "type": "sense_errors",
                          "source": "obsbot", "payload": result["errors"]}),
              file=sys.stderr)
    print(f"# trigger: {note}", file=sys.stderr)
    return signals, result


def main(argv=None):
    ap = argparse.ArgumentParser(prog="eyes")
    ap.add_argument("mode", choices=["look", "listen", "sense"])
    ap.add_argument("--window", type=int, default=10)
    ap.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    ap.add_argument("--out", default=None, help="append signals JSONL to this file")
    ap.add_argument("--keep-work", action="store_true",
                    help="debug: do not delete pulled working-copy frames")
    args = ap.parse_args(argv)
    try:
        signals, result = run(args.mode, args.window, args.state_dir,
                              args.out, args.keep_work)
    except (RuntimeError, TimeoutError) as exc:
        print(f"eyes: {exc}", file=sys.stderr)
        return 1
    # F-18(2): a failed sense (reported errors, or nothing captured
    # so zero signals were built) must not exit 0 like a quiet room.
    if result.get("errors"):
        print(f"eyes: sense reported errors: {result['errors']}",
              file=sys.stderr)
        return 1
    if not signals:
        print("eyes: sense produced no signals — treating as failure",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
