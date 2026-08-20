#!/usr/bin/env python3
"""Assign a custom I2C address to a TB600B&C sensor (register 0xD0).

IMPORTANT: connect exactly ONE sensor to the bus before running this. All
TB600 sensors share the same default address (0x7E) until reassigned, so if
more than one is connected they will all respond to the write at once and
corrupt it.

Per the datasheet, the default address 0x7E remains active *in addition to*
the new custom address after this write - it is not replaced. That is what
makes it safe to assign addresses one sensor at a time: connect sensor 1,
assign it 0x50, disconnect it, connect sensor 2 (still at 0x7E), assign it
0x51, etc. Once all sensors have distinct custom addresses they can all be
wired to the bus simultaneously.

Usage:
    python3 tb600_set_address.py <new_address>
    e.g. python3 tb600_set_address.py 0x50
"""
import sys
import time

import smbus2

I2C_BUS = 3
DEFAULT_ADDR = 0x7E

# Conventional 7-bit I2C address range, avoiding reserved blocks
# (0x00-0x07 and 0x78-0x7F). The sensor itself does not enforce this - its
# own default (0x7E) sits inside the reserved 10-bit block - but staying
# in this range avoids clashes with other, better-behaved I2C devices.
VALID_RANGE = range(0x08, 0x78)


def read_register(bus, addr, reg, length):
    write = smbus2.i2c_msg.write(addr, [reg])
    read = smbus2.i2c_msg.read(addr, length)
    bus.i2c_rdwr(write, read)
    data = list(read)
    if sum(data[:-1]) & 0xFF != data[-1]:
        raise ValueError(f"checksum mismatch reading 0x{reg:02X} from 0x{addr:02X}: {data}")
    return data


def set_address(bus, new_addr):
    checksum = new_addr & 0xFF
    write = smbus2.i2c_msg.write(DEFAULT_ADDR, [0xD0, new_addr, checksum])
    bus.i2c_rdwr(write)


def main():
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <new_address e.g. 0x50>")
        sys.exit(1)

    new_addr = int(sys.argv[1], 0)
    if new_addr not in VALID_RANGE:
        print(f"Warning: 0x{new_addr:02X} is outside the conventional range "
              f"0x08-0x77. Proceeding anyway.")

    with smbus2.SMBus(I2C_BUS) as bus:
        print(f"Reading current sensor info at default address 0x{DEFAULT_ADDR:02X}...")
        info = read_register(bus, DEFAULT_ADDR, 0xD2, 6)
        print(f"  Found sensor: decimals={info[0]}, type=0x{info[1]:02X}, "
              f"unit=0x{info[2]:02X}, range={(info[3] << 8) | info[4]}")

        print(f"Writing new address 0x{new_addr:02X} to register 0xD0...")
        set_address(bus, new_addr)
        time.sleep(1)  # datasheet requires >= 1s between operations

        print(f"Verifying: reading register 0xD2 back from 0x{new_addr:02X}...")
        info_new = read_register(bus, new_addr, 0xD2, 6)
        print(f"  OK - sensor responds at new address 0x{new_addr:02X}")

        time.sleep(1)
        print(f"Confirming default address 0x{DEFAULT_ADDR:02X} is still active...")
        info_default = read_register(bus, DEFAULT_ADDR, 0xD2, 6)
        print(f"  OK - sensor still also responds at 0x{DEFAULT_ADDR:02X} (expected per datasheet)")

        print(f"\nDone. This sensor now answers at both 0x{new_addr:02X} and 0x{DEFAULT_ADDR:02X}.")
        print("Disconnect it and repeat for the next sensor with a different address "
              "before wiring multiple sensors to the bus together.")


if __name__ == "__main__":
    main()
