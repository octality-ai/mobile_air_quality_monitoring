#!/usr/bin/env python3
"""Unified sensor logger + cloud uploader for the mobile air-quality rig.

Merges the three previously-separate POCs into one continuous pipeline:
  - TB600 gas sensor(s) over I2C          (src/ec_sense/tb600_i2c_logger.py)
  - LC29H GPS over UART0                  (src/quectel_lc29h/lc29h_diagnostic.py)
  - SIM7600G-H LTE upload over AT+HTTP    (src/SIM7600G-H/upload_tb600_reading.py)

Sampling and uploading run as two independent threads, not one loop:
  - The sampler thread reads GPS + TB600 every --sample-interval seconds and
    puts each reading on a queue. Nothing it does ever blocks on the modem.
  - The uploader thread drains that queue every --upload-interval seconds,
    appends whatever it drained to a local JSONL backup file, and POSTs the
    batch to the cloud receiver over the LTE modem - which can legitimately
    take up to CONN_TIMEOUT_S+ seconds per attempt (see upload_batch()).
Running these on the same thread (an earlier version of this script did)
means sampling stalls for the full length of every upload attempt - on a
slow or failed attempt that's up to ~90s of GPS/TB600 readings silently
missed. Splitting them means the sampler keeps its cadence no matter how
long an upload takes.

Every batch is written to the backup file *before* the upload is attempted,
so a bad LTE cycle (no signal, server down, etc.) never loses data - the
batch just stays queued for upload and gets retried (capped, see
MAX_BATCH_SAMPLES) until it actually succeeds.

Usage:
    python3 MAQM_cloudLogger.py
    python3 MAQM_cloudLogger.py --upload-interval 120
    python3 MAQM_cloudLogger.py --no-upload   # sample + backup locally only,
                                               # skip the modem entirely (e.g.
                                               # for desk-testing GPS/TB600
                                               # without burning LTE data)
    python3 MAQM_cloudLogger.py --no-watchdog # skip the pre-upload "AT" canary,
                                               # always attempt upload_batch()
                                               # directly (see MODEM_HEALTH_TIMEOUT_S)
"""
import argparse
import json
import os
import queue
import socket
import sys
import threading
import time
from datetime import datetime, timezone

import serial
import smbus2

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_SRC_DIR, "ec_sense"))
sys.path.insert(0, os.path.join(_SRC_DIR, "quectel_lc29h"))
sys.path.insert(0, os.path.join(_SRC_DIR, "SIM7600G-H"))

from tb600_i2c_logger import discover_sensors, read_measurement, build_column_names  # noqa: E402
from lc29h_diagnostic import LC29HDiagnostic  # noqa: E402
from upload_tb600_reading import send_at, wait_for  # noqa: E402 (reuse the AT+HTTP helpers)

# --- config ---
TB600_I2C_BUS = 3
GPS_PORT = "/dev/ttyAMA0"
GPS_BAUD = 115200
AT_PORT = "/dev/ttyUSB2"
AT_BAUD = 115200
APN = "america.bics"
UPLOAD_URL = "https://2-24-67-217.sslip.io/upload"

SAMPLE_INTERVAL_S = 1
UPLOAD_INTERVAL_S = 15
BACKUP_FILE = "maqm_readings.jsonl"
DEVICE_ID = socket.gethostname()

# How long the modem itself will try to connect (AT+HTTPPARA="CONNECTTO", range
# 20-120s) vs. how long we'll wait client-side for its +HTTPACTION response.
# ACTION_WAIT_S must stay comfortably above CONN_TIMEOUT_S - see the big
# comment in upload_batch() for why getting this backwards is dangerous, not
# just slow.
CONN_TIMEOUT_S = 60
ACTION_WAIT_S = 75

# Cap on how many samples one upload attempt will ever carry, including
# retries piled up from prior failures - see the comment above upload_loop()
# for why an unbounded retry batch is actively harmful, not just wasteful.
# Kept fairly small (~20KB of JSON) even though upload_batch() now scales its
# timeouts with payload size and can technically handle much bigger - a
# smaller transfer is still less time exposed to a mid-transfer cellular
# drop, and this whole cap only exists for the retry-pileup case anyway, not
# normal operation (a normal cycle at the default settings sends far fewer).
MAX_BATCH_SAMPLES = 40

