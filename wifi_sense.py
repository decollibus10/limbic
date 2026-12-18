#!/usr/bin/env python3
"""wifi_sense.py — host analyzer for the LIMBIC WiFi CSI sense.

The sensor is an ESP32-S2 (Flipper Wi-Fi dev board) running
wifi-sense/firmware: it associates to Christian's home AP, pings the
gateway so frames keep flowing, and streams per-frame Channel State
Information amplitudes over USB serial:

  CSI <seq> <rssi> <channel> <n> <a0> ... <a(n-1)>
  RSSI <seq> <rssi> <channel>            (1 Hz; Tier-2 fallback feed)
  # ...                                   (status lines, logged only)

A body moving in the RF path — including through a wall — makes the
per-subcarrier amplitudes jitter. Still air leaves them nearly flat.
This analyzer keeps a sliding window of frames, computes the mean
per-subcarrier variance of per-frame amplitude-normalized frames
(the "motion metric" — normalization divides out AGC/gain drift),
calibrates a still-room
baseline from the first seconds of a run, and emits nerve signals on
transitions, exactly the way eyes.py / phone_sense.py do:

  wifi_motion {metric, baseline_mean, threshold_hi, mode, ...}
  wifi_still  {metric, baseline_mean, threshold_lo, mode, ...}

Signals go through nerve.py into the target state dir (LIMBIC_STATE_DIR
env or --state-dir). If the board only ever sends RSSI lines (CSI
unavailable), the same machinery runs on the RSSI series with a longer
window — Tier 2: cruder, shorter range, honestly labeled mode="rssi".

Usage:
  wifi_sense.py selftest [--out-dir DIR]
  wifi_sense.py analyze --input FILE|- [--state-dir DIR] [--emit]
                        [--calib-secs 20]
  wifi_sense.py serial --port COM5 [--baud 115200] [--state-dir DIR]
                       [--emit] [--record FILE] [--calib-secs 20]

analyze accepts bare firmware lines, or lines prefixed with an epoch
timestamp ("<float> CSI ...") as written by `serial --record`, so a
recorded stream replays with true timing.
"""

import argparse
import json
import math
import os
import random
import subprocess
import sys
import time
from collections import deque
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = "wifi-sense-s2"

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET = None


def after_hours_now():
    """23:00-06:00 ET — same night-watch stamp eyes.py uses."""
    if ET is None:
        return None
    hour = datetime.now(ET).hour
    return hour >= 23 or hour < 6


