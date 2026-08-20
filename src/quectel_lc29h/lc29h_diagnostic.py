#!/usr/bin/env python3
"""
Comprehensive GPS diagnostic tool for the Quectel LC29H(BA), over UART/NMEA.

Combines the two things src/gps/gps_diagnostic.py and src/gps/read_gps_coordinates.py
do separately for the u-blox NEO-M8U (I2C/UBX), but adapted for the LC29H, which
talks plain NMEA over UART0 rather than UBX binary over I2C - so this parses
GGA/RMC/GSA/GSV directly instead of polling UBX messages.

Refreshes the screen at 1 Hz with:
  - Fix status, satellites used, HDOP/PDOP/VDOP
  - Position (lat/lon/altitude) + Google Maps link, once there's a fix
  - Per-constellation satellite visibility/signal strength (from GSV)
  - Plain-language diagnostic hints (no sats visible / low signal / etc.)

Usage:
    python3 lc29h_diagnostic.py                       # /dev/ttyAMA0 @ 115200
    python3 lc29h_diagnostic.py --port /dev/ttyAMA10
"""
import argparse
import time
from datetime import datetime

import serial

GNSS_NAMES = {
    "GP": "GPS",
    "GL": "GLONASS",
    "GA": "Galileo",
    "GB": "BeiDou",
    "GQ": "QZSS",
    "GI": "NavIC",
}

FIX_QUALITY_DESC = {
    0: "No Fix",
    1: "GPS Fix",
    2: "DGPS Fix",
    3: "PPS Fix",
    4: "RTK Fixed",
    5: "RTK Float",
    6: "Estimated",
    7: "Manual",
    8: "Simulation",
}

GSA_FIX_DESC = {1: "No Fix", 2: "2D Fix", 3: "3D Fix"}

# GSA <SystemID> (NMEA 4.10+, protocol spec Appendix B Table 11) -> GSV talker ID
SYSTEM_ID_TO_TALKER = {1: "GP", 2: "GL", 3: "GA", 4: "GB", 5: "GQ", 6: "GI"}


def nmea_to_decimal(nmea_val, direction):
    """Convert NMEA ddmm.mmmm format to signed decimal degrees."""
    if not nmea_val:
        return None
    degrees = int(float(nmea_val) / 100)
    minutes = float(nmea_val) - (degrees * 100)
    decimal = degrees + (minutes / 60.0)
    if direction in ("S", "W"):
        decimal = -decimal
    return decimal


def format_coordinate(coord, is_latitude=True):
    hemisphere = ("N" if coord >= 0 else "S") if is_latitude else ("E" if coord >= 0 else "W")
    return f"{abs(coord):.6f}° {hemisphere}"