# Hard cap on the sampler->uploader queue itself (separate from
# MAX_BATCH_SAMPLES, which only bounds a single upload attempt). At 1
# sample/s this is ~15 minutes of headroom - normal operation drains the
# queue every --upload-interval and never gets remotely close to this, it
# only matters if the uploader is stuck, not just slow. See queue_sample()
# for what happens if it's ever actually reached.
QUEUE_MAXSIZE = 900

# Soak testing showed the modem's AT+HTTP client wedges (stops answering
# anything, including plain "AT") often enough under sustained real use that
# an upload loop which just keeps calling upload_batch() and eating a full
# ACTION_WAIT_S timeout every cycle wastes most of its time doing nothing.
# MODEM_HEALTH_TIMEOUT_S bounds a cheap plain-"AT" canary run before every
# upload attempt: if the modem answers, proceed as normal; if it doesn't,
# skip straight to buffering-only for this cycle instead of paying the full
# HTTP timeout for a session that was never going to complete. Recovery is
# still only ever a physical power cycle (see HTTPS_NOTES.md) - this doesn't
# fix that, it just detects it fast and stops hammering a dead session, and
# auto-resumes uploading the moment the canary succeeds again so you don't
# have to restart the script after power-cycling.
MODEM_HEALTH_TIMEOUT_S = 5
MODEM_WEDGE_ALERT_INTERVAL_S = 300  # how often to re-print the "still wedged" reminder


def gps_snapshot(gps):
    """Drain whatever GPS lines have arrived since the last call (non-
    blocking) and return the latest known fix. Fields are None until the
    module reports a fix; num_satellites/hdop/fix_quality update regardless.
    """
    try:
        while gps.ser.in_waiting:
            line = gps.ser.readline()
            if line:
                gps.handle_line(line.decode("ascii", errors="ignore"))
    except (OSError, serial.SerialException) as e:
        return {"error": str(e)}

    pos = gps.position or {}
    return {
        "fix_quality": gps.fix_quality,
        "latitude": pos.get("latitude"),
        "longitude": pos.get("longitude"),
        "altitude": pos.get("altitude"),
        "num_satellites": gps.num_sats_gga,
        "hdop": gps.hdop,
    }


def tb600_snapshot(bus, sensor_info, column_names):
    readings = {}
    for addr, info in sensor_info.items():
        name = column_names[addr]
        try:
            m = read_measurement(bus, addr, info["decimals"], info["unit"])
            readings[name] = {
                "concentration": m["concentration"],
                "unit": m["unit"],
                "temperature_c": m["temperature_c"],
                "humidity_pct": m["humidity_pct"],
            }
        except (OSError, ValueError) as e:
            readings[name] = {"error": str(e)}
    return readings


def append_backup(samples):
    with open(BACKUP_FILE, "a") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")


