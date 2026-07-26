#!/usr/bin/env python3
"""Continuous 1 Hz logger for one or more EC Sense TB600B&C gas sensors (I2C variant).

For each configured sensor address, reads register 0xD2 once at startup to
identify it (type/unit/range/decimal places), then polls register 0xD1 once
per second for concentration, temperature and humidity. Measurements are
buffered in memory and flushed to CSV periodically to limit SD card writes.

Multiple sensors share the same default address (0x7E) out of the box - use
tb600_set_address.py to give each one a distinct custom address first (see
TB600_PROTOCOL.md, "Running multiple sensors on one bus"), then list those
addresses here or on the command line:

    python3 tb600_i2c_logger.py 0x50 0x51 0x52

With no arguments it logs the single sensor at the default address 0x7E.

See TB600_PROTOCOL.md for the register map, checksum rules and the reason
this bus runs as software bit-banged i2c-gpio (bus 3) instead of hardware I2C1.
"""
import csv
import struct
import sys
import time
from datetime import datetime

import smbus2

I2C_BUS = 3
DEFAULT_ADDRESSES = [0x50]
BUFFER_WRITE_INTERVAL = 60  # seconds

SENSOR_TYPES = {
    0x17: "HCHO", 0x18: "VOC", 0x19: "CO", 0x1A: "Cl2", 0x1B: "H2",
    0x1C: "H2S", 0x1D: "HCl", 0x1E: "HCN", 0x1F: "HF", 0x20: "NH3",
    0x21: "NO2", 0x22: "O2", 0x23: "O3", 0x24: "SO2", 0x25: "HBr",
    0x26: "Br2", 0x27: "F2", 0x28: "PH3", 0x29: "AsH3", 0x2A: "SiH4",
    0x2B: "GeH4", 0x2C: "B2H6", 0x2D: "BF3", 0x2E: "WF6", 0x2F: "SiF4",
    0x30: "XeF2", 0x31: "TiF4", 0x32: "SMELL", 0x33: "IAQ", 0x34: "AQI",
    0x35: "NMHC", 0x36: "SOx", 0x37: "NOx", 0x38: "NO",
}
UNITS = {0x02: "ppm", 0x04: "ppb", 0x08: "%vol."}

CSV_FILE = f"tb600_measurements_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
FIELDNAMES = ["timestamp", "address", "concentration", "unit", "temperature_c", "humidity_pct"]


def read_register(bus, addr, reg, length):
    write = smbus2.i2c_msg.write(addr, [reg])
    read = smbus2.i2c_msg.read(addr, length)
    bus.i2c_rdwr(write, read)
    data = list(read)
    if sum(data[:-1]) & 0xFF != data[-1]:
        raise ValueError(f"checksum mismatch on register 0x{reg:02X} from 0x{addr:02X}: {data}")
    return data


def read_sensor_info(bus, addr):
    data = read_register(bus, addr, 0xD2, 6)
    decimals, sensor_type, unit, range_hi, range_lo, _ = data
    return {
        "decimals": decimals,
        "sensor_type": SENSOR_TYPES.get(sensor_type, f"0x{sensor_type:02X}"),
        "unit": UNITS.get(unit, f"0x{unit:02X}"),
        "range": (range_hi << 8) | range_lo,
    }


def read_measurement(bus, addr, decimals, unit):
    data = read_register(bus, addr, 0xD1, 7)
    conc_raw = (data[0] << 8) | data[1]
    temp_raw = struct.unpack(">h", bytes(data[2:4]))[0]
    humidity_raw = (data[4] << 8) | data[5]
    return {
        "timestamp": datetime.now().isoformat(),
        "address": f"0x{addr:02X}",
        "concentration": conc_raw / (10 ** decimals),
        "unit": unit,
        "temperature_c": temp_raw / 100.0,
        "humidity_pct": humidity_raw / 100.0,
    }


def initialize_csv():
    with open(CSV_FILE, "w", newline="") as csvfile:
        csv.DictWriter(csvfile, fieldnames=FIELDNAMES).writeheader()


def write_buffer_to_csv(buffer):
    if not buffer:
        return
    with open(CSV_FILE, "a", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=FIELDNAMES)
        writer.writerows(buffer)
    print(f"Wrote {len(buffer)} measurements to CSV")
    buffer.clear()


def main():
    addresses = [int(a, 0) for a in sys.argv[1:]] or DEFAULT_ADDRESSES

    print("Starting TB600 1 Hz I2C logging...")
    print(f"Sensor addresses: {[f'0x{a:02X}' for a in addresses]}")
    print(f"Data will be saved to: {CSV_FILE}")
    print("Press Ctrl+C to stop")

    initialize_csv()
    buffer = []
    last_write_time = time.time()

    with smbus2.SMBus(I2C_BUS) as bus:
        sensor_info = {}
        for addr in addresses:
            info = read_sensor_info(bus, addr)
            sensor_info[addr] = info
            print(f"  0x{addr:02X}: {info['sensor_type']}, range {info['range']} {info['unit']}, "
                  f"{info['decimals']} decimal place(s)")

        try:
            while True:
                loop_start = time.time()
                for addr in addresses:
                    info = sensor_info[addr]
                    try:
                        m = read_measurement(bus, addr, info["decimals"], info["unit"])
                        buffer.append(m)
                        print(f"0x{addr:02X}: {m['concentration']:.{info['decimals']}f} {m['unit']}, "
                              f"{m['temperature_c']:.2f}°C, {m['humidity_pct']:.2f}% RH "
                              f"(buffered: {len(buffer)})")
                    except (OSError, ValueError) as e:
                        print(f"0x{addr:02X}: read error: {e}")

                if time.time() - last_write_time >= BUFFER_WRITE_INTERVAL:
                    write_buffer_to_csv(buffer)
                    last_write_time = time.time()

                elapsed = time.time() - loop_start
                time.sleep(max(0.0, 1.0 - elapsed))
        except KeyboardInterrupt:
            print("\nLogging stopped.")
        finally:
            write_buffer_to_csv(buffer)


if __name__ == "__main__":
    main()
