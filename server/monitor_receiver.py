#!/usr/bin/env python3
"""Watch the VPS receiver's data: what's already there, then what arrives live.

Runs entirely over SSH against the deployed receiver (see VPS_SETUP.md) -
no changes to receiver.py or the VPS needed, and nothing new exposed to the
internet. Two phases:

  1. Summary of what's already in received_data.jsonl (record count, first/
     last timestamp, a peek at the most recent record).
  2. Live tail: every new record the receiver appends from here on gets
     pretty-printed as it arrives (device, sample count, latest GPS fix,
     latest gas readings, any per-sensor errors) instead of raw JSON.

Usage:
    python3 monitor_receiver.py
    python3 monitor_receiver.py --host 2.24.67.217 --user octa
    python3 monitor_receiver.py --raw        # print raw JSON instead of the summary view
"""
import argparse
import json
import subprocess
import sys

DEFAULT_HOST = "2.24.67.217"
DEFAULT_USER = "octa"
DEFAULT_REMOTE_FILE = "/opt/aq-receiver/received_data.jsonl"


def ssh_run(host, user, remote_cmd, timeout=15):
    """Run a command on the VPS over SSH and return (returncode, stdout)."""
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
         f"{user}@{host}", remote_cmd],
        capture_output=True, text=True, timeout=timeout + 5,
    )
    return result.returncode, result.stdout, result.stderr


def summarize_record(record):
    """One-line-ish human summary of a receiver record.

    record is {"received_at", "remote_addr", "data": {...}} as written by
    receiver.py. `data` itself can be a full MAQM_cloudLogger.py batch
    ({"device_id", "sample_count", "samples": [...]}) or an ad-hoc test
    payload (anything else) - handle both without erroring.
    """
    received_at = record.get("received_at", "?")
    remote_addr = record.get("remote_addr", "?")
    data = record.get("data", {}) or {}

    device_id = data.get("device_id")
    samples = data.get("samples")

    lines = [f"[{received_at}] from {remote_addr}"]

    if isinstance(samples, list) and samples:
        lines.append(f"  device={device_id}  sample_count={data.get('sample_count', len(samples))}")
        last = samples[-1]
        gps = last.get("gps") or {}
        if gps:
            fix = gps.get("fix_quality")
            lat, lon = gps.get("latitude"), gps.get("longitude")
            pos = f"{lat:.6f},{lon:.6f}" if lat is not None and lon is not None else "no fix"
            lines.append(f"  latest gps: fix={fix} pos=({pos}) sats={gps.get('num_satellites')} hdop={gps.get('hdop')}")
        gas = last.get("gas_sensors") or {}
        if gas:
            bits = []
            for name, reading in gas.items():
                if "error" in reading:
                    bits.append(f"{name}=ERROR")
                else:
                    bits.append(f"{name}={reading.get('concentration')}{reading.get('unit', '')}")
            lines.append(f"  latest gas: {', '.join(bits)}")
    else:
        # Ad-hoc/synthetic/health-check style payload - just show it compactly.
        lines.append(f"  data={json.dumps(data)}")

    return "\n".join(lines)


def print_summary(host, user, remote_file):
    print(f"Checking {user}@{host}:{remote_file} ...")
    rc, out, err = ssh_run(host, user, f"wc -l < {remote_file} 2>/dev/null || echo 0")
    if rc != 0:
        print(f"Couldn't reach the VPS or read the file: {err.strip()}")
        sys.exit(1)
    count = int(out.strip() or 0)

    print("=" * 70)
    print(f"Existing records: {count}")
    if count == 0:
        print("(nothing uploaded yet)")
        print("=" * 70)
        return

    rc, out, _ = ssh_run(host, user, f"head -1 {remote_file}")
    if out.strip():
        try:
            first = json.loads(out.strip())
            print(f"First record at: {first.get('received_at', '?')}")
        except json.JSONDecodeError:
            pass

    rc, out, _ = ssh_run(host, user, f"tail -1 {remote_file}")
    if out.strip():
        try:
            last = json.loads(out.strip())
            print(f"Most recent record:")
            print(summarize_record(last))
        except json.JSONDecodeError:
            print("(couldn't parse the most recent line)")
    print("=" * 70)


def follow_live(host, user, remote_file, raw=False):
    print(f"\nWatching for new records (Ctrl+C to stop)...\n")
    # -n0: only lines appended from now on, not the whole file again.
    proc = subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", f"{user}@{host}", "tail", "-F", "-n0", remote_file],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            if raw:
                print(line)
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                print(f"(unparseable line: {line[:200]})")
                continue
            print(summarize_record(record))
            print("-" * 70)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        proc.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"VPS IP/hostname (default: {DEFAULT_HOST})")
    parser.add_argument("--user", default=DEFAULT_USER, help=f"SSH user (default: {DEFAULT_USER})")
    parser.add_argument("--file", default=DEFAULT_REMOTE_FILE, help=f"remote data file (default: {DEFAULT_REMOTE_FILE})")
    parser.add_argument("--raw", action="store_true", help="print raw JSON lines instead of the summarized view")
    parser.add_argument("--no-follow", action="store_true", help="just print the summary and exit, don't watch for new records")
    args = parser.parse_args()

    print_summary(args.host, args.user, args.file)
    if not args.no_follow:
        follow_live(args.host, args.user, args.file, raw=args.raw)


if __name__ == "__main__":
    main()