def upload_batch(at_ser, samples, url, verbose=False):
    """POST the batch over the LTE modem's AT+HTTP client.

    Returns (ok, action_resp, read_resp). ok is True only if the modem
    reported a 200 status in its +HTTPACTION response.

    AT+HTTPACTION involves the modem doing PDP context setup, DNS, and a TLS
    handshake to the server - a cold request can take up to CONN_TIMEOUT_S
    seconds, longer than a typical local HTTP call. That's normal, not a
    hang; pass verbose=True (--verbose on the CLI) to print each AT command's
    response and see which step is actually taking the time.
    """
    def _at(cmd, wait=1):
        resp = send_at(at_ser, cmd, wait)
        if verbose:
            print(f"  > {cmd}\n  < {resp}")
        return resp

    payload = {"device_id": DEVICE_ID, "sample_count": len(samples), "samples": samples}
    body = json.dumps(payload).encode()

    _at("AT+HTTPTERM", 1)  # in case a session was left open
    _at(f'AT+CGDCONT=1,"IP","{APN}"', 1)

    # SSL context 0: without this the modem's TLS ClientHello carries no SNI
    # and defaults to whatever TLS version it feels like, both of which Caddy
    # (which selects its cert by SNI) can reject outright - that's what
    # produced the "+HTTPACTION: 1,715,0" (715 = handshake failed, per
    # SIMCom's HTTP AT command manual chapter 5) failures during testing.
    #
    # Parameter names below came from querying this specific modem's firmware
    # directly (AT+CSSLCFG=?) rather than trusting docs/forum posts, which
    # named different ones ("ignorertctime"/"sni") that this firmware
    # rejects with ERROR: the real names are "ignorelocaltime" and a boolean
    # "enableSNI" (it derives the SNI value from the URL's own hostname, no
    # separate string param needed). ignorelocaltime works around the modem's
    # own RTC (separate from the Pi's) frequently being unset/wrong, which
    # would otherwise reject a real cert as "not yet valid"/"expired". Ctx id
    # 0 (not 1) because that's the classic AT+HTTP client's default context -
    # AT+HTTPPARA="SSLCFG","1" (quoted, non-default ctx) errored on this
    # firmware; the numeric, unquoted, default-context form below works.
    _at('AT+CSSLCFG="sslversion",0,3', 1)  # 3 = TLS 1.2
    _at('AT+CSSLCFG="ignorelocaltime",0,1', 1)
    _at('AT+CSSLCFG="enableSNI",0,1', 1)

    _at("AT+HTTPINIT", 1)
    _at('AT+HTTPPARA="CID",1', 1)
    _at('AT+HTTPPARA="SSLCFG",0', 1)  # numeric, unquoted - the quoted string form errors here
    # Bound how long the modem itself will try to connect (docs: range 20-120s,
    # default 120s) - CONN_TIMEOUT_S below must be kept comfortably UNDER our
    # own wait_for() timeout on +HTTPACTION. Getting that backwards is exactly
    # what wedged the modem earlier: we gave up and sent AT+HTTPTERM while the
    # modem was still internally mid-connection-attempt, and its AT command
    # processor never recovered (every command after that got echoed but never
    # answered, even plain "AT" - needed a physical power cycle to clear).
    _at(f'AT+HTTPPARA="CONNECTTO",{CONN_TIMEOUT_S}', 1)
    _at(f'AT+HTTPPARA="URL","{url}"', 1)
    _at('AT+HTTPPARA="CONTENT","application/json"', 1)

    # AT+HTTPDATA=<len>,<max_time_ms> - that second parameter is the MODEM's
    # own ingestion window, separate from (and previously inconsistent with)
    # how long *we* wait client-side. It used to be hardcoded 10000ms
    # regardless of payload size. Raw UART transfer of len(body) bytes alone
    # takes len(body)*10/AT_BAUD seconds (10 bits/byte - start+8 data+stop);
    # for a 78KB batch that's already ~6.9s, and once modem-side processing
    # overhead is added, comfortably blew past a flat 10s window. When the
    # modem's OWN timeout fires first, it abandons the transfer and (as
    # tested) can leave its AT command parser stuck expecting more raw body
    # bytes instead of commands - meaning it silently swallows every
    # subsequent command (including plain "AT") as more "data" instead of
    # interpreting it, which looks identical to the CONNECTTO-mismatch wedge
    # from earlier but is a different bug: needs a physical power cycle to
    # clear either way. Both waits below now derive from the SAME transfer
    # estimate so the modem's own window is never shorter than ours - we must
    # never out-wait the modem's own patience, only match or exceed it.
    transfer_s = len(body) * 10 / AT_BAUD
    data_margin_s = max(5.0, transfer_s * 3 + 2)
    http_data_max_time_ms = int(data_margin_s * 1000)

    at_ser.reset_input_buffer()
    at_ser.write(f"AT+HTTPDATA={len(body)},{http_data_max_time_ms}\r\n".encode())
    dl_resp = wait_for(at_ser, "DOWNLOAD", timeout=5)
    if verbose:
        print(f"  > AT+HTTPDATA={len(body)},{http_data_max_time_ms}\n  < {dl_resp}")
    at_ser.write(body)

    ok_wait_s = data_margin_s
    ok_resp = wait_for(at_ser, "OK", timeout=ok_wait_s)
    if verbose:
        print(f"  > <{len(body)} bytes of JSON> (waited up to {ok_wait_s:.1f}s)\n  < {ok_resp}")

    if "OK" not in ok_resp:
        # Same principle as the +HTTPACTION check below: don't send anything
        # else into a session that hasn't confirmed the body actually landed
        # - that's how the leftover-echo contamination (and, in an earlier
        # bug, the modem wedge) happened in the first place.
        if verbose:
            print("  ! body write never confirmed with OK - aborting this attempt without sending AT+HTTPACTION")
        return False, f"body-write not confirmed (waited {ok_wait_s:.1f}s): {ok_resp!r}", ""

    at_ser.reset_input_buffer()
    at_ser.write(b"AT+HTTPACTION=1\r\n")  # 1 = POST
    if verbose:
        print(f"  > AT+HTTPACTION=1 (waiting up to {ACTION_WAIT_S}s for the modem's HTTP round trip...)")
    action_resp = wait_for(at_ser, "+HTTPACTION:", timeout=ACTION_WAIT_S)
    if verbose:
        print(f"  < {action_resp}")

    if "+HTTPACTION:" not in action_resp:
        # Never got a real answer even after outwaiting the modem's own
        # CONNECTTO - something's wrong beyond a normal failed request. Don't
        # touch the session further (that's what caused the wedge before);
        # just report failure and let the caller decide whether to retry.
        if verbose:
            print("  ! no +HTTPACTION response within the wait window - leaving the modem alone rather than risk another wedge")
        return False, action_resp, ""

    read_resp = _at("AT+HTTPREAD=0,1024", 2)
    _at("AT+HTTPTERM", 1)

    # Response looks like "+HTTPACTION: 1,200,<len>" - second field is the HTTP status.
    ok = ",200," in action_resp
    return ok, action_resp, read_resp


