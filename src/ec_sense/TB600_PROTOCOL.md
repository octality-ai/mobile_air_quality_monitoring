# EC Sense TB600B&C Smart Gas Sensor Module — Protocol Reference

Summary of the vendor datasheets in this directory, for future integration work.
Source docs:
- `TB600B&C_PH3_I2C User Communication Protocol.pdf` (V1.1, 2023-10-19)
- `TB600B&C+Smart+Gas+Sensor+Module_I2C+User+Communication+Protocol_V1.5_20240618pdf.pdf` (V1.5, 2024-06-18) — **authoritative, supersedes V1.1**
- `TB600B&C+UART+Communication+Protocol_V2.0_20250221.pdf` (V2.0, 2025-02-21)

The module ships in either an I2C or a UART variant — check the part number on the
packaging/silkscreen to know which protocol applies. Wiring is the same 4-pin
connector (Green/Yellow/Black/Red) for both variants, just relabeled:

| Wire  | I2C   | UART |
|-------|-------|------|
| Green | SCL   | TX   |
| Yellow| SDA   | RX   |
| Black | GND   | GND  |
| Red   | VCC   | VCC  |

## I2C variant

- Signal voltage: **3.3V**
- Standard mode, max SCL clock: **20 kHz** (well below the Pi's 100 kHz default — must be configured explicitly, see Gotchas below)
- 7-bit default address: **0x7E** (falls in the `0x78–0x7F` reserved/10-bit range — see Gotchas)
- Read/write interval: **>= 1s** between operations
- Wiring: module TX/SCL → host SCL, module RX/SDA → host SDA (straight-through per the connector diagram, not crossed)

### Registers (per V1.5 — authoritative)

| Reg | Access | Len | Contents |
|-----|--------|-----|----------|
| `0xD0` | R/W | 2 | Byte[0]: custom I2C address; Byte[1]: checksum |
| `0xD1` | RO | 7 | Byte[0:1]: concentration (uint16); Byte[2:3]: temperature (int16, /100 °C); Byte[4:5]: humidity (uint16, /100 %RH); Byte[6]: checksum |
| `0xD2` | RO | 6 | Byte[0]: concentration decimal places; Byte[1]: sensor type (Table 2); Byte[2]: unit (Table 1); Byte[3:4]: range (uint16); Byte[5]: checksum |
| `0xD3` | RO | 7 | Byte[0:5]: software version (BCD); Byte[6]: checksum |
| `0xD4` | RO | 6 | Byte[0:4]: sensor serial (BCD); Byte[5]: checksum |
| `0xD5` | WO | 5 | Byte[0:3]: calibration concentration (IEEE754 float32, must be >= 0); Byte[4]: checksum |
| `0xD6` | WO | 2 | Byte[0]: `0x01` = restore factory calibration (other values ignored); Byte[1]: checksum |
| `0xD7` | R/W | 2 | Byte[0]: run LED, `0x00` off / `0x01` on; Byte[1]: checksum |
| `0xD8` | R/W | 2 | Byte[0]: sleep mode, `0x00` normal / `0x01` sleep; Byte[1]: checksum. After waking, wait **2s** before communicating. |

Checksum for all I2C registers = **simple sum** of the preceding data bytes, `& 0xFF`
(not negated — this differs from the UART variant's checksum, see below).

**Known V1.1 documentation bug**: V1.1 lists `0xD6` for factory reset, LED control,
*and* sleep mode simultaneously (clearly a copy-paste error). V1.5 corrects this to
`0xD6`/`0xD7`/`0xD8` respectively. Trust V1.5.

### Wire protocol (from datasheet reference C code)

Write: `START → addr(W) → ACK → reg_addr → ACK → data → ACK → STOP`
Read: `START → addr(W) → ACK → reg_addr → ACK → RESTART → addr(R) → ACK → data bytes (master ACKs each, NACKs last) → STOP`

`dev_add` in the reference code is the address **pre-shifted left by 1 bit** (i.e. the
raw wire byte) — this only matters if bit-banging I2C by hand. Standard Linux tools
(`i2c-tools`, `smbus2`, `python-smbus`) already take the unshifted 7-bit address
(`0x7E`) and handle the shift + R/W bit internally; no manual shifting needed there.

### I2C gotchas learned while bringing this sensor up

1. **`i2cdetect` skips `0x78–0x7F` by default** (reserved for 10-bit addressing), so
   the default `0x6B`-`0x42`-style scan will never see this sensor's `0x7E` address.
   Use `i2cdetect -y -a <bus>` to force a full scan including that range.
2. **Raspberry Pi 5 default I2C1 clock is 100 kHz**, 5x the sensor's 20 kHz max. Set
   it explicitly in `/boot/firmware/config.txt`:
   ```
   dtoverlay=i2c1-pi5,baudrate=20000
   ```
   (replaces the plain `dtparam=i2c_arm=on` line). Requires a reboot to take effect via config.txt.
   For quick testing without a reboot, the overlay can be reloaded dynamically:
   ```
   sudo dtoverlay -r i2c1-pi5
   sudo dtoverlay i2c1-pi5 baudrate=<hz>
   ```
   Verify the active clock with:
   ```
   python3 -c "import struct; print(struct.unpack('>I', open('/sys/firmware/devicetree/base/axi/pcie@1000120000/rp1/i2c@74000/clock-frequency','rb').read())[0])"
   ```
3. **Root cause, confirmed (2026-07-18)**: on the Pi 5's hardware I2C1 controller
   (RP1/DesignWare), the sensor ACKed address+register-select writes consistently at
   every clock speed tried (100/20/5 kHz), but every subsequent read — repeated-start
   or separate transaction, any register — was aborted. `dmesg` showed the real
   reason during these failures:
   ```
   i2c_designware 1f00074000.i2c: i2c_dw_handle_tx_abort: lost arbitration
   i2c_designware 1f00074000.i2c: i2c_dw_handle_tx_abort: SDA stuck at low
   ```
   The sensor is a bit-banged/software I2C slave that holds SDA low to clock-stretch
   while preparing its response. The DesignWare hardware controller misinterprets
   this as a lost-arbitration condition and aborts, which `i2c-tools` then reports
   to userspace as a generic NACK/"Remote I/O error". This is a Pi 5 (RP1)-specific
   issue — older Pi I2C controllers tolerate this sensor fine.

   **Fix**: switch the bus to the software bit-banged `i2c-gpio` Linux driver, which
   polls SCL/SDA state explicitly each cycle instead of relying on hardware
   arbitration logic, so it tolerates the stretching correctly. Confirmed working:
   register `0xD1` and `0xD2` both read back valid, checksum-verified data
   immediately once switched.

### Fix applied: hardware I2C1 replaced with software `i2c-gpio` (permanent)

`/boot/firmware/config.txt` was changed (same physical pins, GPIO2/GPIO3 — no
rewiring needed) from:
```
dtparam=i2c_arm=on
```
to:
```
dtoverlay=i2c-gpio,i2c_gpio_sda=2,i2c_gpio_scl=3,i2c_gpio_delay_us=50,bus=3
```
This creates the I2C bus at **`/dev/i2c-3`** instead of `/dev/i2c-1`. Any script
talking to this sensor should target bus 3 going forward.

**To revert to the default hardware I2C1** (e.g. if a future I2C device needs the
faster hardware bus and doesn't have this clock-stretching problem), change that
line back to:
```
dtparam=i2c_arm=on
```
(optionally add `dtoverlay=i2c1-pi5,baudrate=20000` instead, if the 20 kHz cap
still needs to be enforced for some other slow device on the same bus) and reboot.
The sensor will not be readable again under the hardware controller if reverted.

### Confirmed working read (2026-07-18)

```
$ i2ctransfer -y -a 3 w1@0x7e 0xd1 r7@0x7e
0x03 0x6a 0x0a 0xe4 0x16 0xf7 0x68
```
Decoded: concentration raw `0x036A`=874, temperature `0x0AE4`=2788 → 27.88°C,
humidity `0x16F7`=5879 → 58.79% RH, checksum `0x68` (sum of first 6 bytes & 0xFF
= 0x68 ✓).

```
$ i2ctransfer -y -a 3 w1@0x7e 0xd2 r6@0x7e
0x03 0x18 0x02 0x00 0x0a 0x27
```
Decoded: 3 decimal places, sensor type `0x18`=**VOC**, unit `0x02`=**ppm**,
range `0x000A`=10 ppm, checksum `0x27` ✓.

So concentration = 874 / 10^3 = **0.874 ppm VOC** — this unit is a VOC sensor
with a 10 ppm range.

### Running multiple sensors on one bus

All TB600 I2C sensors ship with the same default address (`0x7E`), so wiring
more than one to the same bus without reassigning addresses first will make
them all answer at once and corrupt communication.

Register `0xD0` (R/W, 2 bytes: `Byte[0]`=new address, `Byte[1]`=checksum=
`Byte[0]`) lets you assign each unit a custom address. Per the datasheet:
> "after modifying the address, the default address (0x7E) remains usable"

That's the key detail that makes this safe to do one sensor at a time on a
shared bus: the new address is *added*, not swapped in. Procedure:

1. Connect **only sensor 1** to the bus (at its default `0x7E`).
2. Run `python3 tb600_set_address.py 0x50` — writes register `0xD0`, then
   verifies the sensor answers at both `0x50` and `0x7E`.
3. Disconnect sensor 1 (or leave it — it no longer collides on its own, but
   the *next* unconfigured sensor would still clash with it at `0x7E` if both
   are on the bus during step 4).
4. Connect **only sensor 2**, run `tb600_set_address.py 0x51`, etc.
5. Once every sensor has a distinct custom address, wire them all to the bus
   together and pass the address list to the logger:
   ```
   python3 tb600_i2c_logger.py 0x50 0x51 0x52
   ```

Custom addresses should stay in `0x08`–`0x77` to avoid colliding with the
reserved `0x00–0x07` and `0x78–0x7F` blocks used by other I2C devices (the
sensor's own firmware doesn't enforce this — its factory default `0x7E` sits
inside that reserved range — but picking outside it avoids surprises with
other, more standards-compliant peripherals on the same bus).

### Deployed sensor registry

The specific address chosen is arbitrary to both the sensor and the logging
code (`tb600_i2c_logger.py` identifies each sensor's gas type at startup by
reading register `0xD2`, regardless of address) — this table exists purely
so a human doesn't have to probe the bus to remember which physical unit is
which. Update it whenever a sensor is added or reassigned.

| Address | Gas type | Status |
|---------|----------|--------|
| `0x50`  | VOC      | assigned |
| `0x51`  | CO       | assigned, confirmed on bus |
| `0x52`  | O3       | planned |
| `0x53`  | NO2      | planned |

## UART variant

- 9600 baud, 8 data bits, 1 stop bit, no parity, read/write interval **>= 1s**
- Two modes: **Query mode** (default on power-up/wake — host asks, sensor answers)
  and **Auto-reporting mode** (sensor pushes a frame every 1s, once switched)
- Checksum = **two's complement** of the sum of the payload bytes, `& 0xFF`
  (`-(sum) & 0xFF` — negated, unlike the I2C variant's plain sum)

### Commands

| Purpose | Tx bytes | Rx |
|---|---|---|
| Switch to auto-report | `FF 01 78 40 00 00 00 00 47` | — |
| Switch to query mode | `FF 01 78 41 00 00 00 00 46` | — |
| Query gas concentration | `FF 01 86 00 00 00 00 00 79` | `FF 86 Conc2(u16) Range(u16) Conc1(u16) chk` |
| Query gas conc + temp/RH | `FF 01 87 00 00 00 00 00 78` | 13 bytes incl. temp (int16), RH (u16) |
| Query sensor params (method 1) | `0xD1` | sensor type, range, unit, decimal places, chk |
| Query sensor params (method 2) | `0xD7` | same, `FF D7`-prefixed |
| Query temp/RH (method 1/2) | `0xD2` / `0xD6` | temp, RH, (chk for method 2) |
| Query software version | `0xD3` | 6-byte BCD |
| Query serial number | `0xD5` | 5-byte BCD |
| Enter/exit sleep (method 1) | `AF 53 6C 65 65 70` / `AE 45 78 69 74` | `4F 4B` ack |
| Enter/exit sleep (method 2) | `A1 53 6C 65 65 70 32` / `A2 45 78 69 74 32` | `FF A1/A2 ...` frame |
| LED on/off/status | `FF 01 88/89/8A 00 00 00 00 00 chk` | `4F 4B` ack, or status frame |
| Calibrate concentration | `FF 01 8D <float32 conc> 00 chk` | `4F 4B` ack |
| Restore factory calibration | `FF 01 8E 00 00 00 00 00 71` | `4F 4B` ack |

Concentration values need dividing by `10^decimal_places` (from the params query) to
get the real reading, in the unit given by the sensor type/unit codes.

## Sensor type codes (shared by both variants)

See Section 3 of either protocol doc for the full gas-name-to-hex table (CO=`0x19`,
NO2=`0x21`, O3=`0x23`, VOC=`0x18`, etc. — ~60 gases total). Unit codes:
`0x02`=ppm, `0x04`=ppb, `0x08`=%vol.
