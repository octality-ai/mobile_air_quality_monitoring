#!/usr/bin/env python3
"""Quick connectivity test for a Quectel LC29H(BA) GNSS module over UART.

Does two things:
  1. Passive listen - the LC29H streams NMEA sentences on its own (~1 Hz)
     once powered and fixed/searching, so if wiring+power+baud are all
     correct you should see $Gx... lines with no action needed.
  2. Active probe - sends a Quectel proprietary version query
     ($PQTMVERNO*58) and listens for a response, in case NMEA output is
     disabled or you just want a definite round-trip check.

Zero bytes on BOTH steps points at wiring/power (TX/RX swapped, no shared
GND, module unpowered, or wrong UART header on the breakout) rather than
anything on the Pi side - use `pinctrl get <txd_pin> <rxd_pin>` and
`dtoverlay -l` to confirm the port itself is muxed/enabled correctly first.

Usage:
    python3 lc29h_test.py                       # /dev/ttyAMA0 @ 115200
    python3 lc29h_test.py --port /dev/ttyAMA10
    python3 lc29h_test.py --baud 9600 --seconds 10

Note on --port: don't assume /dev/serial0 points at the right device - on
this Pi 5, both /dev/ttyAMA0 and /dev/ttyAMA10 get created for GPIO14/15
(pinctrl labels them identically, TXD0/RXD0), but only one is actually
live. Confirmed by direct test (streaming data while polling the raw GPIO14
level with `pinctrl get 14`): /dev/ttyAMA10 never toggles the pin at all
(dead - don't use it, despite /dev/serial0 pointing there by default);
/dev/ttyAMA0 does toggle it and is the one that actually works.
"""
import argparse
import time

import serial


def listen(ser, seconds, label):
    print(f"[{label}] listening for {seconds}s...")
    end = time.time() + seconds
    lines = 0
    while time.time() < end:
        line = ser.readline()
        if line:
            lines += 1
            print(" ", line.decode(errors="replace").rstrip())
    print(f"[{label}] {lines} line(s) received")
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", default="/dev/ttyAMA0", help="serial device (default: /dev/ttyAMA0)")
    parser.add_argument("--baud", type=int, default=115200, help="baud rate (default: 115200)")
    parser.add_argument("--seconds", type=int, default=6, help="seconds to listen per phase (default: 6)")
    args = parser.parse_args()

    print(f"Opening {args.port} @ {args.baud} baud...")
    with serial.Serial(args.port, args.baud, timeout=1) as ser:
        passive = listen(ser, args.seconds, "passive")

        print("Sending PQTMVERNO version query...")
        ser.write(b"$PQTMVERNO*58\r\n")
        active = listen(ser, args.seconds, "active")

    if passive == 0 and active == 0:
        print("\nNo data at all (passive or active). Likely wiring/power, not the Pi's UART config:")
        print("  - TX/RX crossed? Pi TXD -> module RX, Pi RXD -> module TX")
        print("  - Shared GND between Pi and module?")
        print("  - Module actually powered (check its LED)?")
        print("  - Wired to the module's NMEA UART, not a debug/secondary UART?")
    elif passive == 0:
        print("\nNo passive NMEA output, but the active probe got a response - "
              "NMEA output may just be disabled on this module.")
    else:
        print("\nLooks alive.")


if __name__ == "__main__":
    main()