def modem_healthy(at_ser, timeout=MODEM_HEALTH_TIMEOUT_S):
    """Cheap liveness probe: plain AT, expect OK back within `timeout`.

    Safe to call whether the modem is fine, mid-HTTP-session, or already
    wedged - a wedged modem just times out silently here exactly like it
    does on every other command once it's stuck (that's how the wedge gets
    diagnosed with sim7600_at_test.py); this doesn't make a wedge worse, it
    just detects one in ~5s instead of the full ACTION_WAIT_S.
    """
    try:
        at_ser.reset_input_buffer()
        at_ser.write(b"AT\r\n")
        resp = wait_for(at_ser, "OK", timeout=timeout)
        return "OK" in resp
    except (OSError, serial.SerialException):
        return False


def drain_queue(q):
    """Pull everything currently available without blocking. Safe with a
    single producer (sampler) / single consumer (uploader) - no other
    thread ever calls get() on this queue."""
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            break
    return items


def queue_sample(sample_queue, sample):
    """Push onto the bounded queue; never blocks the sampler.

    Queue is sized generously (QUEUE_MAXSIZE) so this only ever matters if
    the uploader is badly stuck, not just slow - normal upload cycles drain
    it long before it's anywhere near full, so backup writes stay batched at
    the uploader's cadence (this repo minimizes SD writes elsewhere too, see
    continuous_logger.py). In the rare case it IS full, spill the oldest
    entry straight to the backup file and drop it from the queue rather than
    growing unbounded or blocking sample_loop - it's already safe on disk
    either way, just written individually instead of as part of a batch.
    """
    try:
        sample_queue.put_nowait(sample)
    except queue.Full:
        try:
            oldest = sample_queue.get_nowait()
            append_backup([oldest])
        except queue.Empty:
            pass
        sample_queue.put_nowait(sample)


def sample_loop(gps, bus, sensor_info, column_names, sample_queue, sample_interval, stop_event):
    """Runs in its own thread. Never touches the modem - just GPS + I2C, so
    nothing here ever waits on the LTE side."""
    while not stop_event.is_set():
        loop_start = time.time()
        sample = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "gps": gps_snapshot(gps),
            "gas_sensors": tb600_snapshot(bus, sensor_info, column_names),
        }
        queue_sample(sample_queue, sample)

        gas_summary = {k: v.get("concentration") for k, v in sample["gas_sensors"].items()}
        print(f"{sample['timestamp']}  gps_fix={sample['gps']['fix_quality']}  "
              f"gas={gas_summary}  (queued {sample_queue.qsize()})")

        elapsed = time.time() - loop_start
        stop_event.wait(max(0.0, sample_interval - elapsed))  # interruptible sleep