# ----------------------------------------------------------------------
# Core: windowed variance metric + baseline calibration + hysteresis
# ----------------------------------------------------------------------
class MotionSense:
    def __init__(self, calib_secs=20.0, csi_window=2.0, rssi_window=20.0):
        self.calib_secs = calib_secs
        self.csi_window = csi_window
        self.rssi_window = rssi_window
        self.by_len = {}            # subcarrier count -> deque[(t, vec)]
        self.rssi = deque()         # (t, rssi)
        self.mode = None            # 'csi' once a CSI frame lands
        self.t0 = None
        self.calib = []             # metric samples during calibration
        self.calibrated = False
        self.base_mean = None
        self.base_sd = None
        self.hi = None
        self.lo = None
        self.state = "still"
        self._above = 0
        self._below = 0
        self.last_metric = None
        self._trim_cache = {}

    # -- ingestion ----------------------------------------------------
    def feed_csi(self, t, values):
        if self.t0 is None:
            self.t0 = t
        self.mode = "csi"
        vec = tuple(float(v) for v in values)
        dq = self.by_len.setdefault(len(vec), deque())
        dq.append((t, vec))
        return self._step(t)

    def feed_rssi(self, t, rssi):
        if self.t0 is None:
            self.t0 = t
        if self.mode is None:
            self.mode = "rssi"
        self.rssi.append((t, float(rssi)))
        if self.mode == "rssi":
            return self._step(t)
        return []

    # -- metric -------------------------------------------------------
    def _trim_idx(self, n):
        if n not in self._trim_cache:
            edge = max(1, int(n * 0.08))
            idx = [i for i in range(edge, n - edge) if i != n // 2]
            self._trim_cache[n] = idx
        return self._trim_cache[n]

    def _csi_metric(self, t):
        best = None
        for n, dq in self.by_len.items():
            while dq and dq[0][0] < t - self.csi_window:
                dq.popleft()
            if len(dq) >= 8 and dq[-1][0] - dq[0][0] >= self.csi_window * 0.5:
                if best is None or len(dq) > len(best):
                    best = dq
        if best is None:
            return None
        idx = self._trim_idx(len(best[0][1]))
        # Per-frame amplitude normalization (Dec 18, 2026): divide each
        # frame by its own mean amplitude (over the trimmed subcarriers
        # the metric uses) before the variance computation. Raw CSI
        # amplitudes ride the receiver's AGC/gain drift, which swamps
        # the body-motion component in the raw variance; dividing out
        # the frame's common gain leaves the per-subcarrier *shape*
        # jitter, which is what a moving body actually disturbs. The
        # metric is then a dimensionless relative variance.
        frames = []
        for _, vec in best:
            fmean = sum(vec[i] for i in idx) / len(idx)
            if fmean > 0:
                frames.append(tuple(v / fmean for v in vec))
            else:
                frames.append(vec)
        nf = len(frames)
        total = 0.0
        for i in idx:
            mean = sum(f[i] for f in frames) / nf
            total += sum((f[i] - mean) ** 2 for f in frames) / nf
        return total / len(idx)

    def _rssi_metric(self, t):
        while self.rssi and self.rssi[0][0] < t - self.rssi_window:
            self.rssi.popleft()
        if len(self.rssi) < 6:
            return None
        vals = [v for _, v in self.rssi]
        mean = sum(vals) / len(vals)
        return sum((v - mean) ** 2 for v in vals) / len(vals)

    def metric(self, t):
        if self.mode == "csi":
            return self._csi_metric(t)
        if self.mode == "rssi":
            return self._rssi_metric(t)
        return None

    # -- state machine --------------------------------------------------
    def _finish_calibration(self):
        n = len(self.calib)
        self.base_mean = sum(self.calib) / n
        var = sum((m - self.base_mean) ** 2 for m in self.calib) / n
        self.base_sd = math.sqrt(var)
        if self.mode == "rssi":
            # The RSSI metric is a variance of ~20 samples — intrinsically
            # noisy (chi-square), so it needs wider bands than CSI's
            # average over ~50 subcarriers x ~60 frames.
            self.hi = self.base_mean + max(6 * self.base_sd,
                                           0.6 * self.base_mean + 0.05)
            self.lo = self.base_mean + max(3 * self.base_sd,
                                           0.3 * self.base_mean + 0.02)
        else:
            # CSI metric is the normalized (dimensionless) variance —
            # purely relative bands. The old +0.02/+0.01 absolute floors
            # were raw-amplitude-scale constants; at normalized scale
            # (~1e-4..1e-2) they would sit far above any real motion.
            self.hi = self.base_mean + max(4 * self.base_sd,
                                           0.35 * self.base_mean)
            self.lo = self.base_mean + max(2 * self.base_sd,
                                           0.15 * self.base_mean)
        self.calibrated = True

    def _step(self, t):
        m = self.metric(t)
        if m is None:
            return []
        self.last_metric = m
        if not self.calibrated:
            if t - self.t0 <= self.calib_secs:
                self.calib.append(m)
                return []
            if len(self.calib) >= 10:
                self._finish_calibration()
            else:
                return []          # not enough still data yet; keep waiting
        events = []
        payload = {
            "metric": round(m, 4),
            "baseline_mean": round(self.base_mean, 4),
            "baseline_sd": round(self.base_sd, 4),
            "mode": self.mode,
            "metric_kind": ("normalized_variance" if self.mode == "csi"
                            else "variance"),
            "after_hours": after_hours_now(),
        }
        enter_votes = 3 if self.mode == "csi" else 5
        if m > self.hi:
            self._above += 1
            self._below = 0
            if self.state == "still" and self._above >= enter_votes:
                self.state = "motion"
                payload["threshold_hi"] = round(self.hi, 4)
                events.append(("wifi_motion", payload))
        elif m < self.lo:
            self._below += 1
            self._above = 0
            if self.state == "motion" and self._below >= 5:
                self.state = "still"
                payload["threshold_lo"] = round(self.lo, 4)
                events.append(("wifi_still", payload))
        else:
            self._above = 0
            self._below = 0
        return events


# ----------------------------------------------------------------------
# Line parsing (bare firmware lines, or "<epoch> CSI ..." recordings)
# ----------------------------------------------------------------------
def parse_line(line):
    parts = line.strip().split()
    if not parts:
        return None
    t = None
    if parts[0] not in ("CSI", "RSSI", "#"):
        try:
            t = float(parts[0])
            parts = parts[1:]
        except ValueError:
            return None
        if not parts:
            return None
    if parts[0] == "#":
        return ("note", " ".join(parts[1:]))
    try:
        if parts[0] == "CSI" and len(parts) >= 6:
            n = int(parts[4])
            amps = [int(x) for x in parts[5:5 + n]]
            if len(amps) == n:
                return ("csi", t, amps)
        elif parts[0] == "RSSI" and len(parts) >= 4:
            return ("rssi", t, int(parts[2]))
    except ValueError:
        return None
    return None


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


def drive(lines, sense, on_event, clock_offset=0.0):
    """Feed parsed lines into a MotionSense. Timestamps embedded in the
    stream win; otherwise arrival time is used."""
    for raw in lines:
        parsed = parse_line(raw)
        if parsed is None:
            continue
        kind = parsed[0]
        if kind == "note":
            continue
        t = parsed[1] if parsed[1] is not None else time.time() + clock_offset
        if kind == "csi":
            events = sense.feed_csi(t, parsed[2])
        else:
            events = sense.feed_rssi(t, parsed[2])
        for etype, payload in events:
            on_event(t, etype, payload)


# ----------------------------------------------------------------------
# Synthetic data — the self-test's still room and moving body
# ----------------------------------------------------------------------
def synth_csi(seed=7):
    """30 fps. 0-35s still (amp noise sigma 1.1), 35-70s motion (40% of
    subcarriers disturbed, sigma ~7 + slow fades), 70-95s still."""
    rng = random.Random(seed)
    n = 64
    base = [rng.uniform(25, 85) for _ in range(n)]
    hot = [i for i in range(n) if rng.random() < 0.4]
    walk = {i: 0.0 for i in hot}
    out = []
    t = 0.0
    while t < 95.0:
        moving = 35.0 <= t < 70.0
        amps = []
        for i in range(n):
            v = base[i] + rng.gauss(0, 1.1)
            if moving and i in walk:
                walk[i] += rng.gauss(0, 2.2)
                walk[i] = max(-16.0, min(16.0, walk[i]))
                v += walk[i] + 5.0 * math.sin(t * 1.7 + i)
            amps.append(max(0, int(round(v))))
        out.append((t, amps))
        t += 1.0 / 30.0
    return out


def synth_rssi(seed=11):
    """1 Hz. Still: -52 dBm sigma 0.35. Motion: random-walk disturbance."""
    rng = random.Random(seed)
    out = []
    level = -52.0
    for s in range(120):
        moving = 45 <= s < 85
        if moving:
            level += rng.gauss(0, 1.1)
            level = max(-58.0, min(-46.0, level))
            v = level + rng.gauss(0, 0.4)
        else:
            # The body leaves the path: RSSI settles back within a
            # couple of samples, it does not ramp for ten seconds.
            level += (-52.0 - level) * 0.5
            v = level + rng.gauss(0, 0.35)
        out.append((float(s), v))
    return out


def run_selftest(out_dir=None):
    ok = True

    sense = MotionSense(calib_secs=20.0)
    fired = []
    phase_metric = {"still1": [], "motion": [], "still2": []}
    for t, amps in synth_csi():
        events = sense.feed_csi(t, amps)
        for etype, payload in events:
            fired.append((round(t, 1), etype, payload["metric"]))
        if sense.last_metric is not None:
            key = "still1" if t < 35 else ("motion" if t < 70 else "still2")
            phase_metric[key].append(sense.last_metric)

    def mean(xs):
        return sum(xs) / len(xs) if xs else float("nan")

    s1, mo, s2 = (mean(phase_metric[k]) for k in ("still1", "motion", "still2"))
    motions = [f for f in fired if f[1] == "wifi_motion"]
    stills = [f for f in fired if f[1] == "wifi_still"]
    print(f"[csi] baseline mean={sense.base_mean:.3f} sd={sense.base_sd:.3f} "
          f"hi={sense.hi:.3f} lo={sense.lo:.3f}")
    print(f"[csi] metric means: still#1={s1:.3f} motion={mo:.3f} "
          f"still#2={s2:.3f}  motion/still ratio={mo / s1:.1f}x")
    print(f"[csi] transitions: {fired}")
    if not (len(motions) == 1 and 35.0 <= motions[0][0] < 70.0):
        print("[csi] FAIL: expected exactly one wifi_motion inside the "
              "motion window")
        ok = False
    if not (len(stills) == 1 and stills[0][0] >= 70.0):
        print("[csi] FAIL: expected exactly one wifi_still after motion ends")
        ok = False
    if not mo > 5 * s1:
        print("[csi] FAIL: motion metric does not separate (>5x still)")
        ok = False

    rsense = MotionSense(calib_secs=25.0)
    rfired = []
    rmetrics = {"still": [], "motion": []}
    for t, v in synth_rssi():
        for etype, payload in rsense.feed_rssi(t, v):
            rfired.append((round(t, 1), etype, payload["metric"]))
        if rsense.last_metric is not None:
            rmetrics["motion" if 45 <= t < 85 else "still"].append(
                rsense.last_metric)
    print(f"[rssi] baseline mean={rsense.base_mean:.4f} "
          f"sd={rsense.base_sd:.4f} hi={rsense.hi:.4f}")
    print(f"[rssi] metric means: still={mean(rmetrics['still']):.4f} "
          f"motion={mean(rmetrics['motion']):.4f}  transitions: {rfired}")
    if not any(e[1] == "wifi_motion" and 45 <= e[0] < 85 for e in rfired):
        print("[rssi] FAIL: no wifi_motion during the RSSI motion window")
        ok = False
    if not any(e[1] == "wifi_still" and e[0] >= 85 for e in rfired):
        print("[rssi] FAIL: no wifi_still after the RSSI motion window")
        ok = False

    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "synthetic-stream.txt")
        with open(path, "w", encoding="utf-8") as fh:
            for t, amps in synth_csi():
                fh.write(f"{t:.3f} CSI 1 -50 6 {len(amps)} " +
                         " ".join(str(a) for a in amps) + "\n")
        print(f"[data] synthetic stream written: {path}")

    print("SELFTEST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


# ----------------------------------------------------------------------
# CLI modes
# ----------------------------------------------------------------------
def cmd_selftest(args):
    return run_selftest(args.out_dir)


def cmd_analyze(args):
    sense = MotionSense(calib_secs=args.calib_secs)
    if args.input == "-":
        src = sys.stdin
    else:
        try:
            src = open(args.input, "r", encoding="utf-8")
        except OSError as e:
            raise SystemExit(f"cannot open input {args.input}: "
                             f"{e.strerror or e}")

    def on_event(t, etype, payload):
        print(f"[{t:.1f}] {etype} {json.dumps(payload)}")
        if args.emit:
            print("  ->", emit(args.state_dir, etype, payload))

    drive(src, sense, on_event)
    if src is not sys.stdin:
        src.close()
    print(f"analyze done: mode={sense.mode} calibrated={sense.calibrated} "
          f"baseline={sense.base_mean} last_metric={sense.last_metric} "
          f"final_state={sense.state}")
    return 0


def cmd_serial(args):
    try:
        import serial  # pyserial — present on Star Forge (pip, Dec 18)
    except ImportError:
        print("pyserial not installed on this machine "
              "(pip install pyserial)", file=sys.stderr)
        return 2
    sense = MotionSense(calib_secs=args.calib_secs)
    rec = open(args.record, "a", encoding="utf-8") if args.record else None
    print(f"opening {args.port} @ {args.baud} — calibrating "
          f"{args.calib_secs:.0f}s: keep the room still")
    try:
        with serial.Serial(args.port, args.baud, timeout=2) as ser:
            while True:
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", "replace")
                if rec:
                    rec.write(f"{time.time():.3f} {line}")
                    rec.flush()
                parsed = parse_line(line)
                if parsed is None:
                    continue
                if parsed[0] == "note":
                    print("board:", parsed[1])
                    continue
                t = time.time()
                events = (sense.feed_csi(t, parsed[2]) if parsed[0] == "csi"
                          else sense.feed_rssi(t, parsed[2]))
                for etype, payload in events:
                    print(f"[{datetime.now().isoformat(timespec='seconds')}] "
                          f"{etype} {json.dumps(payload)}")
                    if args.emit:
                        print("  ->", emit(args.state_dir, etype, payload))
    except KeyboardInterrupt:
        print(f"\nstopped: mode={sense.mode} baseline={sense.base_mean} "
              f"final_state={sense.state}")
    finally:
        if rec:
            rec.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="op", required=True)

    sp = sub.add_parser("selftest")
    sp.add_argument("--out-dir", default=None,
                    help="also write the synthetic CSI stream here")
    sp.set_defaults(fn=cmd_selftest)

    sp = sub.add_parser("analyze")
    sp.add_argument("--input", required=True, help="stream file, or - stdin")
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--calib-secs", type=float, default=20.0)
    sp.add_argument("--emit", action="store_true",
                    help="emit wifi_motion/wifi_still via nerve.py")
    sp.set_defaults(fn=cmd_analyze)

    sp = sub.add_parser("serial")
    sp.add_argument("--port", required=True)
    sp.add_argument("--baud", type=int, default=115200)
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--calib-secs", type=float, default=20.0)
    sp.add_argument("--record", default=None,
                    help="append timestamped raw lines to this file")
    sp.add_argument("--emit", action="store_true")
    sp.set_defaults(fn=cmd_serial)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
