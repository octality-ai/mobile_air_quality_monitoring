#!/usr/bin/env python3
"""Continuous 1 Hz logger for one or more EC Sense TB600B&C gas sensors (I2C variant).

By default, auto-detects however many sensors are on the bus: probes every
address in the valid custom range (0x08-0x77, see TB600_PROTOCOL.md) plus
the factory default 0x7E, and keeps whichever ones answer register 0xD2 with
a valid checksum. Each sensor identifies its own gas type from that register
(e.g. VOC, CO, O3, NO2) - no address-to-gas mapping needs to be hardcoded
here. The logged CSV then has one row per second with columns named after
each detected gas type (e.g. VOC_concentration, CO_concentration, ...)
instead of being keyed by address.

Sensors must already have distinct addresses for auto-detection to resolve
them individually - two sensors still sharing the factory default 0x7E will
collide (deterministic checksum-invalid reads) and simply won't show up in
the scan. Use tb600_set_address.py to give each one a distinct custom
address first (see TB600_PROTOCOL.md, "Running multiple sensors on one bus"
and "Deployed sensor registry").

To skip auto-detection and log specific addresses instead, list them on the
command line:

    python3 tb600_i2c_logger.py 0x50 0x51 0x52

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
# Valid custom-address range (0x08-0x77) plus the factory default (0x7E).
# See TB600_PROTOCOL.md for why 0x00-0x07 and 0x78-0x7F are excluded.
SCAN_ADDRESSES = list(range(0x08, 0x78)) + [0x7E]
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


def discover_sensors(bus, candidates=None):
    """Probe candidate addresses and return {addr: info} for whichever ones
    answer register 0xD2 with a valid checksum.

    OSError (no device / NACK) and ValueError (checksum mismatch, e.g. two
    sensors still colliding on the shared default address 0x7E) both just
    mean "nothing usable here" and are skipped rather than raised - this is
    a scan, not a read of a known-present sensor.
    """
    found = {}
    for addr in candidates if candidates is not None else SCAN_ADDRESSES:
        try:
            found[addr] = read_sensor_info(bus, addr)
        except (OSError, ValueError):
            continue
    return found


def build_column_names(sensor_info):
    """Map address -> column-name prefix, using each sensor's gas type
    (e.g. "VOC", "CO"), disambiguated with the address suffix if two
    detected sensors happen to share the same gas type.
    """
    type_counts = {}
    for info in sensor_info.values():
        type_counts[info["sensor_type"]] = type_counts.get(info["sensor_type"], 0) + 1

    names = {}
    for addr, info in sensor_info.items():
        gas_type = info["sensor_type"]
        if type_counts[gas_type] > 1:
            names[addr] = f"{gas_type}_0x{addr:02X}"
        else:
            names[addr] = gas_type
    return names


def build_fieldnames(addresses, column_names):
    fieldnames = ["timestamp"]
    for addr in addresses:
        name = column_names[addr]
        fieldnames += [f"{name}_concentration", f"{name}_unit", f"{name}_temperature_c", f"{name}_humidity_pct"]
    return fieldnames


def initialize_csv(fieldnames):
    with open(CSV_FILE, "w", newline="") as csvfile:
        csv.DictWriter(csvfile, fieldnames=fieldnames).writeheader()


def write_buffer_to_csv(buffer, fieldnames):
    if not buffer:
        return
    with open(CSV_FILE, "a", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writerows(buffer)
    print(f"Wrote {len(buffer)} measurements to CSV")
    buffer.clear()


def main():
    manual_addresses = [int(a, 0) for a in sys.argv[1:]] if len(sys.argv) > 1 else None

    with smbus2.SMBus(I2C_BUS) as bus:
        if manual_addresses:
            print(f"Using manually specified addresses: {[f'0x{a:02X}' for a in manual_addresses]}")
            sensor_info = {addr: read_sensor_info(bus, addr) for addr in manual_addresses}
        else:
            print("Auto-detecting TB600 sensors on the bus "
                  f"(scanning 0x{SCAN_ADDRESSES[0]:02X}-0x{SCAN_ADDRESSES[-2]:02X} and 0x7E)...")
            sensor_info = discover_sensors(bus)

        if not sensor_info:
            print("No sensors found. Check wiring, or that each sensor has a distinct address "
                  "(see TB600_PROTOCOL.md).")
            return

        addresses = sorted(sensor_info)
        column_names = build_column_names(sensor_info)
        fieldnames = build_fieldnames(addresses, column_names)

        print(f"Found {len(addresses)} sensor(s):")
        for addr in addresses:
            info = sensor_info[addr]
            print(f"  0x{addr:02X}: {info['sensor_type']} (column '{column_names[addr]}'), "
                  f"range {info['range']} {info['unit']}, {info['decimals']} decimal place(s)")

        print(f"Data will be saved to: {CSV_FILE}")
        print("Press Ctrl+C to stop")

        initialize_csv(fieldnames)
        buffer = []
        last_write_time = time.time()

        try:
            while True:
                loop_start = time.time()
                row = {"timestamp": datetime.now().isoformat()}
                display_bits = []
                for addr in addresses:
                    info = sensor_info[addr]
                    name = column_names[addr]
                    try:
                        m = read_measurement(bus, addr, info["decimals"], info["unit"])
                        row[f"{name}_concentration"] = m["concentration"]
                        row[f"{name}_unit"] = m["unit"]
                        row[f"{name}_temperature_c"] = m["temperature_c"]
                        row[f"{name}_humidity_pct"] = m["humidity_pct"]
                        display_bits.append(f"{name}={m['concentration']:.{info['decimals']}f}{m['unit']}")
                    except (OSError, ValueError) as e:
                        print(f"0x{addr:02X} ({name}): read error: {e}")

                buffer.append(row)
                print(f"{row['timestamp']}: " + ", ".join(display_bits) + f" (buffered: {len(buffer)})")

                if time.time() - last_write_time >= BUFFER_WRITE_INTERVAL:
                    write_buffer_to_csv(buffer, fieldnames)
                    last_write_time = time.time()

                elapsed = time.time() - loop_start
                time.sleep(max(0.0, 1.0 - elapsed))
        except KeyboardInterrupt:
            print("\nLogging stopped.")
        finally:
            write_buffer_to_csv(buffer, fieldnames)


if __name__ == "__main__":
    main()