def upload_loop(at_ser, sample_queue, upload_interval, url, verbose, no_upload, watchdog, stop_event):
    """Runs in its own thread. Drains whatever the sampler has queued on its
    own schedule, independent of the sampler's cadence, and independent of
    how long any single upload attempt takes.

    `batch` (the retry-eligible set) is capped at MAX_BATCH_SAMPLES *before*
    every attempt, not just after a failed one - see the comment at that cap
    check for why a single oversized transfer is actively dangerous on this
    modem, not just wasteful/unlikely to succeed. Every drained sample hits
    the backup file immediately regardless, so nothing is ever lost even if
    it falls out of the retry batch.

    If `watchdog` is True (default), a cheap plain-"AT" canary runs before
    every upload attempt - see MODEM_HEALTH_TIMEOUT_S. Pass watchdog=False
    (--no-watchdog on the CLI) to skip it and always attempt the full
    upload_batch() call directly, e.g. if the canary itself is ever
    suspected of being part of a problem rather than the fix for one.
    """
    batch = []
    modem_wedged = False
    last_wedge_alert = 0.0
    while True:
        stop_event.wait(upload_interval)
        if stop_event.is_set():
            break

        new_samples = drain_queue(sample_queue)
        if new_samples:
            append_backup(new_samples)
        batch.extend(new_samples)

        # Enforce the cap BEFORE attempting anything, not just after a
        # failure - tested directly against this modem: a single AT+HTTPDATA
        # transfer around ~70KB+ (roughly 130+ of these samples) reliably
        # WEDGES its AT command parser outright (stops answering anything,
        # including plain "AT" - needs a physical power cycle), regardless of
        # how generous the client-side timeouts are. That's not a timing bug
        # to tune around - it's a hard ceiling on this modem, so the batch
        # must never be allowed to reach that size in the first place, not
        # just get trimmed afterward once it already has.
        if len(batch) > MAX_BATCH_SAMPLES:
            dropped = len(batch) - MAX_BATCH_SAMPLES
            batch = batch[-MAX_BATCH_SAMPLES:]
            print(f"Batch capped at {MAX_BATCH_SAMPLES} before upload, dropped {dropped} oldest "
                  f"sample(s) (still safe in {BACKUP_FILE})")

        if not batch:
            continue

        if no_upload:
            print(f"Wrote {len(batch)} samples to backup (upload skipped)")
            batch = []
            continue

        if watchdog:
            if not modem_healthy(at_ser):
                if not modem_wedged:
                    modem_wedged = True
                    last_wedge_alert = time.time()
                    print(f"MODEM WEDGED - no response to a plain \"AT\" within "
                          f"{MODEM_HEALTH_TIMEOUT_S}s. Skipping upload attempts "
                          f"({len(batch)} sample(s) buffered, safe in {BACKUP_FILE}). "
                          f"Power-cycle the SIM7600G-H - uploads resume automatically "
                          f"once it responds again, no need to restart this script.")
                else:
                    now = time.time()
                    if now - last_wedge_alert >= MODEM_WEDGE_ALERT_INTERVAL_S:
                        print(f"Modem still wedged ({len(batch)} sample(s) buffered) - "
                              f"power-cycle to recover.")
                        last_wedge_alert = now
                continue
            elif modem_wedged:
                print("Modem responding again - resuming uploads.")
                modem_wedged = False

        print(f"Uploading {len(batch)} samples via LTE...")
        ok, action_resp, read_resp = upload_batch(at_ser, batch, url, verbose=verbose)
        if ok:
            print(f"Uploaded {len(batch)} samples OK ({action_resp.strip()})")
            batch = []
        else:
            print(f"Upload FAILED ({action_resp.strip()!r}) - "
                  f"keeping {len(batch)} sample(s) buffered for retry next cycle")

    # Shutting down: flush whatever the sampler queued since the last drain
    # to the backup file, but don't kick off one more upload attempt mid-exit.
    leftover = drain_queue(sample_queue)
    if leftover:
        append_backup(leftover)
        print(f"Flushed {len(leftover)} remaining sample(s) to {BACKUP_FILE}")
    if batch:
        print(f"{len(batch)} sample(s) were never successfully uploaded "
              f"(still present in {BACKUP_FILE})")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--upload-interval", type=float, default=UPLOAD_INTERVAL_S,
                         help=f"seconds between upload attempts (default: {UPLOAD_INTERVAL_S})")
    parser.add_argument("--sample-interval", type=float, default=SAMPLE_INTERVAL_S,
                         help=f"seconds between sensor samples (default: {SAMPLE_INTERVAL_S})")
    parser.add_argument("--url", default=UPLOAD_URL, help=f"upload endpoint (default: {UPLOAD_URL})")
    parser.add_argument("--no-upload", action="store_true",
                         help="sample + write local backup only, skip the LTE modem entirely")
    parser.add_argument("--verbose", action="store_true",
                         help="print each AT command's response during upload (for troubleshooting)")
    parser.add_argument("--no-watchdog", action="store_true",
                         help="skip the plain-AT health check before each upload attempt and "
                              "always go straight to upload_batch() (default: watchdog on)")
    args = parser.parse_args()

    print(f"Opening GPS on {GPS_PORT} @ {GPS_BAUD}...")
    gps = LC29HDiagnostic(GPS_PORT, GPS_BAUD)

    print(f"Opening TB600 I2C bus {TB600_I2C_BUS}...")
    bus = smbus2.SMBus(TB600_I2C_BUS)
    sensor_info = discover_sensors(bus)
    column_names = build_column_names(sensor_info) if sensor_info else {}
    if sensor_info:
        print(f"Found {len(sensor_info)} TB600 sensor(s): "
              + ", ".join(f"0x{a:02X}={i['sensor_type']}" for a, i in sensor_info.items()))
    else:
        print("WARNING: no TB600 sensors found (check wiring/addresses) - "
              "logging GPS only until sensors are detected on next run.")

    at_ser = None
    if not args.no_upload:
        print(f"Opening modem AT port {AT_PORT} @ {AT_BAUD}...")
        at_ser = serial.Serial(AT_PORT, AT_BAUD, timeout=1)
    else:
        print("--no-upload set: skipping modem, samples go to local backup only.")

    print(f"Sampling every {args.sample_interval}s, uploading every {args.upload_interval}s (parallel threads)")
    print(f"Local backup: {BACKUP_FILE}")

    sample_queue = queue.Queue(maxsize=QUEUE_MAXSIZE)
    stop_event = threading.Event()

    sampler = threading.Thread(
        target=sample_loop,
        args=(gps, bus, sensor_info, column_names, sample_queue, args.sample_interval, stop_event),
        daemon=True,
    )
    uploader = threading.Thread(
        target=upload_loop,
        args=(at_ser, sample_queue, args.upload_interval, args.url, args.verbose, args.no_upload,
              not args.no_watchdog, stop_event),
        daemon=True,
    )
    sampler.start()
    uploader.start()

    try:
        # join() with a short timeout instead of no timeout so KeyboardInterrupt
        # (Ctrl+C) actually gets noticed promptly rather than sitting blocked.
        while sampler.is_alive():
            sampler.join(timeout=1)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop_event.set()
        sampler.join(timeout=5)
        # The uploader may be mid-upload_batch() when stop_event gets set - it
        # won't abandon an in-flight AT+HTTP exchange early (that's what wedged
        # the modem once already, see upload_batch()'s CONNECTTO comment), so
        # shutdown can legitimately take up to ~ACTION_WAIT_S seconds here.
        print(f"Waiting for the uploader thread to finish (up to ~{ACTION_WAIT_S}s if an upload is in flight)...")
        uploader.join(timeout=ACTION_WAIT_S + 15)

        bus.close()
        gps.close()
        if at_ser:
            at_ser.close()


if __name__ == "__main__":
    main()
