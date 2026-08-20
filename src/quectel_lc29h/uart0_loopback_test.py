#!/usr/bin/env python3
"""Self-test for the Pi's UART0 port, independent of the LC29H module.

Before physically wiring this: disconnect the LC29H, and instead place a
single jumper wire directly between physical pin 8 (GPIO14/TXD0) and
physical pin 10 (GPIO15/RXD0) on the 40-pin header - i.e. loop the Pi's
TX back into its own RX.

If this script sees its own bytes come back, UART0 itself (driver, pin
mux, baud config) is proven fine, and the module-not-responding problem
is entirely in the external wiring/power to the LC29H board. If it does
NOT see the bytes back, something is wrong with the loopback wire itself
(remove the jumper afterwards and reconnect the LC29H).
"""
import argparse

import serial

# NOTE: don't assume /dev/serial0 - on this Pi 5, both /dev/ttyAMA0 and
# /dev/ttyAMA10 exist for GPIO14/15 (pinctrl labels the pins identically,
# TXD0/RXD0, either way), but only one is actually live. Confirmed by
# streaming data while polling the raw GPIO14 level (`pinctrl get 14`):
# /dev/ttyAMA10 (what /dev/serial0 points at by default) never toggles the
# pin - it's dead. /dev/ttyAMA0 does toggle it and is the one that works.
PORT = "/dev/ttyAMA0"
BAUD = 115200


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=PORT, help=f"serial device (default: {PORT})")
    parser.add_argument("--baud", type=int, default=BAUD, help=f"baud rate (default: {BAUD})")
    args = parser.parse_args()

    print(f"Opening {args.port} @ {args.baud} baud...")
    print("Make sure GPIO14 (pin 8) is jumpered to GPIO15 (pin 10), LC29H disconnected.")
    with serial.Serial(args.port, args.baud, timeout=1) as ser:
        test_bytes = b"UART0 LOOPBACK TEST\r\n"
        ser.reset_input_buffer()
        ser.write(test_bytes)
        echoed = ser.read(len(test_bytes))

    if echoed == test_bytes:
        print("PASS - received back exactly what was sent. UART0 hardware/config is fine.")
    elif echoed:
        print(f"PARTIAL - got {echoed!r}, expected {test_bytes!r}. Check the jumper connection.")
    else:
        print("FAIL - got nothing back. Check that the jumper wire is actually bridging pin 8 to pin 10.")


if __name__ == "__main__":
    main()
