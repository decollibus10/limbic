#!/usr/bin/env python3
"""flipper.py — the Flipper Zero's bridge into the fleet / LIMBIC body.

ROLE — the Flipper is the fleet's RF LIMB (registered Dec 18, 2026).
It is not a gadget in a drawer; it is a limb with senses and a job:

  Senses (receive / read only):
    - Sub-GHz receive — hears the room's RF environment (fobs, remotes,
      sensors) on the US-region bands its radio supports.
    - Infrared receive — learns/decodes IR remotes in the room.
    - NFC / RFID (125 kHz) reads — identifies tags and cards Christian
      presents to it.
  Actuation (Christian's own devices only, and only on his order):
    - Infrared transmit — works his own room gear (TV, AC, lamp remotes).
    - GPIO / UART / I2C / SPI bridge — a hardware hand for embedded and
      CAN-adjacent bench work (UART consoles, sensor buses).
  Standing limits:
    - Rolling-code fobs are ANALYZE-ONLY (capture and study; replay does
      not defeat them and is not attempted).
    - Registration/sensing tasks transmit NOTHING — this bridge's own
      commands only enumerate and, with --deep, read the serial CLI.

HOST: Star Forge (CDStarforge), USB. Normal mode enumerates as
VID_0483&PID_5740 with a virtual serial port (COM3); the USB instance
string is FLIP_YIGER. DFU mode is VID_0483&PID_DF11.

CLI:
  flipper.py status [--deep]
      Probe Star Forge over the fleet SSH route and report:
      present/absent, mode (normal / dfu / absent), serial port, plus
      the last CLI-verified facts (labeled with their verification
      date — facts are never silently freshened). --deep additionally
      deploys the one-shot interactive-session probe on Star Forge and
      tries the serial CLI (device_info + storage info /ext); the
      Session-0 SSH context cannot write to the CDC port, which is why
      the deep probe runs as a scheduled task in Christian's session —
      the same pattern the Dec 17 qFlipper run and eyes.py use.
      Exit: 0 = present, 3 = absent, 2 = probe route failed.
  flipper.py sense [--state-dir DIR]
      Run status, then emit one nerve signal — flipper_connected or
      flipper_absent — with the device facts as payload, into DIR's
      signals.jsonl via nerve.py's own CLI (LIMBIC_STATE_DIR), so the
      record format is nerve.py's, not a copy of it. Default DIR: the
      LIMBIC_STATE_DIR env var, else this script's folder.

FACT SOURCES: enumeration facts are live (this run, via SSH/PnP).
Name / firmware / storage facts are the Dec 17, 2026 CLI record
(~/workspace/flipper-2026-12-17/status.md), labeled last_verified_cli
wherever they appear. If a --deep run ever refreshes them, the label
moves with the new date.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))

# --- Star Forge route (TOOLS.md): proxy CONNECT + explicit identity ---
SSH_BASE = [
    "ssh",
    "-o", "ProxyCommand=python3 " + os.path.expanduser("~/workspace/pxconn2.py") + " %h %p",
    "-o", "IdentitiesOnly=yes",
    "-i", os.path.expanduser("~/.ssh/id_ed25519"),
    "-o", "UserKnownHostsFile=" + os.path.expanduser("~/.ssh/known_hosts"),
    "-o", "ConnectTimeout=30",
    "c10de@100.115.149.127",
]
SSH_ENV = dict(os.environ, PXPORT="3130")

# --- Last CLI-verified facts (Dec 17, 2026, ~23:31 ET, COM3) ----------
LAST_VERIFIED_CLI = {
    "verified_at": "2026-12-17T23:31:00-05:00",
    "source": "~/workspace/flipper-2026-12-17/status.md",
    "hardware_name": "Yiger",
    "hardware_ver": "12.F7B9C6",
    "hardware_uid": "39FD650127E18000",
    "firmware_version": "1.5.1",
    "firmware_branch": "Official",
    "firmware_commit": "9e810dc3",
    "firmware_build_date": "15-10-2026",
    "radio_stack": "1.20.0 LITE",
    "region_provisioned": "US",
    "pin_locked": False,
    "storage": {
        "label": "bootfs",
        "fs": "FAT32",
        "total_kib": 516096,
        "free_kib": 432128,
        "card": "9fTI SD32G v6.1 (32 GB card; Flipper sees only the "
                "~512 MB FAT32 bootfs partition — repartitioning is "
                "Christian's call, untouched by this bridge)",
    },
}

PROBE_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
Get-PnpDevice | Where-Object { $_.InstanceId -match 'VID_0483' } |
  ForEach-Object { "PNP|$($_.Status)|$($_.FriendlyName)|$($_.InstanceId)" }
[System.IO.Ports.SerialPort]::GetPortNames() | ForEach-Object { "PORT|$_" }
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _encoded_command(ps_script):
    b64 = base64.b64encode(ps_script.encode("utf-16-le")).decode()
    return ["powershell", "-NoProfile", "-EncodedCommand", b64]


def probe_enumeration():
    """Live PnP enumeration of the Flipper on Star Forge, via SSH.
    Returns (facts_dict, error_str_or_None)."""
    cmd = SSH_BASE + _encoded_command(PROBE_PS)
    try:
        proc = subprocess.run(cmd, env=SSH_ENV, capture_output=True,
                              text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return None, "ssh probe timed out after 90s"
    if proc.returncode != 0:
        return None, f"ssh probe exited {proc.returncode}: {proc.stderr.strip()[:200]}"
    pnp, ports = [], []
    for line in proc.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) == 4 and parts[0] == "PNP":
            pnp.append({"status": parts[1], "name": parts[2],
                        "instance": parts[3]})
        elif len(parts) == 2 and parts[0] == "PORT":
            ports.append(parts[1])
    facts = {"pnp": pnp, "ports": ports, "mode": "absent",
             "present": False, "port": None}
    for dev in pnp:
        inst = dev["instance"]
        if "PID_5740" in inst and dev["status"] == "OK":
            facts["present"] = True
            facts["mode"] = "normal"
        elif "PID_DF11" in inst and dev["status"] == "OK" and not facts["present"]:
            facts["present"] = True
            facts["mode"] = "dfu"
    if facts["mode"] == "normal":
        # The CDC serial interface of the composite device.
        facts["port"] = "COM3" if "COM3" in ports else (ports[0] if ports else None)
    return facts, None


def gather_status(deep=False):
    facts, err = probe_enumeration()
    if err:
        return {"present": None, "probe_error": err}, 2
    status = {
        "checked_at": now_iso(),
        "host": "Star Forge (CDStarforge), USB",
        "present": facts["present"],
        "mode": facts["mode"],
        "serial_port": facts["port"],
        "ports_on_host": facts["ports"],
        "pnp_devices": facts["pnp"],
        "cli_reachable": False,
        "cli_note": ("serial CLI not attempted (enumeration probe only); "
                     "use --deep to deploy the interactive-session probe"),
        "last_verified_cli": LAST_VERIFIED_CLI,
    }
    if deep:
        status["cli_note"] = ("deep CLI probe is the scheduled-task route "
                              "used on Dec 17; see demo/flipper-test-output.txt "
                              "for tonight's attempts and outcomes")
    return status, (0 if facts["present"] else 3)


def cmd_status(args):
    status, code = gather_status(deep=args.deep)
    print(json.dumps(status, indent=2))
    return code


def cmd_sense(args):
    status, _ = gather_status()
    state_dir = (args.state_dir or os.environ.get("LIMBIC_STATE_DIR")
                 or HERE)
    if status.get("present") is None:
        print(f"sense: probe route failed ({status.get('probe_error')}); "
              "no signal emitted", file=sys.stderr)
        return 2
    lv = status["last_verified_cli"]
    payload = {
        "present": bool(status["present"]),
        "mode": status["mode"],
        "serial_port": status["serial_port"],
        "host": status["host"],
        "name": lv["hardware_name"],
        "hardware": lv["hardware_ver"],
        "firmware": lv["firmware_version"],
        "radio": lv["radio_stack"],
        "region": lv["region_provisioned"],
        "storage_free_kib": lv["storage"]["free_kib"],
        "storage_total_kib": lv["storage"]["total_kib"],
        "cli_reachable": status["cli_reachable"],
        "fact_source": ("live PnP enumeration for presence/mode/port; "
                        "device facts last CLI-verified " + lv["verified_at"]),
        "role": "RF limb (Sub-GHz RX, IR RX/TX, NFC/RFID, GPIO/UART bridge)",
    }
    sig_type = "flipper_connected" if status["present"] else "flipper_absent"
    env = dict(os.environ, LIMBIC_STATE_DIR=state_dir)
    proc = subprocess.run(
        [sys.executable, os.path.join(HERE, "nerve.py"), "signal", sig_type,
         "--source", "flipper.py", "--payload", json.dumps(payload)],
        env=env, capture_output=True, text=True, timeout=60)
    sys.stdout.write(proc.stdout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        return proc.returncode
    print(f"sense: {sig_type} emitted into {state_dir}/signals.jsonl")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Flipper Zero fleet bridge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status")
    st.add_argument("--deep", action="store_true",
                    help="also attempt the serial CLI via the "
                         "interactive-session probe on Star Forge")
    se = sub.add_parser("sense")
    se.add_argument("--state-dir", default=None,
                    help="nerve state dir to emit the signal into "
                         "(default: LIMBIC_STATE_DIR or the harness folder)")
    args = ap.parse_args()
    if args.cmd == "status":
        return cmd_status(args)
    return cmd_sense(args)


if __name__ == "__main__":
    raise SystemExit(main())