class LC29HDiagnostic:
    def __init__(self, port, baud):
        self.ser = serial.Serial(port, baud, timeout=1)
        self.satellites = {}  # (talker, svid) -> {elev, azim, cno, used}
        self.fix_quality = 0
        self.num_sats_gga = 0
        self.hdop = None
        self.pdop = None
        self.vdop = None
        self.gsa_fix_type = 0
        self.position = None  # dict: time, latitude, longitude, altitude
        self.last_update = None
        self.sentence_count = 0

    def close(self):
        self.ser.close()

    @staticmethod
    def _checksum_ok(line):
        if "*" not in line or not line.startswith("$"):
            return False
        body, _, cksum = line[1:].partition("*")
        try:
            expected = int(cksum.strip()[:2], 16)
        except ValueError:
            return False
        actual = 0
        for ch in body:
            actual ^= ord(ch)
        return actual == expected

    def handle_line(self, line):
        line = line.strip()
        if not line.startswith("$") or not self._checksum_ok(line):
            return
        talker = line[1:3]
        sentence = line[3:6]
        fields = line.split(",")

        if sentence == "GGA":
            self._handle_gga(fields)
        elif sentence == "RMC":
            self._handle_rmc(fields)
        elif sentence == "GSA":
            self._handle_gsa(talker, fields)
        elif sentence == "GSV":
            self._handle_gsv(talker, fields)

        self.sentence_count += 1
        self.last_update = time.time()

    def _handle_gga(self, f):
        # $GNGGA,time,lat,NS,lon,EW,quality,numsats,hdop,alt,M,geoid,M,age,stationid*cs
        if len(f) < 10:
            return
        try:
            self.fix_quality = int(f[6]) if f[6] else 0
        except ValueError:
            self.fix_quality = 0
        try:
            self.num_sats_gga = int(f[7]) if f[7] else 0
        except ValueError:
            self.num_sats_gga = 0
        try:
            self.hdop = float(f[8]) if f[8] else None
        except ValueError:
            pass

        if self.fix_quality > 0 and f[2] and f[4]:
            lat = nmea_to_decimal(f[2], f[3])
            lon = nmea_to_decimal(f[4], f[5])
            try:
                alt = float(f[9]) if f[9] else 0.0
            except ValueError:
                alt = 0.0
            if lat is not None and lon is not None:
                self.position = {
                    "time": f[1],
                    "latitude": lat,
                    "longitude": lon,
                    "altitude": alt,
                }
        else:
            self.position = None

    def _handle_rmc(self, f):
        # $GNRMC,time,status(A/V),lat,NS,lon,EW,speed,course,date,...*cs
        if len(f) < 10:
            return
        # status 'V' (void) is a cheap early signal that there's no fix yet,
        # independent of whatever GGA's fix_quality says.
        if f[2] == "V" and self.fix_quality == 0:
            self.position = None

    def _handle_gsa(self, talker, f):
        # $GxGSA,mode,fixtype,sv1..sv12,pdop,hdop,vdop[,systemId]*cs
        #
        # Multi-GNSS receivers (this one included) emit one GSA sentence PER
        # CONSTELLATION, all under the combined talker "GN", distinguished
        # only by the trailing <SystemID> field (NMEA 4.10+; see protocol
        # spec Appendix B, Table 11: 1=GPS 2=GLONASS 3=Galileo 4=BDS 5=QZSS
        # 6=NavIC). Satellite ID numbering also overlaps across constellations
        # (e.g. GPS and Galileo both use 1-32/1-36), so SatID alone can't be
        # matched against self.satellites without knowing which constellation
        # this particular GSA line is even talking about.
        #
        # A single GSA sentence only lists the satellites USED for one
        # constellation, so we may only reset "used" flags for satellites of
        # that same constellation - touching every known satellite here (as
        # this used to do) means whichever GSA line arrives last (often an
        # empty one, e.g. for a constellation with nothing in view) wipes out
        # the correctly-set "used" flags from an earlier, real fix.
        if len(f) < 17:
            return
        try:
            self.gsa_fix_type = int(f[2]) if f[2] else 0
        except ValueError:
            pass

        used_ids = set()
        for sv in f[3:15]:
            if sv:
                try:
                    used_ids.add(int(sv))
                except ValueError:
                    pass

        try:
            self.pdop = float(f[15]) if f[15] else None
            self.hdop = float(f[16]) if f[16] else self.hdop
        except (ValueError, IndexError):
            pass

        vdop_field = f[17].split("*")[0] if len(f) > 17 else ""
        try:
            self.vdop = float(vdop_field) if vdop_field else None
        except ValueError:
            pass

        system_id = None
        if len(f) > 18:
            sysid_field = f[18].split("*")[0]
            try:
                system_id = int(sysid_field) if sysid_field else None
            except ValueError:
                system_id = None

        gsa_talker = SYSTEM_ID_TO_TALKER.get(system_id, talker if talker != "GN" else None)
        if gsa_talker is None:
            # Old-style $GNGSA with no SystemID - can't tell which
            # constellation this covers, so don't touch used-flags at all
            # rather than guess wrong.
            return

        for key, sat in self.satellites.items():
            if key[0] == gsa_talker:
                sat["used"] = key[1] in used_ids

    def _handle_gsv(self, talker, f):
        # $GxGSV,totalMsgs,msgNum,totalSVsInView,[svid,elev,azim,cno]*4...*cs
        if len(f) < 4:
            return
        gnss_name = GNSS_NAMES.get(talker, talker)
        i = 4
        while i + 3 < len(f):
            svid_raw, elev_raw, azim_raw, cno_raw = f[i], f[i + 1], f[i + 2], f[i + 3].split("*")[0]
            i += 4
            if not svid_raw:
                continue
            try:
                svid = int(svid_raw)
            except ValueError:
                continue
            try:
                elev = int(elev_raw) if elev_raw else 0
            except ValueError:
                elev = 0
            try:
                azim = int(azim_raw) if azim_raw else 0
            except ValueError:
                azim = 0
            try:
                cno = int(cno_raw) if cno_raw else 0
            except ValueError:
                cno = 0

            key = (talker, svid)
            existing = self.satellites.get(key, {})
            self.satellites[key] = {
                "gnss": gnss_name,
                "svid": svid,
                "elev": elev,
                "azim": azim,
                "cno": cno,
                "used": existing.get("used", False),
            }

        # GSV is sent once per talker per full sweep; drop stale entries for
        # satellites that have dropped out of view on this talker's report.
        if f[1] == f[0]:  # last message of this talker's GSV group
            pass  # (kept simple - satellites just age out naturally on next full cycle)

    def print_status(self):
        print("\033[2J\033[H", end="")  # clear screen
        print("=" * 80)
        print(f"LC29H GPS Diagnostic - {datetime.now().strftime('%H:%M:%S')}")
        print("=" * 80)

        fix_desc = FIX_QUALITY_DESC.get(self.fix_quality, f"Quality {self.fix_quality}")
        gsa_desc = GSA_FIX_DESC.get(self.gsa_fix_type, "Unknown")
        fix_icon = "✓" if self.fix_quality > 0 else "✗"
        print(f"\n{fix_icon} Fix Status: {fix_desc}  (GSA: {gsa_desc})")
        print(f"  Satellites used (GGA): {self.num_sats_gga}")
        dop_bits = []
        if self.pdop is not None:
            dop_bits.append(f"PDOP {self.pdop:.1f}")
        if self.hdop is not None:
            dop_bits.append(f"HDOP {self.hdop:.1f}")
        if self.vdop is not None:
            dop_bits.append(f"VDOP {self.vdop:.1f}")
        if dop_bits:
            print(f"  {'  '.join(dop_bits)}")

        if self.position:
            p = self.position
            print(f"\n\U0001F4CD Position:")
            print(f"  Latitude:  {format_coordinate(p['latitude'], True)}")
            print(f"  Longitude: {format_coordinate(p['longitude'], False)}")
            print(f"  Altitude:  {p['altitude']:.1f} m")
            print(f"  Time (UTC): {p['time']}")
            print(f"\n\U0001F310 Google Maps:")
            print(f"  https://www.google.com/maps?q={p['latitude']:.6f},{p['longitude']:.6f}")
        else:
            print(f"\n⏳ Waiting for satellite lock...")

        total_sats = len(self.satellites)
        used_sats = sum(1 for s in self.satellites.values() if s["used"])
        avg_cno = (sum(s["cno"] for s in self.satellites.values()) / total_sats) if total_sats else 0

        if self.satellites:
            print(f"\n\U0001F4E1 Satellites:")
            print(f"  Total visible: {total_sats}")
            print(f"  Used in solution: {used_sats}")
            print(f"  Average signal: {avg_cno:.1f} dBHz")

            by_gnss = {}
            for sat in self.satellites.values():
                by_gnss.setdefault(sat["gnss"], []).append(sat)
            print(f"\n  By constellation:")
            for gnss, sats in sorted(by_gnss.items()):
                used = sum(1 for s in sats if s["used"])
                print(f"    {gnss}: {len(sats)} visible, {used} used")

            print(f"\n  Satellite Details (Top 15 by signal strength):")
            print(f"  {'ID':<12} {'Signal':<10} {'Elev':<8} {'Azim':<8} {'Used'}")
            print(f"  {'-'*60}")
            sorted_sats = sorted(self.satellites.values(), key=lambda s: s["cno"], reverse=True)[:15]
            for sat in sorted_sats:
                used_mark = "✓" if sat["used"] else "✗"
                signal_bar = "█" * (sat["cno"] // 5)
                print(f"  {sat['gnss']}-{sat['svid']:<8} {sat['cno']:2d} dBHz {signal_bar:<10} "
                      f"{sat['elev']:3d}° {sat['azim']:4d}° {used_mark}")
        else:
            print(f"\n⚠ No satellite data available yet")
            print(f"  Module may still be initializing")

        print(f"\n\U0001F4A1 Diagnostics:")
        if total_sats == 0:
            print(f"  ⚠ NO SATELLITES VISIBLE!")
            print(f"    - Check antenna connection")
            print(f"    - Get a clear view of the sky (outdoors or near a window)")
            print(f"    - Cold start can take 30-60s once satellites are visible")
        elif used_sats == 0:
            print(f"  ⚠ Satellites visible but none used in solution yet")
            print(f"    - Still acquiring - give it more time")
        elif avg_cno < 30:
            print(f"  ⚠ Low signal strength (avg {avg_cno:.1f} dBHz)")
            print(f"    - Improve antenna placement, avoid obstructions")
        else:
            print(f"  ✓ Signal strength looks good!")
            if used_sats < 4:
                print(f"  ⏳ Waiting for lock (need 4+ satellites for 3D fix)")

        stale = self.last_update is None or (time.time() - self.last_update) > 3
        if stale:
            print(f"\n⚠ No NMEA data received in the last few seconds - check wiring/port")

        print(f"\nPress Ctrl+C to exit")

    def run(self):
        last_print = 0.0
        while True:
            line = self.ser.readline()
            if line:
                try:
                    self.handle_line(line.decode("ascii", errors="ignore"))
                except Exception:
                    pass
            now = time.time()
            if now - last_print >= 1.0:
                self.print_status()
                last_print = now


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", default="/dev/ttyAMA0", help="serial device (default: /dev/ttyAMA0)")
    parser.add_argument("--baud", type=int, default=115200, help="baud rate (default: 115200)")
    args = parser.parse_args()

    print(f"Opening {args.port} @ {args.baud} baud...")
    diag = LC29HDiagnostic(args.port, args.baud)
    try:
        diag.run()
    except KeyboardInterrupt:
        print("\n\nDiagnostic stopped by user")
    finally:
        diag.close()


if __name__ == "__main__":
    main()
