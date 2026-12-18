#!/usr/bin/env python3
"""vitals.py — breathing / heart-rate estimation for the LIMBIC WiFi CSI sense.

What the data is (verified Dec 18, 2026 against firmware/main/main.c):
the ESP32-S2 firmware's CSI callback receives raw int8 I/Q pairs in
data->buf, computes amp = lrintf(sqrtf(I^2 + Q^2)) per subcarrier, prints
ONLY the rounded amplitude, and discards phase on-device. The recorded
captures therefore carry per-subcarrier AMPLITUDE only — no phase, no I/Q,
and phase is unrecoverable from them (amplitude rounding alone would kill
it). This module estimates vitals from amplitude:

  * Breathing (0.1-0.5 Hz): chest motion modulates multipath, so a
    periodic component at the breathing rate genuinely appears in CSI
    amplitude. Published amplitude-only systems do recover breathing,
    noisier than phase-based ones. Worth estimating.
  * Heart (0.8-2.0 Hz): the heartbeat's amplitude signature is ~an order
    of magnitude weaker than breathing's, and breathing HARMONICS
    (2x/3x/4x the breathing rate) land squarely in the heart band. Any
    heart-band peak that matches a breathing harmonic is reported as
    such — unattributable — never as a heart rate.

Method: parse a capture -> uniform resample (~20 fps) -> per-subcarrier
cleaning (dead-carrier drop, median filter, MAD clip, detrend) -> score
subcarriers by in-band spectral prominence -> sign-aligned weighted
composite -> FFT band-pass -> periodogram peak (parabolic-interpolated)
with an autocorrelation cross-check -> sliding-window estimates with a
median/IQR summary. numpy only; no scipy.

Phase mode (added Dec 18, 2026): the phase firmware appends integer-
degree phases after a `` P `` separator —
``CSI <seq> <rssi> <channel> <n> <a0> ... <a(n-1)> P <p0> ... <p(n-1)>``.
Old amplitude-only captures parse identically (phases come back None).
Raw ESP32 phase carries per-packet CFO/SFO offsets, so phase mode first
sanitizes per frame — unwrap phase across subcarriers, remove the
per-frame linear fit (slope+offset) — then runs the SAME estimation and
validation machinery on the sanitized phase time series. A band is only
reported "detected" by --validate when it beats its shuffle null,
agrees across split halves, and clusters across subcarriers; the heart
band additionally has to clear the breathing-harmonic guard.

Usage:
  vitals.py analyze --input CAPTURE.txt [--json] [--mode auto|amplitude|phase]
  vitals.py analyze --input CAPTURE.txt --validate [--mode ...]
"""

import argparse
import json
import math
import re
import sys

import numpy as np

ANSI = re.compile(r"\x1b\[[0-9;]*m")

BANDS = {
    "breathing": (0.10, 0.50, 30.0),   # Hz lo, Hz hi, window secs
    "heart": (0.80, 2.00, 60.0),
}


