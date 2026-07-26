#!/usr/bin/env python3
"""Query an EC Sense TB600B&C gas sensor module over UART0 (/dev/serial0)."""
import serial
import time

PORT = "/dev/serial0"
BAUD = 9600

SENSOR_TYPES = {
    0x17: "HCHO", 0x18: "VOC", 0x19: "CO", 0x1A: "Cl2", 0x1B: "H2",
    0x1C: "H2S", 0x1D: "HCl", 0x1E: "HCN", 0x1F: "HF", 0x20: "NH3",
    0x21: "NO2", 0x22: "O2", 0x23: "O3", 0x24: "SO2", 0x25: "HBr",
    0x26: "Br2", 0x27: "F2", 0x28: "PH3", 0x29: "AsH3", 0x2A: "SiH4",
    0x2B: "GeH4", 0x2C: "B2H6", 0x2D: "BF3", 0x2E: "WF6", 0x2F: "SiF4",
    0x30: "XeF2", 0x31: "TiF4", 0x32: "SMELL", 0x33: "IAQ", 0x34: "AQI",
    0x35: "NMHC", 0x36: "SOx", 0x37: "NOx", 0x38: "NO",
}

CONC1_UNITS = {0x02: "ppm", 0x04: "ppb", 0x08: "%vol."}


def checksum(payload):
    """payload = Byte[1..N-2] (everything between leading 0xFF and checksum byte)."""
    return (-sum(payload)) & 0xFF


def build_command(cmd_byte):
    body = [0x01, cmd_byte, 0x00, 0x00, 0x00, 0x00, 0x00]
    return bytes([0xFF] + body + [checksum(body)])


def query(ser, tx_bytes, rx_len, label):
    ser.reset_input_buffer()
    ser.write(tx_bytes)
    time.sleep(0.3)
    resp = ser.read(rx_len)
    print(f"{label}: TX={tx_bytes.hex(' ')}  RX={resp.hex(' ') if resp else '(no reply)'}")
    return resp


def main():
    with serial.Serial(PORT, BAUD, bytesize=8, parity="N", stopbits=1, timeout=1) as ser:
        # 4.2.1 Query sensor module parameters (method 1): single byte 0xD1 -> 9 bytes
        params = query(ser, bytes([0xD1]), 9, "Query params")
        if params and len(params) == 9:
            sensor_type, rng, unit, _, digital_place, chk = (
                params[0], (params[1] << 8) | params[2], params[3],
                params[4:7], params[7], params[8],
            )
            decimals = digital_place >> 4
            name = SENSOR_TYPES.get(sensor_type, f"0x{sensor_type:02X}")
            unit_name = CONC1_UNITS.get(unit, f"0x{unit:02X}")
            print(f"  Sensor type: {name}, range: {rng} {unit_name}, decimals: {decimals}")

        # 4.3 Query current gas concentration
        conc = query(ser, build_command(0x86), 9, "Query concentration")
        if conc and len(conc) == 9 and conc[0] == 0xFF and conc[1] == 0x86:
            conc2 = (conc[2] << 8) | conc[3]
            rng = (conc[4] << 8) | conc[5]
            conc1 = (conc[6] << 8) | conc[7]
            print(f"  Range raw: {rng}, Concentration-1 raw: {conc1}, Concentration-2 raw: {conc2}")

        # 4.6 Query software version
        ver = query(ser, bytes([0xD3]), 6, "Query software version")

        # 4.11 Query sensor serial
        serial_no = query(ser, bytes([0xD5]), 5, "Query serial number")


if __name__ == "__main__":
    main()
