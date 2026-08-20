#!/usr/bin/env python3
"""POC: read one TB600 measurement and POST it as JSON to a remote server
over the SIM7600G-H modem's LTE connection.

Uses the modem's built-in AT+HTTP* client rather than a raw AT+CIPOPEN TCP
socket, because the receiving endpoint is HTTPS (ngrok terminates TLS) -
AT+HTTPPARA="URL","https://..." handles the TLS handshake for us, whereas
a plain AT+CIPOPEN "TCP" socket only speaks cleartext and can't talk to an
https:// URL directly.

Single-shot script for validating the upload path end to end; not a
continuous logger.
"""
import json
import os
import sys
import time

import serial
import smbus2

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ec_sense"))
from tb600_i2c_logger import read_sensor_info, read_measurement  # noqa: E402

AT_PORT = "/dev/ttyUSB2"
BAUD = 115200
APN = "america.bics"
UPLOAD_URL = "https://revival-carat-retreat.ngrok-free.dev/upload"

I2C_BUS = 3
SENSOR_ADDR = 0x50


def send_at(ser, command, wait=1.0):
    ser.reset_input_buffer()
    ser.write((command + "\r\n").encode())
    time.sleep(wait)
    resp = ser.read(ser.in_waiting) if ser.in_waiting else b""
    return resp.decode(errors="ignore").strip()


def wait_for(ser, token, timeout=15):
    deadline = time.time() + timeout
    buf = ""
    while time.time() < deadline:
        if ser.in_waiting:
            buf += ser.read(ser.in_waiting).decode(errors="ignore")
            if token in buf:
                break
        time.sleep(0.2)
    return buf


def http_post_json(ser, url, payload):
    body = json.dumps(payload).encode()

    print(send_at(ser, "AT+HTTPTERM", 1))  # in case a session was left open
    print(send_at(ser, f'AT+CGDCONT=1,"IP","{APN}"', 1))
    print(send_at(ser, "AT+HTTPINIT", 1))
    print(send_at(ser, 'AT+HTTPPARA="CID",1', 1))
    print(send_at(ser, f'AT+HTTPPARA="URL","{url}"', 1))
    print(send_at(ser, 'AT+HTTPPARA="CONTENT","application/json"', 1))

    ser.reset_input_buffer()
    ser.write(f"AT+HTTPDATA={len(body)},10000\r\n".encode())
    print(wait_for(ser, "DOWNLOAD", timeout=5))
    ser.write(body)
    print(wait_for(ser, "OK", timeout=5))

    ser.reset_input_buffer()
    ser.write(b"AT+HTTPACTION=1\r\n")  # 1 = POST
    print(wait_for(ser, "+HTTPACTION:", timeout=20))

    print(send_at(ser, "AT+HTTPREAD=0,1024", 2))
    print(send_at(ser, "AT+HTTPTERM", 1))


def main():
    with smbus2.SMBus(I2C_BUS) as bus:
        info = read_sensor_info(bus, SENSOR_ADDR)
        m = read_measurement(bus, SENSOR_ADDR, info["decimals"], info["unit"])

    payload = {
        "sensor": info["sensor_type"],
        "address": m["address"],
        "concentration": m["concentration"],
        "unit": m["unit"],
        "temperature_c": m["temperature_c"],
        "humidity_pct": m["humidity_pct"],
        "timestamp": m["timestamp"],
    }
    print("Payload:", payload)

    with serial.Serial(AT_PORT, BAUD, timeout=1) as ser:
        http_post_json(ser, UPLOAD_URL, payload)


if __name__ == "__main__":
    main()