# ----------------------------------------------------------------------
# Capture loading (mirrors wifi_sense.py's line format; also splits
# frames that the serial log glued onto one line)
# ----------------------------------------------------------------------
def _load_frames(path):
    """Parse raw frames: list of (t, amps_list, phases_list_or_None)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = ANSI.sub("", fh.read())
    except OSError as e:
        raise SystemExit(f"cannot read capture file {path}: "
                         f"{e.strerror or e}")
    frames = []
    for tok in re.split(r"(?=\d{10}\.\d+ )", raw):
        m = re.match(r"(\d{10}\.\d+) (.*)", tok.strip(), re.S)
        if not m:
            continue
        t = float(m.group(1))
        for seg in m.group(2).split("CSI "):
            parts = seg.split()
            if len(parts) < 5:
                continue
            try:
                n = int(parts[3])
                vals = [int(x) for x in parts[4:4 + n]]
            except ValueError:
                continue
            if len(vals) != n or n < 16:
                continue
            phases = None
            # phase firmware: " P " separator then n integer degrees
            if len(parts) > 4 + n and parts[4 + n] == "P":
                try:
                    pv = [int(x) for x in parts[5 + n:5 + 2 * n]]
                except ValueError:
                    pv = []
                if len(pv) == n:
                    phases = pv
            frames.append((t, vals, phases))
    if not frames:
        raise SystemExit(f"no CSI frames parsed from {path}")
    # modal frame length wins
    from collections import Counter
    n_mode = Counter(len(v) for _, v, _p in frames).most_common(1)[0][0]
    frames = [(t, v, p) for t, v, p in frames if len(v) == n_mode]
    frames.sort(key=lambda fv: fv[0])
    return frames


def load_capture(path):
    """Return (t, amps) — t: (m,) float seconds from capture start,
    amps: (m, n) float array of per-subcarrier amplitudes for the modal
    frame length. Frames with other lengths are dropped."""
    frames = _load_frames(path)
    t = np.array([f[0] for f in frames], dtype=float)
    t -= t[0]
    amps = np.array([f[1] for f in frames], dtype=float)
    return t, amps


def load_capture_with_phase(path):
    """Return (t, amps, phases) — phases is an (m, n) float array of
    integer degrees (-180..180) when the capture carries the phase
    line format, else None. Frames in a mixed capture that lack phase
    get NaN rows (and are excluded from the phase live mask)."""
    frames = _load_frames(path)
    t = np.array([f[0] for f in frames], dtype=float)
    t -= t[0]
    amps = np.array([f[1] for f in frames], dtype=float)
    if not any(f[2] is not None for f in frames):
        return t, amps, None
    n = amps.shape[1]
    phases = np.full((len(frames), n), np.nan)
    for i, (_t, _v, p) in enumerate(frames):
        if p is not None:
            phases[i] = p
    return t, amps, phases


# ----------------------------------------------------------------------
# Signal conditioning
# ----------------------------------------------------------------------
def resample_uniform(t, amps):
    dt = float(np.median(np.diff(t)))
    fs = 1.0 / dt
    grid = np.arange(t[0], t[-1], dt)
    out = np.empty((len(grid), amps.shape[1]))
    for j in range(amps.shape[1]):
        out[:, j] = np.interp(grid, t, amps[:, j])
    return grid, out, fs


def clean(amps):
    """Drop dead subcarriers; per-subcarrier median filter (w=3), MAD
    clip, detrend. Returns cleaned array with the same column count
    (dead columns zeroed) plus the live-column mask."""
    x = amps.copy()
    med = np.median(x, axis=0)
    spread = np.std(x, axis=0)
    live = (med > 1.0) & (spread > 1e-6)
    # median filter width 3 along time
    xp = np.pad(x, ((1, 1), (0, 0)), mode="edge")
    x = np.median(np.stack([xp[:-2], xp[1:-1], xp[2:]]), axis=0)
    for j in range(x.shape[1]):
        if not live[j]:
            x[:, j] = 0.0
            continue
        m = np.median(x[:, j])
        mad = np.median(np.abs(x[:, j] - m)) * 1.4826 + 1e-9
        x[:, j] = np.clip(x[:, j], m - 5 * mad, m + 5 * mad)
        # detrend: remove best-fit line
        tt = np.arange(len(x))
        a, b = np.polyfit(tt, x[:, j], 1)
        x[:, j] -= a * tt + b
    return x, live


def sanitize_phase(phases_deg, amps=None):
    """Sanitize raw CSI phase (the standard published recipe).

    Per frame: unwrap phase across subcarriers, then remove the
    per-frame linear fit over subcarrier index — this kills the
    CFO/SFO slope+offset each packet carries. What remains is the
    per-subcarrier phase residual time series (radians), in which
    body motion (breathing / heartbeat) appears as a temporal
    modulation. Returns (residuals, live_mask). A subcarrier is dead
    when its raw phase never varies, when >10% of its frames are
    missing, or when its amplitude is dead (amp carries no signal to
    have a meaningful phase).

    The unwrap is slope-aided rather than a plain np.unwrap across
    the row: plain unwrap breaks wherever a block of dead subcarriers
    interrupts the row (the phase step across the gap exceeds 180 deg
    and every subcarrier past the gap inherits a wrong, time-varying
    2pi multiple — verified on the synthetic noise stream, where it
    manufactured a fake breathing-band peak common to all carriers).
    Here each frame's slope is estimated robustly as the median
    wrapped step between adjacent live subcarriers, the frame is
    demodulated by that slope and its circular-mean offset, and only
    then is the residual linear fit removed. On gap-free frames this
    is the same operation as unwrap + detrend."""
    ph = np.asarray(phases_deg, dtype=float)
    m, n = ph.shape
    missing_frac = np.mean(~np.isfinite(ph), axis=0) if m else np.zeros(n)
    with np.errstate(invalid="ignore"):
        raw_std = np.nanstd(ph, axis=0)
    raw_std = np.where(np.isfinite(raw_std), raw_std, 0.0)
    live = (raw_std > 1e-9) & (missing_frac <= 0.10)
    if amps is not None:
        live &= np.median(amps, axis=0) > 1.0
    live_idx = np.where(live)[0]
    resid = np.zeros((m, n))
    if len(live_idx) < 4 or m == 0:
        return resid, live
    k_live = live_idx.astype(float)
    for i in range(m):
        row = ph[i, live_idx]
        bad = ~np.isfinite(row)
        if bad.any():
            good = ~bad
            if good.sum() < 4:
                continue
            row = row.copy()
            row[bad] = np.interp(k_live[bad], k_live[good], row[good])
        # robust per-frame slope: median wrapped adjacent step (deg)
        steps = (np.diff(row) + 180.0) % 360.0 - 180.0
        dk = np.diff(k_live)
        slope = float(np.median(steps / dk))
        # demodulate slope + circular-mean offset, back to (-180, 180]
        y = row - slope * k_live
        off = np.degrees(np.arctan2(
            np.mean(np.sin(np.deg2rad(y))), np.mean(np.cos(np.deg2rad(y)))))
        r = (y - off + 180.0) % 360.0 - 180.0
        # remove the residual linear fit over subcarrier index
        a, b = np.polyfit(k_live, r, 1)
        resid[i, live_idx] = np.deg2rad(r - (a * k_live + b))
    resid_std = np.std(resid, axis=0)
    live &= resid_std > 1e-9
    resid[:, ~live] = 0.0
    return resid, live


def clean_phase(x, live):
    """Phase counterpart of clean(): median filter (w=3), MAD clip,
    detrend per live subcarrier; dead columns stay zeroed. The live
    mask comes from sanitize_phase (phase residuals have ~zero median,
    so clean()'s amplitude live test does not apply)."""
    x = x.copy()
    xp = np.pad(x, ((1, 1), (0, 0)), mode="edge")
    x = np.median(np.stack([xp[:-2], xp[1:-1], xp[2:]]), axis=0)
    for j in range(x.shape[1]):
        if not live[j]:
            x[:, j] = 0.0
            continue
        m = np.median(x[:, j])
        mad = np.median(np.abs(x[:, j] - m)) * 1.4826 + 1e-9
        x[:, j] = np.clip(x[:, j], m - 5 * mad, m + 5 * mad)
        tt = np.arange(len(x))
        a, b = np.polyfit(tt, x[:, j], 1)
        x[:, j] -= a * tt + b
    return x, live


def welch_psd(x, fs, nseg=1024):
    """Averaged periodogram of a 1-D signal. Returns (freqs, power)."""
    nseg = min(nseg, len(x))
    if nseg < 16:
        return np.array([0.0]), np.array([0.0])
    win = np.hanning(nseg)
    step = max(1, nseg // 2)
    acc = None
    cnt = 0
    for s in range(0, len(x) - nseg + 1, step):
        seg = x[s:s + nseg] * win
        p = np.abs(np.fft.rfft(seg)) ** 2
        acc = p if acc is None else acc + p
        cnt += 1
    if cnt == 0:
        seg = x * np.hanning(len(x))
        acc = np.abs(np.fft.rfft(seg)) ** 2
        cnt = 1
    freqs = np.fft.rfftfreq(nseg, 1.0 / fs)
    return freqs, acc / cnt


def bandpass(x, fs, lo, hi):
    n = len(x)
    spec = np.fft.rfft(x * np.hanning(n))
    freqs = np.fft.rfftfreq(n, 1.0 / fs)
    spec[(freqs < lo) | (freqs > hi)] = 0.0
    return np.fft.irfft(spec, n)


def peak_in_band(freqs, power, lo, hi):
    """Strongest peak in [lo, hi], parabolic-interpolated, with a
    prominence = peak / median in-band power."""
    m = (freqs >= lo) & (freqs <= hi)
    if not m.any():
        return None
    f_b, p_b = freqs[m], power[m]
    k = int(np.argmax(p_b))
    f_peak = float(f_b[k])
    if 0 < k < len(p_b) - 1:
        y0, y1, y2 = math.log(p_b[k - 1] + 1e-30), math.log(p_b[k] + 1e-30), \
            math.log(p_b[k + 1] + 1e-30)
        denom = (y0 - 2 * y1 + y2)
        if denom != 0:
            shift = 0.5 * (y0 - y2) / denom
            df = float(f_b[1] - f_b[0]) if len(f_b) > 1 else 0.0
            f_peak = float(f_b[k] + shift * df)
    prominence = float(p_b[k] / (np.median(p_b) + 1e-30))
    return f_peak, prominence


def autocorr_rate(x, fs, lo, hi):
    """Cross-check: strongest autocorrelation peak whose lag corresponds
    to a rate in [lo, hi]. Returns Hz or None."""
    x = x - np.mean(x)
    ac = np.correlate(x, x, mode="full")[len(x) - 1:]
    if ac[0] <= 0:
        return None
    ac /= ac[0]
    lag_lo = int(fs / hi)
    lag_hi = min(int(fs / lo), len(ac) - 1)
    if lag_hi <= lag_lo + 1:
        return None
    seg = ac[lag_lo:lag_hi]
    k = int(np.argmax(seg))
    if seg[k] < 0.15:      # too weak to corroborate anything
        return None
    return fs / (lag_lo + k)


# ----------------------------------------------------------------------
# Estimation
# ----------------------------------------------------------------------
def composite_for_band(x, live, fs, lo, hi, top_k=8):
    """Score live subcarriers by in-band prominence, take the best few,
    sign-align them against the strongest, and average (weighted by
    prominence). Returns (composite, used_columns, best_prominence)."""
    scored = []
    for j in range(x.shape[1]):
        if not live[j]:
            continue
        freqs, power = welch_psd(x[:, j], fs)
        pk = peak_in_band(freqs, power, lo, hi)
        if pk:
            scored.append((pk[1], j, pk[0]))
    if not scored:
        return None, [], 0.0
    scored.sort(reverse=True)
    chosen = scored[:top_k]
    ref = x[:, chosen[0][1]]
    comp = np.zeros(len(x))
    wsum = 0.0
    for prom, j, _f in chosen:
        col = x[:, j]
        if np.corrcoef(col, ref)[0, 1] < 0:
            col = -col
        comp += prom * col
        wsum += prom
    return comp / wsum, [j for _p, j, _f in chosen], chosen[0][0]


def estimate_band(x, live, fs, band, breathing_hz=None):
    lo, hi, win_secs = BANDS[band]
    comp, used, _bp = composite_for_band(x, live, fs, lo, hi)
    if comp is None:
        return {"band": band, "status": "no live subcarriers"}
    filt = bandpass(comp, fs, lo, hi)
    freqs, power = welch_psd(filt, fs, nseg=int(fs * win_secs))
    pk = peak_in_band(freqs, power, lo, hi)
    if pk is None:
        return {"band": band, "status": "no in-band peak"}
    f_full, prom_full = pk
    ac_hz = autocorr_rate(filt, fs, lo, hi)

    # sliding windows
    win = int(win_secs * fs)
    step = int(5 * fs)
    win_rates, win_proms = [], []
    if len(filt) >= win:
        for s in range(0, len(filt) - win + 1, step):
            seg = filt[s:s + win]
            f_w, p_w = welch_psd(seg, fs, nseg=win)
            pk_w = peak_in_band(f_w, p_w, lo, hi)
            if pk_w:
                win_rates.append(pk_w[0] * 60.0)
                win_proms.append(pk_w[1])
    result = {
        "band": band,
        "band_hz": [lo, hi],
        "full_record_hz": round(f_full, 4),
        "full_record_per_min": round(f_full * 60.0, 1),
        "full_record_prominence": round(prom_full, 1),
        "autocorr_hz": None if ac_hz is None else round(ac_hz, 4),
        "autocorr_per_min": None if ac_hz is None else round(ac_hz * 60.0, 1),
        "subcarriers_used": used,
        "windows": len(win_rates),
        "window_median_per_min": None,
        "window_iqr_per_min": None,
        "windows_confident_frac": None,
    }
    if win_rates:
        wr = np.array(win_rates)
        wp = np.array(win_proms)
        result["window_median_per_min"] = round(float(np.median(wr)), 1)
        result["window_iqr_per_min"] = [
            round(float(np.percentile(wr, 25)), 1),
            round(float(np.percentile(wr, 75)), 1)]
        result["windows_confident_frac"] = round(
            float(np.mean(wp >= 3.0)), 2)
    if band == "heart" and breathing_hz:
        for k in (2, 3, 4):
            if abs(f_full - k * breathing_hz) <= 0.06:
                result["harmonic_warning"] = (
                    f"heart-band peak {f_full:.3f} Hz is within 0.06 Hz of "
                    f"breathing harmonic {k}x{breathing_hz:.3f} Hz — "
                    "cannot attribute to heart")
                break
    return result


def _phase_matrix(t, amps, phases):
    """Sanitize raw phase per frame, resample residuals uniformly,
    clean. Returns (x, live, fs) ready for estimate_band/validate."""
    resid, live = sanitize_phase(phases, amps=amps)
    _grid, uni, fs = resample_uniform(t, resid)
    x, live = clean_phase(uni, live)
    return x, live, fs


def _estimate_pair(x, live, fs):
    breath = estimate_band(x, live, fs, "breathing")
    heart = estimate_band(x, live, fs, "heart",
                          breathing_hz=breath.get("full_record_hz"))
    return breath, heart


def analyze(path, mode="auto"):
    if mode not in ("auto", "amplitude", "phase"):
        raise SystemExit(f"unknown mode {mode!r}")
    t, amps, phases = load_capture_with_phase(path)
    if mode == "phase" and phases is None:
        raise SystemExit(f"{path}: no phase data (no ' P ' phase block "
                         "in any frame) — amplitude-only capture")
    grid, uni, fs = resample_uniform(t, amps)
    x, live = clean(uni)
    out = {
        "capture": path,
        "frames": int(amps.shape[0]),
        "subcarriers": int(amps.shape[1]),
        "live_subcarriers": int(live.sum()),
        "duration_s": round(float(grid[-1] - grid[0]), 1),
        "sample_rate_hz": round(fs, 2),
        "data": ("amplitude + phase" if phases is not None else
                 "amplitude only (firmware discards phase on-device)"),
    }
    if mode in ("auto", "amplitude"):
        breath, heart = _estimate_pair(x, live, fs)
        out["breathing"] = breath
        out["heart"] = heart
    if phases is not None and mode in ("auto", "phase"):
        xp, livep, fsp = _phase_matrix(t, amps, phases)
        pbreath, pheart = _estimate_pair(xp, livep, fsp)
        out["phase"] = {
            "method": ("sanitized phase: per-frame unwrap across "
                       "subcarriers + linear detrend (CFO/SFO removal)"),
            "live_subcarriers": int(livep.sum()),
            "breathing": pbreath,
            "heart": pheart,
        }
    return out


# ----------------------------------------------------------------------
# Validation: is a "peak" a physical oscillator or selection noise?
# The composite is built from subcarriers SELECTED for in-band peaks, so
# its own prominence is inflated by construction. Three checks that the
# selection cannot fake:
#   split-half  — independent halves must agree on the frequency
#   shuffle null— time-shuffled data (periodicity destroyed) must NOT
#                 produce comparable peaks through the same pipeline
#   clustering  — many individual subcarriers should peak near the
#                 composite frequency, not scatter uniformly
# ----------------------------------------------------------------------
def _band_peak_only(x, live, fs, band):
    lo, hi, _w = BANDS[band]
    comp, _used, _bp = composite_for_band(x, live, fs, lo, hi)
    if comp is None:
        return None
    filt = bandpass(comp, fs, lo, hi)
    freqs, power = welch_psd(filt, fs, nseg=int(fs * _w))
    pk = peak_in_band(freqs, power, lo, hi)
    return None if pk is None else (round(pk[0], 4), round(pk[1], 1))


def _verdict(entry, band, breathing_hz=None):
    """Decide detected / not detected from one band's validation entry.
    Detected requires ALL of: prominence beats the shuffle-null max,
    split halves agree, and a meaningful share of individual
    subcarriers cluster near the peak. Heart additionally fails if
    its peak sits on a breathing harmonic (2x/3x/4x)."""
    reasons = []
    full = entry.get("full")
    if not full:
        return "not detected", ["no in-band peak"]
    f0, prom = full
    null_max = entry.get("shuffle_null_prominence_max")
    if null_max is not None and prom <= null_max:
        reasons.append(
            f"prominence {prom}x does not beat shuffle-null max "
            f"{null_max}x — peak is consistent with selection over noise")
    h1, h2 = entry.get("half1"), entry.get("half2")
    if not h1 or not h2:
        reasons.append("split-half estimate missing")
    elif abs(h1[0] - h2[0]) > max(0.05, 0.15 * f0):
        reasons.append(
            f"split halves disagree: {h1[0]} Hz vs {h2[0]} Hz")
    cluster = entry.get("subcarriers_near_peak")
    if cluster:
        near, tot = (int(s) for s in cluster.split()[0].split("/"))
        if tot == 0 or near < 4 or near / tot < 0.15:
            reasons.append(
                f"subcarrier clustering too weak: {cluster}")
    else:
        reasons.append("no clustering measurement")
    if band == "heart" and breathing_hz:
        for k in (2, 3, 4):
            if abs(f0 - k * breathing_hz) <= 0.06:
                reasons.append(
                    f"heart-band peak {f0:.3f} Hz is within 0.06 Hz of "
                    f"breathing harmonic {k}x{breathing_hz:.3f} Hz — "
                    "cannot attribute to heart")
                break
    return ("detected" if not reasons else "not detected"), reasons


def _validate_matrix(x, live, fs, trials, seed):
    rng = np.random.default_rng(seed)
    bands = {}
    half = len(x) // 2
    for band in ("breathing", "heart"):
        lo, hi, _w = BANDS[band]
        entry = {"full": _band_peak_only(x, live, fs, band)}
        entry["half1"] = _band_peak_only(x[:half], live, fs, band)
        entry["half2"] = _band_peak_only(x[half:], live, fs, band)
        nulls = []
        for _ in range(trials):
            xs = x.copy()
            for j in range(xs.shape[1]):
                if live[j]:
                    xs[:, j] = rng.permutation(xs[:, j])
            pk = _band_peak_only(xs, live, fs, band)
            if pk:
                nulls.append(pk[1])
        entry["shuffle_null_prominence_max"] = max(nulls) if nulls else None
        entry["shuffle_null_prominence_mean"] = (
            round(float(np.mean(nulls)), 1) if nulls else None)
        # clustering: individual subcarrier peaks near the full peak
        if entry["full"]:
            f0 = entry["full"][0]
            near = tot = 0
            for j in range(x.shape[1]):
                if not live[j]:
                    continue
                freqs, power = welch_psd(x[:, j], fs)
                pk = peak_in_band(freqs, power, lo, hi)
                if pk:
                    tot += 1
                    if abs(pk[0] - f0) <= 0.05:
                        near += 1
            entry["subcarriers_near_peak"] = f"{near}/{tot} within 0.05 Hz"
        bands[band] = entry
    b_hz = bands["breathing"]["full"][0] if bands["breathing"]["full"] \
        else None
    for band in ("breathing", "heart"):
        verdict, reasons = _verdict(bands[band], band,
                                    breathing_hz=b_hz if band == "heart"
                                    else None)
        bands[band]["verdict"] = verdict
        bands[band]["verdict_reasons"] = reasons
    return bands


def validate(path, trials=5, seed=11, mode="auto"):
    if mode not in ("auto", "amplitude", "phase"):
        raise SystemExit(f"unknown mode {mode!r}")
    t, amps, phases = load_capture_with_phase(path)
    if mode == "phase" and phases is None:
        raise SystemExit(f"{path}: no phase data (no ' P ' phase block "
                         "in any frame) — amplitude-only capture")
    out = {"capture": path}
    if mode in ("auto", "amplitude"):
        grid, uni, fs = resample_uniform(t, amps)
        x, live = clean(uni)
        out["bands"] = _validate_matrix(x, live, fs, trials, seed)
    if phases is not None and mode in ("auto", "phase"):
        xp, livep, fsp = _phase_matrix(t, amps, phases)
        out["phase_bands"] = _validate_matrix(xp, livep, fsp, trials, seed)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    an = sub.add_parser("analyze")
    an.add_argument("--input", required=True)
    an.add_argument("--json", action="store_true")
    an.add_argument("--validate", action="store_true",
                    help="also run split-half / shuffle-null / clustering checks")
    an.add_argument("--mode", choices=("auto", "amplitude", "phase"),
                    default="auto",
                    help="signal domain (default auto: amplitude, plus "
                         "phase when the capture carries it)")
    args = ap.parse_args()
    if args.validate:
        v = validate(args.input, mode=args.mode)
        if args.json:
            print(json.dumps(v, indent=2))
            return
        print(f"validation: {v['capture']}")
        for key, label in (("bands", "amplitude"), ("phase_bands", "phase")):
            if key not in v:
                continue
            print(f"[{label}]")
            for band, e in v[key].items():
                print(f"{band}: full={e['full']} half1={e['half1']} "
                      f"half2={e['half2']} null_prom_max="
                      f"{e['shuffle_null_prominence_max']} "
                      f"null_prom_mean={e['shuffle_null_prominence_mean']} "
                      f"cluster={e.get('subcarriers_near_peak')}")
                print(f"  verdict: {e['verdict']}"
                      + ("" if not e["verdict_reasons"] else
                         " — " + "; ".join(e["verdict_reasons"])))
        return
    res = analyze(args.input, mode=args.mode)
    if args.json:
        print(json.dumps(res, indent=2))
        return
    print(f"capture: {res['capture']}")
    print(f"  {res['frames']} frames, {res['subcarriers']} subcarriers "
          f"({res['live_subcarriers']} live), {res['duration_s']}s "
          f"@ {res['sample_rate_hz']} Hz — {res['data']}")
    def show(band, r, indent=""):
        print(f"{indent}{band}:")
        if "full_record_per_min" not in r:
            print(f"{indent}  {r.get('status', 'no estimate')}")
            return
        print(f"{indent}  full-record peak: {r['full_record_hz']} Hz = "
              f"{r['full_record_per_min']}/min "
              f"(prominence {r['full_record_prominence']}x)")
        print(f"{indent}  autocorr check: {r['autocorr_per_min']}/min")
        print(f"{indent}  windows: {r['windows']}, median "
              f"{r['window_median_per_min']}/min, IQR "
              f"{r['window_iqr_per_min']}, confident "
              f"{r['windows_confident_frac']}")
        if "harmonic_warning" in r:
            print(f"{indent}  WARNING: {r['harmonic_warning']}")

    for band in ("breathing", "heart"):
        if band in res:
            show(band, res[band])
    if "phase" in res:
        print(f"phase ({res['phase']['live_subcarriers']} live "
              f"subcarriers, {res['phase']['method']}):")
        for band in ("breathing", "heart"):
            show(band, res["phase"][band], indent="  ")


if __name__ == "__main__":
    main()
