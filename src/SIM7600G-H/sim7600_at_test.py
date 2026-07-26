#!/usr/bin/env python3
"""Quick non-interactive AT command check for the SIM7600G-H HAT.

Verifies the modem responds, the SIM is detected, checks signal quality
and network registration. Uses the dedicated AT port (/dev/ttyUSB2 per the
Waveshare port map: 0=diag, 1=NMEA/GPS, 2=AT, 3=modem/PPP, 4=audio).
"""
import time

import serial

PORT = "/dev/ttyUSB2"
BAUD = 115200

COMMANDS = [
    ("AT", "basic modem check"),
    ("ATI", "module info"),
    ("AT+CPIN?", "SIM status"),
    ("AT+CSQ", "signal quality"),
    ("AT+COPS?", "current operator"),
    ("AT+CREG?", "circuit-switched network registration"),
    ("AT+CGREG?", "GPRS network registration"),
    ("AT+CEREG?", "LTE network registration"),
]


def send_at(ser, command, timeout=1.0):
    ser.reset_input_buffer()
    ser.write((command + "\r\n").encode())
    time.sleep(timeout)
    resp = ser.read(ser.in_waiting) if ser.in_waiting else b""
    return resp.decode(errors="ignore").strip()


def main():
    with serial.Serial(PORT, BAUD, timeout=1) as ser:
        for command, label in COMMANDS:
            resp = send_at(ser, command)
            print(f"--- {command}  ({label}) ---")
            print(resp if resp else "(no response)")
            print()


if __name__ == "__main__":
    main()
