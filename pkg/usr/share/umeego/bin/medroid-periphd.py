#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Zero-root Ubuntu Touch/Lomiri <-> MeeGo 1.2 Harmattan peripheral bridge daemon.

Runs on the Ubuntu Touch host (using native dbus-python + GLib.MainLoop) and
bridges host hardware services into umeego's unprivileged PR1.3 container:

  1. Sensors (com.nokia.SensorService + /tmp/sensord.sock + lis3lv02d/position):
     - Translates Harmattan 1-arg requestSensor / 2-arg releaseSensor and
       int32 XYZ (negated accelerometer to match libqtsensors_meego's sign
       convention) <-> host sensorfw 2-arg/3-arg calls and float XYZ.
     - Streams /run/sensord.sock samples for all 7 available sensors
       (accelerometer, gyroscope, magnetometer, compass, orientation,
       proximity, rotation) with per-sample float->int32 struct conversion.
     - Updates state/lis3_position (bind-mounted at
       /sys/devices/platform/lis3lv02d/position) on demand when opened (via
       inotify IN_OPEN/IN_ACCESS) so Marmalade/N9 games like NFS Shift get
       50 Hz tilt steering with zero idle drain when unused or suspended.
  2. Display brightness & safe MCE (com.nokia.mce):
     - Proxies safe display/ALS/blanking-pause queries & config writes to host
       com.nokia.mce while blocking shutdown/reboot/lock-mode requests.
     - Maps Harmattan 1..5 brightness levels <-> host 1..100 without altering
       the host's exact brightness until the guest explicitly writes a change.
     - Syncs guest GConf brightness via state/brightness_from_{host,guest}.
  3. Profile (com.nokia.profiled) & USB mode (com.meego.usb_moded):
     - Proxies host session profiled (ring/silent/meeting) and read-only
       usb_moded mode queries.
  4. Bluetooth (org.bluez, BlueZ 5 -> BlueZ 4):
     - Exposes org.bluez.Manager / Adapter / Device / Audio translating from
       host BlueZ 5 ObjectManager & Properties.
  5. NFC (org.sailfishos.nfc.{daemon,settings} -> com.nokia.nfc):
     - Exposes com.nokia.nfc.Manager / Adapter (power toggle + state) and
       bridges detected tags/NDEF targets when present.
  6. GPS / Location (org.freedesktop.Geoclue.Master -> positioningd.client):
     - Lazily starts host Geoclue Master (Hybris GNSS + MLSDB) when a guest
       QtLocation/Maps client calls configSession with Start, serializing
       QGeoPositionInfo in Qt 4.7 QDataStream format.
  7. Cellular / Telephony / SMS (org.ofono /ril_0 -> com.nokia.csd.*):
     - Publishes live registration, signal bars, operator, RAT, and call state
       into state/periph.status for ContextKit / sysuid.
     - Exposes com.nokia.csd.{CSNet,SIM,Call,SMS} backed by host oFono
       (including GSM 03.40 SMS-SUBMIT decode and SMS-DELIVER encode).

Signals:
  SIGUSR1: suspend (stop active sensor streams & Geoclue session immediately)
  SIGUSR2: resume (restart any still-active client sensor/Geoclue sessions)
  SIGTERM/SIGINT: clean release of all host sessions and exit.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import math
import os
import signal
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any

import dbus
import dbus.bus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib


HOST_SENSORD_SOCK = "/run/sensord.sock"
BRIGHT_TABLE = (10, 30, 55, 78, 100)
MCE_SAFE_CONFIG_KEYS = {
    "/system/osso/dsm/display/display_brightness",
    "/system/osso/dsm/display/max_display_brightness_levels",
    "/system/osso/dsm/display/als_enabled",
    "/system/osso/dsm/display/als_autobrightness",
    "/system/osso/dsm/display/display_dim_timeout",
    "/system/osso/dsm/display/display_blank_timeout",
    "/system/osso/dsm/display/color_profile",
    "/system/osso/dsm/display/use_low_power_mode",
    "/system/osso/dsm/display/use_adaptive_display_dimming",
}
MCE_WRITABLE_CONFIG_KEYS = {
    "/system/osso/dsm/display/display_brightness",
    "/system/osso/dsm/display/als_enabled",
    "/system/osso/dsm/display/als_autobrightness",
    "/system/osso/dsm/display/display_dim_timeout",
    "/system/osso/dsm/display/display_blank_timeout",
    "/system/osso/dsm/display/color_profile",
}

SENSOR_SPECS = {
    "accelerometersensor": ("local.AccelerometerSensor", "xyz", 24, "xyz_f32_neg"),
    "gyroscopesensor": ("local.GyroscopeSensor", "value", 24, "xyz_f32"),
    "rotationsensor": ("local.RotationSensor", "rotation", 24, "xyz_f32"),
    "magnetometersensor": ("local.MagnetometerSensor", "magneticField", 40, "raw"),
    "compasssensor": ("local.CompassSensor", "value", 24, "raw"),
    "orientationsensor": ("local.OrientationSensor", "orientation", 16, "raw"),
    "proximitysensor": ("local.ProximitySensor", "proximity", 16, "raw"),
}

_DEBUG = os.environ.get("MEDROID_PERIPH_DEBUG", "0") == "1"


def log(msg: str) -> None:
    print(f"medroid-periphd: {msg}", file=sys.stderr, flush=True)


def dlog(msg: str) -> None:
    if _DEBUG:
        log(msg)


def write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


def bright_host_to_guest(pct: int) -> int:
    pct = max(1, min(100, int(pct)))
    best_i = 0
    best_d = 999
    for i, v in enumerate(BRIGHT_TABLE):
        d = abs(v - pct)
        if d < best_d:
            best_d = d
            best_i = i
    return best_i + 1


def bright_guest_to_host(lvl: int) -> int:
    lvl = max(1, min(5, int(lvl)))
    return BRIGHT_TABLE[lvl - 1]


def parse_axis_map(spec: str) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    """Parse 'x,y,z' or '-y,x,-z' into ((idx, sign), ...)."""
    names = {"x": 0, "y": 1, "z": 2}
    parts = [p.strip().lower() for p in spec.split(",")]
    if len(parts) != 3:
        return ((0, 1), (1, 1), (2, 1))
    out = []
    for p in parts:
        sign = 1
        if p.startswith("-"):
            sign = -1
            p = p[1:]
        elif p.startswith("+"):
            p = p[1:]
        if p not in names:
            return ((0, 1), (1, 1), (2, 1))
        out.append((names[p], sign))
    return (out[0], out[1], out[2])


def clamp_i32(v: float) -> int:
    iv = int(round(v))
    if iv > 2147483647:
        return 2147483647
    if iv < -2147483648:
        return -2147483648
    return iv


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout:
            return b""
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def translate_sensor_batch(raw: bytes, count: int, kind: str) -> bytes:
    if kind == "raw":
        return raw
    neg = -1.0 if kind == "xyz_f32_neg" else 1.0
    out = bytearray(count * 24)
    for i in range(count):
        ts, x, y, z, tail = struct.unpack_from("<QfffI", raw, i * 24)
        struct.pack_into(
            "<QiiiI", out, i * 24,
            ts, clamp_i32(x * neg), clamp_i32(y * neg), clamp_i32(z * neg), tail,
        )
    return bytes(out)


# ---------------------------------------------------------------------------
# Qt 4.7 QDataStream serializer for QGeoPositionInfo
# ---------------------------------------------------------------------------

def _julian_day(dt: datetime.datetime) -> int:
    y, m, d = dt.year, dt.month, dt.day
    a = (14 - m) // 12
    y2 = y + 4800 - a
    m2 = m + 12 * a - 3
    return d + (153 * m2 + 2) // 5 + 365 * y2 + y2 // 4 - y2 // 100 + y2 // 400 - 32045


def serialize_qgeopositioninfo(
    ts_unix: float,
    lat: float,
    lon: float,
    alt: float | None = None,
    attrs: dict[int, float] | None = None,
) -> bytes:
    """Serialize QGeoPositionInfo in Qt 4.7 default QDataStream (big-endian, DoublePrecision)."""
    if math.isnan(lat) or math.isnan(lon):
        return b""
    dt = datetime.datetime.fromtimestamp(ts_unix or time.time(), tz=datetime.timezone.utc)
    jd = _julian_day(dt)
    msec = (dt.hour * 3600 + dt.minute * 60 + dt.second) * 1000 + dt.microsecond // 1000
    alt_v = float(alt) if (alt is not None and not math.isnan(alt)) else float("nan")
    items = list((attrs or {}).items())
    buf = bytearray()
    buf.extend(struct.pack(">IIBdddi", jd, msec, 1, float(lat), float(lon), alt_v, len(items)))
    for aid, val in items:
        # Qt 4.6+ QDataStream defaults to DoublePrecision even for operator<<(float).
        buf.extend(struct.pack(">id", int(aid), float(val)))
    return bytes(buf)


# ---------------------------------------------------------------------------
# Minimal GSM 03.40 SMS-SUBMIT decode & SMS-DELIVER encode (for csd.SMS)
# ---------------------------------------------------------------------------

_GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXT = {
    0x0A: "\f", 0x14: "^", 0x28: "{", 0x29: "}", 0x2F: "\\",
    0x3C: "[", 0x3D: "~", 0x3E: "]", 0x40: "|", 0x65: "€",
}
_GSM7_REV = {ch: i for i, ch in enumerate(_GSM7_BASIC)}


def _decode_semi_octets(data: bytes, digits: int) -> str:
    out = []
    for b in data:
        lo = b & 0x0F
        hi = (b >> 4) & 0x0F
        if lo < 10:
            out.append(str(lo))
        if hi < 10:
            out.append(str(hi))
    return "".join(out[:digits])


def _decode_gsm7(data: bytes, septets: int, skip_bits: int = 0) -> str:
    vals = []
    for i in range(septets):
        bit_pos = skip_bits + i * 7
        byte_idx = bit_pos // 8
        bit_off = bit_pos % 8
        if byte_idx >= len(data):
            break
        v = (data[byte_idx] >> bit_off) & 0x7F
        if bit_off > 1 and byte_idx + 1 < len(data):
            v |= (data[byte_idx + 1] << (8 - bit_off)) & 0x7F
        vals.append(v)
    out = []
    esc = False
    for v in vals:
        if esc:
            out.append(_GSM7_EXT.get(v, " "))
            esc = False
        elif v == 0x1B:
            esc = True
        else:
            out.append(_GSM7_BASIC[v] if v < len(_GSM7_BASIC) else " ")
    return "".join(out)


def decode_sms_submit_pdu(pdu: bytes) -> tuple[str, str]:
    """Decode a raw GSM 03.40 SMS-SUBMIT TPDU into (destination_number, text)."""
    if len(pdu) < 5:
        raise ValueError("PDU too short")
    fo = pdu[0]
    has_udhi = bool(fo & 0x40)
    vpf = (fo >> 3) & 0x03
    pos = 2  # skip FO, MR
    da_len = pdu[pos]
    da_toa = pdu[pos + 1]
    da_bytes = (da_len + 1) // 2
    pos += 2
    if pos + da_bytes + 3 > len(pdu):
        raise ValueError("PDU truncated at DA")
    da_raw = pdu[pos : pos + da_bytes]
    pos += da_bytes
    if (da_toa & 0x70) == 0x50:
        dest = _decode_gsm7(da_raw, (da_len * 4) // 7)
    else:
        dest = _decode_semi_octets(da_raw, da_len)
        if (da_toa & 0x70) == 0x10 and dest and not dest.startswith("+"):
            dest = "+" + dest
    _pid = pdu[pos]
    dcs = pdu[pos + 1]
    pos += 2
    if vpf == 2:
        pos += 1
    elif vpf in (1, 3):
        pos += 7
    if pos >= len(pdu):
        raise ValueError("PDU truncated at UDL")
    udl = pdu[pos]
    ud = pdu[pos + 1 :]
    coding = (dcs >> 2) & 0x03
    udhl = (ud[0] + 1) if (has_udhi and ud) else 0
    if coding == 2:  # UCS-2
        text = ud[udhl:udl].decode("utf-16-be", errors="replace")
    elif coding == 1:  # 8-bit
        text = ud[udhl:udl].decode("latin-1", errors="replace")
    else:  # GSM 7-bit
        skip_bits = (udhl * 8 + 6) // 7 * 7 if udhl else 0
        skip_septets = skip_bits // 7
        text = _decode_gsm7(ud, max(0, udl - skip_septets), skip_bits)
    return dest, text


def encode_sms_deliver_pdu(sender: str, text: str, ts_str: str = "") -> bytes:
    """Encode a minimal GSM 03.40 SMS-DELIVER TPDU (UCS-2 if non-GSM7)."""
    intl = sender.startswith("+")
    digits = "".join(c for c in sender if c.isdigit())
    toa = 0x91 if intl else 0x81
    oa_buf = bytearray()
    for i in range(0, len(digits), 2):
        lo = int(digits[i])
        hi = int(digits[i + 1]) if i + 1 < len(digits) else 0x0F
        oa_buf.append((hi << 4) | lo)
    dt = datetime.datetime.now(datetime.timezone.utc)
    if ts_str:
        try:
            dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        except ValueError:
            pass
    def bcd(v: int) -> int:
        v = v % 100
        return ((v % 10) << 4) | (v // 10)
    scts = bytes([bcd(dt.year), bcd(dt.month), bcd(dt.day),
                  bcd(dt.hour), bcd(dt.minute), bcd(dt.second), 0])
    # Always use UCS-2 if any character is outside basic GSM7 or text is short.
    use_ucs2 = any(ch not in _GSM7_REV for ch in text)
    if use_ucs2:
        dcs = 0x08
        ud = text.encode("utf-16-be")[:140]
        udl = len(ud)
    else:
        dcs = 0x00
        septets = [_GSM7_REV[ch] for ch in text[:160]]
        udl = len(septets)
        packed = bytearray((udl * 7 + 7) // 8)
        for i, v in enumerate(septets):
            bp = i * 7
            bi, bo = bp // 8, bp % 8
            packed[bi] |= (v << bo) & 0xFF
            if bo > 1 and bi + 1 < len(packed):
                packed[bi + 1] |= (v >> (8 - bo)) & 0xFF
        ud = bytes(packed)
    return bytes([0x04, len(digits), toa]) + bytes(oa_buf) + bytes([0x00, dcs]) + scts + bytes([udl]) + ud


# ---------------------------------------------------------------------------
# Shared ContextKit state file writer (consumed by medroid-battery-provider)
# ---------------------------------------------------------------------------

class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, str] = {
            "bt_enabled": "0",
            "bt_visible": "0",
            "bt_connected": "0",
            "profile_name": "general",
            "cell_reg": "offline",
            "cell_service": "no-coverage",
            "cell_bars": "0",
            "cell_strength": "0",
            "cell_name": "",
            "cell_tech": "",
            "cell_data_tech": "",
            "cell_packet_data": "0",
            "phone_call": "inactive",
            "loc_state": "off",
            "loc_lat": "",
            "loc_lon": "",
            "screen_blanked": "0",
            "screen_covered": "0",
            "power_save": "0",
        }
        self._dirty = True
        self._timer = 0
        self.flush()

    def set(self, **kwargs: Any) -> None:
        changed = False
        for k, v in kwargs.items():
            sv = str(v).replace("\n", " ").replace("\r", " ")
            if self.data.get(k) != sv:
                self.data[k] = sv
                changed = True
        if changed:
            self._dirty = True
            if self._timer == 0:
                self._timer = GLib.timeout_add(100, self._on_timer)

    def _on_timer(self) -> bool:
        self._timer = 0
        self.flush()
        return False

    def flush(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        lines = [f"{k}={v}" for k, v in sorted(self.data.items())]
        try:
            write_text_atomic(self.path, "\n".join(lines) + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 1. Sensors: com.nokia.SensorService + /tmp/sensord.sock + lis3lv02d
# ---------------------------------------------------------------------------

class SensorChannelProxy(dbus.service.Object):
    def __init__(self, conn: dbus.bus.BusConnection, mgr: "SensorBridge", name: str) -> None:
        self.mgr = mgr
        self.name = name
        spec = SENSOR_SPECS.get(name)
        self.iface = spec[0] if spec else f"local.{name}"
        self.getter = spec[1] if spec else ""
        self.kind = spec[3] if spec else "raw"
        super().__init__(conn=conn, object_path=f"/SensorManager/{name}")

    def _host_iface(self):
        return self.mgr.host_sensor_iface(self.name)

    def _read_value(self):
        hi = self._host_iface()
        if not hi or not self.getter:
            if self.kind.startswith("xyz"):
                return dbus.Struct((dbus.UInt64(0), dbus.Int32(0), dbus.Int32(0), dbus.Int32(0)), signature="tiii")
            if self.name == "compasssensor":
                return dbus.Struct((dbus.UInt64(0), dbus.Int32(0), dbus.Int32(0), dbus.Int32(0), dbus.Int32(0)), signature="tiiii")
            if self.name == "magnetometersensor":
                return dbus.Struct((dbus.UInt64(0),) + (dbus.Int32(0),) * 7, signature="tiiiiiii")
            return dbus.Struct((dbus.UInt64(0), dbus.UInt32(0)), signature="tu")
        try:
            raw = getattr(hi, self.getter)()
        except Exception:
            if self.kind.startswith("xyz"):
                return dbus.Struct((dbus.UInt64(0), dbus.Int32(0), dbus.Int32(0), dbus.Int32(0)), signature="tiii")
            return dbus.Struct((dbus.UInt64(0), dbus.UInt32(0)), signature="tu")
        if self.kind.startswith("xyz") and len(raw) >= 4:
            neg = -1.0 if self.kind == "xyz_f32_neg" else 1.0
            return dbus.Struct((
                dbus.UInt64(int(raw[0])),
                dbus.Int32(clamp_i32(float(raw[1]) * neg)),
                dbus.Int32(clamp_i32(float(raw[2]) * neg)),
                dbus.Int32(clamp_i32(float(raw[3]) * neg)),
            ), signature="tiii")
        return raw

    def _start(self, sid: int) -> None:
        self.mgr.start_session(self.name, int(sid))

    def _stop(self, sid: int) -> None:
        self.mgr.stop_session(self.name, int(sid))

    def _set_interval(self, sid: int, ms: int) -> None:
        hi = self._host_iface()
        if hi:
            try:
                hi.setInterval(dbus.Int32(sid), dbus.UInt32(max(1, int(ms))))
            except Exception:
                pass

    def _set_buf_interval(self, sid: int, ms: int) -> None:
        hi = self._host_iface()
        if hi:
            try:
                hi.setBufferInterval(dbus.Int32(sid), dbus.UInt32(max(0, int(ms))))
            except Exception:
                pass

    def _set_buf_size(self, sid: int, sz: int) -> None:
        hi = self._host_iface()
        if hi:
            try:
                hi.setBufferSize(dbus.Int32(sid), dbus.UInt32(max(1, int(sz))))
            except Exception:
                pass

    def _set_standby(self, sid: int, val: bool) -> None:
        hi = self._host_iface()
        if hi:
            try:
                hi.setStandbyOverride(dbus.Int32(sid), dbus.Boolean(bool(val)))
            except Exception:
                pass

    def _set_downsampling(self, sid: int, val: bool) -> None:
        hi = self._host_iface()
        if hi:
            try:
                hi.setDownsampling(dbus.Int32(sid), dbus.Boolean(bool(val)))
            except Exception:
                pass

    def _set_data_rate(self, sid: int, rate: float) -> None:
        hi = self._host_iface()
        if hi:
            try:
                hi.setDataRate(dbus.Int32(sid), dbus.Double(float(rate)))
            except Exception:
                pass

    def _props(self) -> dict[str, Any]:
        return {
            "isValid": dbus.Boolean(self.name in SENSOR_SPECS),
            "errorString": dbus.String(""),
            "errorCodeInt": dbus.Int32(0),
            "description": dbus.String(f"umeego bridged {self.name}"),
            "id": dbus.String(self.name),
            "type": dbus.String(self.name),
            "interval": dbus.Int32(20),
            "standbyOverride": dbus.Boolean(False),
            "bufferInterval": dbus.UInt32(0),
            "bufferSize": dbus.UInt32(1),
            "hwBuffering": dbus.Boolean(False),
        }

    @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="ss", out_signature="v")
    def Get(self, _iface: str, prop: str):
        if prop == self.getter and self.getter:
            return self._read_value()
        return self._props().get(prop, dbus.String(""))

    @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="s", out_signature="a{sv}")
    def GetAll(self, _iface: str):
        p = self._props()
        if self.getter:
            p[self.getter] = self._read_value()
        return dbus.Dictionary(p, signature="sv")

    @dbus.service.method("org.freedesktop.DBus.Properties", in_signature="ssv", out_signature="")
    def Set(self, _iface: str, _prop: str, _val: Any):
        pass


def _make_sensor_channel_cls(iface_name: str, getter: str, getter_sig: str, extra_methods: dict[str, Any] | None = None):
    attrs: dict[str, Any] = {}

    @dbus.service.method(iface_name, in_signature="i", out_signature="")
    def start(self, sid): self._start(sid)

    @dbus.service.method(iface_name, in_signature="i", out_signature="")
    def stop(self, sid): self._stop(sid)

    @dbus.service.method(iface_name, in_signature="ii", out_signature="")
    def setInterval(self, sid, ms): self._set_interval(sid, ms)

    @dbus.service.method(iface_name, in_signature="iu", out_signature="")
    def setBufferInterval(self, sid, ms): self._set_buf_interval(sid, ms)

    @dbus.service.method(iface_name, in_signature="iu", out_signature="")
    def setBufferSize(self, sid, sz): self._set_buf_size(sid, sz)

    @dbus.service.method(iface_name, in_signature="ib", out_signature="")
    def setStandbyOverride(self, sid, val): self._set_standby(sid, val)

    @dbus.service.method(iface_name, in_signature="ib", out_signature="")
    def setDownsampling(self, sid, val): self._set_downsampling(sid, val)

    @dbus.service.method(iface_name, in_signature="id", out_signature="")
    def setDataRate(self, sid, rate): self._set_data_rate(sid, rate)

    @dbus.service.method(iface_name, in_signature="", out_signature="b")
    def isValid(self): return dbus.Boolean(True)

    @dbus.service.method(iface_name, in_signature="", out_signature="s")
    def errorString(self): return dbus.String("")

    @dbus.service.method(iface_name, in_signature="", out_signature="i")
    def errorCodeInt(self): return dbus.Int32(0)

    @dbus.service.method(iface_name, in_signature="", out_signature="s")
    def description(self): return dbus.String(f"umeego bridged {self.name}")

    def _sensor_id(self): return dbus.String(self.name)
    _sensor_id.__name__ = "id"
    _sensor_id = dbus.service.method(iface_name, in_signature="", out_signature="s")(_sensor_id)

    def _sensor_type(self): return dbus.String(self.name)
    _sensor_type.__name__ = "type"
    _sensor_type = dbus.service.method(iface_name, in_signature="", out_signature="s")(_sensor_type)

    @dbus.service.method(iface_name, in_signature="", out_signature="i")
    def interval(self): return dbus.Int32(20)

    @dbus.service.method(iface_name, in_signature="", out_signature="b")
    def standbyOverride(self): return dbus.Boolean(False)

    @dbus.service.method(iface_name, in_signature="", out_signature="u")
    def bufferInterval(self): return dbus.UInt32(0)

    @dbus.service.method(iface_name, in_signature="", out_signature="u")
    def bufferSize(self): return dbus.UInt32(1)

    @dbus.service.method(iface_name, in_signature="", out_signature="b")
    def hwBuffering(self): return dbus.Boolean(False)

    @dbus.service.method(iface_name, in_signature="", out_signature="a(dd)")
    def getAvailableDataRanges(self):
        return dbus.Array([dbus.Struct((dbus.Double(-2000.0), dbus.Double(2000.0)))], signature="(dd)")

    @dbus.service.method(iface_name, in_signature="", out_signature="a(uu)")
    def getAvailableIntervals(self):
        return dbus.Array([dbus.Struct((dbus.UInt32(10), dbus.UInt32(1000)))], signature="(uu)")

    attrs.update({
        "start": start, "stop": stop, "setInterval": setInterval,
        "setBufferInterval": setBufferInterval, "setBufferSize": setBufferSize,
        "setStandbyOverride": setStandbyOverride, "setDownsampling": setDownsampling,
        "setDataRate": setDataRate, "isValid": isValid, "errorString": errorString,
        "errorCodeInt": errorCodeInt, "description": description, "id": _sensor_id,
        "type": _sensor_type, "interval": interval, "standbyOverride": standbyOverride,
        "bufferInterval": bufferInterval, "bufferSize": bufferSize,
        "hwBuffering": hwBuffering, "getAvailableDataRanges": getAvailableDataRanges,
        "getAvailableIntervals": getAvailableIntervals,
    })

    if getter:
        def _get(self):
            return self._read_value()
        _get.__name__ = getter
        attrs[getter] = dbus.service.method(iface_name, in_signature="", out_signature=getter_sig)(_get)

    if extra_methods:
        attrs.update(extra_methods)

    return type(SensorChannelProxy)(f"Sensor_{iface_name.replace('.', '_')}", (SensorChannelProxy,), attrs)


_SENSOR_CLASSES = {
    "accelerometersensor": _make_sensor_channel_cls("local.AccelerometerSensor", "xyz", "(tiii)"),
    "gyroscopesensor": _make_sensor_channel_cls("local.GyroscopeSensor", "value", "(tiii)"),
    "rotationsensor": _make_sensor_channel_cls("local.RotationSensor", "rotation", "(tiii)"),
    "magnetometersensor": _make_sensor_channel_cls("local.MagnetometerSensor", "magneticField", "(tiiiiiii)"),
    "compasssensor": _make_sensor_channel_cls("local.CompassSensor", "value", "(tiiii)"),
    "orientationsensor": _make_sensor_channel_cls("local.OrientationSensor", "orientation", "(tu)"),
    "proximitysensor": _make_sensor_channel_cls("local.ProximitySensor", "proximity", "(tu)"),
}


class SensorBridge(dbus.service.Object):
    def __init__(
        self,
        h_sys: dbus.bus.BusConnection,
        g_sys: dbus.bus.BusConnection,
        sock_path: Path,
        lis3_path: Path,
        state: StateStore,
    ) -> None:
        self.h_sys = h_sys
        self.g_sys = g_sys
        self.sock_path = sock_path
        self.lis3_path = lis3_path
        self.state = state
        self.pid = os.getpid()
        self.h_mgr = dbus.Interface(h_sys.get_object("com.nokia.SensorService", "/SensorManager"), "local.SensorManager")
        self.lock = threading.Lock()
        # sid -> (sensor_name, started)
        self.sessions: dict[int, tuple[str, bool]] = {}
        self.loaded: set[str] = set()
        self.suspended = False
        self.stop_ev = threading.Event()
        self.lis3_map = parse_axis_map(os.environ.get("MEDROID_LIS3_MAP", "x,y,z"))
        self.lis3_fd = -1
        self.lis3_last_access = 0.0
        self.lis3_sid = 0
        self.lis3_sock: socket.socket | None = None
        self.lis3_thread: threading.Thread | None = None
        self.lis3_stop = threading.Event()
        self.srv_sock: socket.socket | None = None
        self.channels: dict[str, SensorChannelProxy] = {}
        self.bus_name = dbus.service.BusName("com.nokia.SensorService", bus=g_sys)
        super().__init__(conn=g_sys, object_path="/SensorManager")
        for name, cls in _SENSOR_CLASSES.items():
            self.channels[name] = cls(g_sys, self, name)
        self._start_sock_server()
        self._start_lis3_watcher()
        # Watch host proximity changes if already active / poll softly? Keep event-driven via D-Bus signal.
        try:
            h_sys.add_signal_receiver(
                self._on_prox,
                dbus_interface="local.ProximitySensor",
                signal_name="dataAvailable",
                bus_name="com.nokia.SensorService",
            )
        except Exception:
            pass
        log(f"SensorService ready (7 sensors, sock={sock_path}, lis3={lis3_path})")

    def _on_prox(self, val) -> None:
        try:
            v = int(val[1])
            self.state.set(screen_covered="1" if v > 0 else "0")
        except Exception:
            pass

    def ensure_loaded(self, name: str) -> bool:
        if name not in SENSOR_SPECS:
            return False
        if name in self.loaded:
            return True
        try:
            self.h_mgr.loadPlugin(dbus.String(name))
            self.loaded.add(name)
            return True
        except Exception:
            return False

    def host_sensor_iface(self, name: str):
        if not self.ensure_loaded(name):
            return None
        try:
            return dbus.Interface(
                self.h_sys.get_object("com.nokia.SensorService", f"/SensorManager/{name}"),
                SENSOR_SPECS[name][0],
            )
        except Exception:
            return None

    @dbus.service.method("local.SensorManager", in_signature="s", out_signature="b")
    def loadPlugin(self, name: str):
        return dbus.Boolean(self.ensure_loaded(str(name)))

    @dbus.service.method("local.SensorManager", in_signature="s", out_signature="b")
    def pluginAvailable(self, name: str):
        return dbus.Boolean(str(name) in SENSOR_SPECS)

    @dbus.service.method("local.SensorManager", in_signature="", out_signature="as")
    def availablePlugins(self):
        return dbus.Array(list(SENSOR_SPECS.keys()), signature="s")

    @dbus.service.method("local.SensorManager", in_signature="", out_signature="as")
    def availableSensorPlugins(self):
        return dbus.Array(list(SENSOR_SPECS.keys()), signature="s")

    @dbus.service.method("local.SensorManager", in_signature="s", out_signature="i")
    def requestSensor(self, name: str):
        sname = str(name)
        if not self.ensure_loaded(sname):
            return dbus.Int32(-1)
        try:
            sid = int(self.h_mgr.requestSensor(dbus.String(sname), dbus.Int64(self.pid)))
            with self.lock:
                self.sessions[sid] = (sname, False)
            dlog(f"requestSensor {sname} -> sid={sid}")
            return dbus.Int32(sid)
        except Exception as e:
            dlog(f"requestSensor {sname} err: {e}")
            return dbus.Int32(-1)

    @dbus.service.method("local.SensorManager", in_signature="si", out_signature="b")
    def releaseSensor(self, name: str, sid: int):
        sname = str(name)
        isid = int(sid)
        with self.lock:
            self.sessions.pop(isid, None)
        try:
            ok = bool(self.h_mgr.releaseSensor(dbus.String(sname), dbus.Int32(isid), dbus.Int64(self.pid)))
            dlog(f"releaseSensor {sname} sid={isid} -> {ok}")
            return dbus.Boolean(ok)
        except Exception:
            return dbus.Boolean(False)

    @dbus.service.method("local.SensorManager", in_signature="", out_signature="i")
    def magneticDeviation(self):
        try:
            return dbus.Int32(int(self.h_mgr.magneticDeviation()))
        except Exception:
            return dbus.Int32(0)

    def start_session(self, name: str, sid: int) -> None:
        with self.lock:
            if sid in self.sessions:
                self.sessions[sid] = (name, True)
            sus = self.suspended
        if sus:
            return
        hi = self.host_sensor_iface(name)
        if hi:
            try:
                hi.start(dbus.Int32(sid))
            except Exception:
                pass

    def stop_session(self, name: str, sid: int) -> None:
        with self.lock:
            if sid in self.sessions:
                self.sessions[sid] = (name, False)
        hi = self.host_sensor_iface(name)
        if hi:
            try:
                hi.stop(dbus.Int32(sid))
            except Exception:
                pass

    def _start_sock_server(self) -> None:
        try:
            self.sock_path.unlink()
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        os.chmod(str(self.sock_path), 0o666)
        srv.listen(32)
        srv.settimeout(0.5)
        self.srv_sock = srv
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self) -> None:
        assert self.srv_sock is not None
        while not self.stop_ev.is_set():
            try:
                cli, _ = self.srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._proxy_client, args=(cli,), daemon=True).start()

    def _proxy_client(self, cli: socket.socket) -> None:
        hs: socket.socket | None = None
        try:
            cli.settimeout(2.0)
            hdr = recv_exact(cli, 4)
            if not hdr or len(hdr) != 4:
                return
            sid = struct.unpack("<i", hdr)[0]
            with self.lock:
                info = self.sessions.get(sid)
            sname = info[0] if info else "accelerometersensor"
            spec = SENSOR_SPECS.get(sname)
            elem_sz = spec[2] if spec else 24
            kind = spec[3] if spec else "raw"

            hs = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            hs.settimeout(2.0)
            hs.connect(HOST_SENSORD_SOCK)
            hs.sendall(hdr)
            tag = recv_exact(hs, 1)
            if not tag or len(tag) != 1:
                return
            cli.sendall(tag)
            hs.settimeout(0.5)
            cli.settimeout(1.0)
            while not self.stop_ev.is_set():
                cnt_b = recv_exact(hs, 4)
                if cnt_b is None:
                    break
                if cnt_b == b"":
                    continue
                cnt = struct.unpack("<I", cnt_b)[0]
                if cnt == 0:
                    continue
                if cnt > 1000:
                    break
                payload = recv_exact(hs, cnt * elem_sz)
                while payload == b"" and not self.stop_ev.is_set():
                    payload = recv_exact(hs, cnt * elem_sz)
                if not payload or len(payload) != cnt * elem_sz:
                    break
                out = translate_sensor_batch(payload, cnt, kind)
                cli.sendall(cnt_b + out)
        except OSError:
            pass
        finally:
            for s in (hs, cli):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def _write_lis3(self, x: int, y: int, z: int) -> None:
        if self.lis3_fd < 0:
            return
        # Space-padded decimal (NO leading zeros: fscanf "%i" parses leading 0 as octal!).
        cx = max(-9999, min(9999, int(x)))
        cy = max(-9999, min(9999, int(y)))
        cz = max(-9999, min(9999, int(z)))
        buf = f"({cx:5d},{cy:5d},{cz:5d})\n".encode("ascii")
        try:
            os.pwrite(self.lis3_fd, buf, 0)
        except OSError:
            pass

    def _start_lis3_watcher(self) -> None:
        self.lis3_path.parent.mkdir(parents=True, exist_ok=True)
        self.lis3_fd = os.open(str(self.lis3_path), os.O_RDWR | os.O_CREAT, 0o644)
        os.ftruncate(self.lis3_fd, 0)
        # Seed with a single initial accelerometer reading if available.
        ix, iy, iz = 0, 0, 1000
        try:
            hi = self.host_sensor_iface("accelerometersensor")
            if hi:
                raw = hi.xyz()
                vals = (float(raw[1]), float(raw[2]), float(raw[3]))
                ix = clamp_i32(vals[self.lis3_map[0][0]] * self.lis3_map[0][1])
                iy = clamp_i32(vals[self.lis3_map[1][0]] * self.lis3_map[1][1])
                iz = clamp_i32(vals[self.lis3_map[2][0]] * self.lis3_map[2][1])
        except Exception:
            pass
        self._write_lis3(ix, iy, iz)

        try:
            libc = ctypes.CDLL("libc.so.6")
            ifd = libc.inotify_init1(0o0004000 | 0o2000000)  # IN_NONBLOCK | IN_CLOEXEC
            if ifd >= 0:
                # IN_ACCESS (0x1) | IN_OPEN (0x20); our own single open + pwrite never re-fires these.
                wd = libc.inotify_add_watch(ifd, str(self.lis3_path).encode("utf-8"), 0x21)
                if wd >= 0:
                    self._ifd = ifd
                    GLib.io_add_watch(ifd, GLib.IO_IN, self._on_lis3_inotify)
                    GLib.timeout_add(1000, self._lis3_idle_check)
                    return
                os.close(ifd)
        except Exception as e:
            log(f"lis3 inotify unavailable ({e}); falling back to poll")
        self._ifd = -1

    def _on_lis3_inotify(self, fd: int, _cond: int) -> bool:
        try:
            while os.read(fd, 4096):
                pass
        except BlockingIOError:
            pass
        except OSError:
            return False
        self.lis3_last_access = time.monotonic()
        if not self.suspended and self.lis3_sid == 0:
            self._start_lis3_stream()
        return True

    def _lis3_idle_check(self) -> bool:
        if self.lis3_sid != 0 and (self.suspended or (time.monotonic() - self.lis3_last_access) > 3.0):
            self._stop_lis3_stream()
        return True

    def _start_lis3_stream(self) -> None:
        if self.lis3_sid != 0 or self.suspended:
            return
        if not self.ensure_loaded("accelerometersensor"):
            return
        try:
            sid = int(self.h_mgr.requestSensor(dbus.String("accelerometersensor"), dbus.Int64(self.pid)))
            hi = self.host_sensor_iface("accelerometersensor")
            if not hi or sid <= 0:
                return
            try:
                hi.setInterval(dbus.Int32(sid), dbus.UInt32(20))  # 50 Hz
            except Exception:
                pass
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(HOST_SENSORD_SOCK)
            s.sendall(struct.pack("<i", sid))
            tag = recv_exact(s, 1)
            if not tag or len(tag) != 1:
                s.close()
                self.h_mgr.releaseSensor(dbus.String("accelerometersensor"), dbus.Int32(sid), dbus.Int64(self.pid))
                return
            hi.start(dbus.Int32(sid))
            self.lis3_sid = sid
            self.lis3_sock = s
            self.lis3_stop.clear()
            self.lis3_thread = threading.Thread(target=self._lis3_loop, args=(s,), daemon=True)
            self.lis3_thread.start()
            log(f"lis3lv02d stream started sid={sid} (50 Hz)")
        except Exception as e:
            dlog(f"lis3 start err: {e}")

    def _lis3_loop(self, s: socket.socket) -> None:
        m0, m1, m2 = self.lis3_map
        s.settimeout(0.5)
        while not self.lis3_stop.is_set() and not self.stop_ev.is_set():
            cb = recv_exact(s, 4)
            if cb is None:
                break
            if cb == b"":
                continue
            cnt = struct.unpack("<I", cb)[0]
            if cnt == 0 or cnt > 1000:
                if cnt > 1000:
                    break
                continue
            raw = recv_exact(s, cnt * 24)
            while raw == b"" and not self.lis3_stop.is_set() and not self.stop_ev.is_set():
                raw = recv_exact(s, cnt * 24)
            if not raw or len(raw) != cnt * 24:
                break
            # Use the newest sample in the batch.
            _ts, x, y, z, _t = struct.unpack_from("<QfffI", raw, (cnt - 1) * 24)
            vals = (x, y, z)
            self._write_lis3(
                clamp_i32(vals[m0[0]] * m0[1]),
                clamp_i32(vals[m1[0]] * m1[1]),
                clamp_i32(vals[m2[0]] * m2[1]),
            )

    def _stop_lis3_stream(self) -> None:
        sid = self.lis3_sid
        if sid == 0:
            return
        self.lis3_sid = 0
        self.lis3_stop.set()
        if self.lis3_sock is not None:
            try:
                self.lis3_sock.close()
            except OSError:
                pass
            self.lis3_sock = None
        if self.lis3_thread is not None and self.lis3_thread.is_alive():
            self.lis3_thread.join(timeout=1.0)
        self.lis3_thread = None
        try:
            hi = self.host_sensor_iface("accelerometersensor")
            if hi:
                hi.stop(dbus.Int32(sid))
            self.h_mgr.releaseSensor(dbus.String("accelerometersensor"), dbus.Int32(sid), dbus.Int64(self.pid))
        except Exception:
            pass
        log(f"lis3lv02d stream stopped sid={sid}")

    def suspend(self) -> None:
        with self.lock:
            self.suspended = True
            items = list(self.sessions.items())
        self._stop_lis3_stream()
        for sid, (sname, started) in items:
            if started:
                hi = self.host_sensor_iface(sname)
                if hi:
                    try:
                        hi.stop(dbus.Int32(sid))
                    except Exception:
                        pass

    def resume(self) -> None:
        with self.lock:
            self.suspended = False
            items = list(self.sessions.items())
        for sid, (sname, started) in items:
            if started:
                hi = self.host_sensor_iface(sname)
                if hi:
                    try:
                        hi.start(dbus.Int32(sid))
                    except Exception:
                        pass

    def close(self) -> None:
        self.stop_ev.set()
        self._stop_lis3_stream()
        with self.lock:
            items = list(self.sessions.items())
            self.sessions.clear()
        for sid, (sname, _started) in items:
            try:
                hi = self.host_sensor_iface(sname)
                if hi:
                    hi.stop(dbus.Int32(sid))
                self.h_mgr.releaseSensor(dbus.String(sname), dbus.Int32(sid), dbus.Int64(self.pid))
            except Exception:
                pass
        if self.srv_sock is not None:
            try:
                self.srv_sock.close()
            except OSError:
                pass
        if getattr(self, "_ifd", -1) >= 0:
            try:
                os.close(self._ifd)
            except OSError:
                pass
        if self.lis3_fd >= 0:
            try:
                os.close(self.lis3_fd)
            except OSError:
                pass
        try:
            self.sock_path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 2. Safe MCE & Brightness bridge (com.nokia.mce)
# ---------------------------------------------------------------------------

class MceSignalProxy(dbus.service.Object):
    def __init__(self, g_sys: dbus.bus.BusConnection) -> None:
        super().__init__(conn=g_sys, object_path="/com/nokia/mce/signal")

    @dbus.service.signal("com.nokia.mce.signal", signature="s")
    def display_status_ind(self, status: str) -> None:
        pass

    @dbus.service.signal("com.nokia.mce.signal", signature="sv")
    def config_change_ind(self, key: str, val: Any) -> None:
        pass

    @dbus.service.signal("com.nokia.mce.signal", signature="b")
    def psm_state_ind(self, enabled: bool) -> None:
        pass

    @dbus.service.signal("com.nokia.mce.signal", signature="s")
    def tklock_mode_ind(self, mode: str) -> None:
        pass


class MceBridge(dbus.service.Object):
    def __init__(self, h_sys: dbus.bus.BusConnection, g_sys: dbus.bus.BusConnection, state_dir: Path, state: StateStore) -> None:
        self.h_req = dbus.Interface(h_sys.get_object("com.nokia.mce", "/com/nokia/mce/request"), "com.nokia.mce.request")
        self.sig = MceSignalProxy(g_sys)
        self.state = state
        self.from_host = state_dir / "brightness_from_host"
        self.from_guest = state_dir / "brightness_from_guest"
        self.last_guest_level = 0
        self.last_host_pct = 0
        self.last_guest_mtime = 0.0
        self.bus_name = dbus.service.BusName("com.nokia.mce", bus=g_sys)
        super().__init__(conn=g_sys, object_path="/com/nokia/mce/request")
        self._sync_from_host()
        h_sys.add_signal_receiver(self._on_cfg, dbus_interface="com.nokia.mce.signal", signal_name="config_change_ind", bus_name="com.nokia.mce")
        h_sys.add_signal_receiver(self._on_disp, dbus_interface="com.nokia.mce.signal", signal_name="display_status_ind", bus_name="com.nokia.mce")
        h_sys.add_signal_receiver(self._on_psm, dbus_interface="com.nokia.mce.signal", signal_name="psm_state_ind", bus_name="com.nokia.mce")
        GLib.timeout_add(400, self._poll_guest_brightness)
        log(f"MCE bridge ready (host_brightness={self.last_host_pct} -> level={self.last_guest_level})")

    def _sync_from_host(self) -> None:
        try:
            pct = int(self.h_req.get_config(dbus.String("/system/osso/dsm/display/display_brightness")))
            self.last_host_pct = pct
            lvl = bright_host_to_guest(pct)
            if lvl != self.last_guest_level:
                self.last_guest_level = lvl
                write_text_atomic(self.from_host, f"{lvl}\n")
        except Exception:
            pass
        try:
            st = str(self.h_req.get_display_status())
            self.state.set(screen_blanked="1" if st == "off" else "0")
        except Exception:
            pass
        try:
            psm = bool(self.h_req.get_psm_state())
            self.state.set(power_save="1" if psm else "0")
        except Exception:
            pass

    def _on_cfg(self, key: str, val: Any) -> None:
        sk = str(key)
        if sk == "/system/osso/dsm/display/display_brightness":
            pct = int(val)
            self.last_host_pct = pct
            lvl = bright_host_to_guest(pct)
            if lvl != self.last_guest_level:
                self.last_guest_level = lvl
                write_text_atomic(self.from_host, f"{lvl}\n")
            self.sig.config_change_ind(dbus.String(sk), dbus.Int32(lvl, variant_level=1))
        elif sk in MCE_SAFE_CONFIG_KEYS:
            self.sig.config_change_ind(dbus.String(sk), val)

    def _on_disp(self, status: str) -> None:
        st = str(status)
        self.state.set(screen_blanked="1" if st == "off" else "0")
        self.sig.display_status_ind(dbus.String(st))

    def _on_psm(self, enabled: bool) -> None:
        self.state.set(power_save="1" if enabled else "0")
        self.sig.psm_state_ind(dbus.Boolean(bool(enabled)))

    def _poll_guest_brightness(self) -> bool:
        try:
            st = self.from_guest.stat()
            if st.st_mtime != self.last_guest_mtime:
                self.last_guest_mtime = st.st_mtime
                raw = self.from_guest.read_text(encoding="ascii", errors="ignore").strip()
                lvl = int(raw)
                if 1 <= lvl <= 5 and lvl != self.last_guest_level:
                    self.last_guest_level = lvl
                    pct = bright_guest_to_host(lvl)
                    self.last_host_pct = pct
                    self.h_req.set_config(
                        dbus.String("/system/osso/dsm/display/display_brightness"),
                        dbus.Int32(pct, variant_level=1),
                    )
                    log(f"brightness guest level={lvl} -> host={pct}")
        except FileNotFoundError:
            pass
        except Exception as e:
            dlog(f"brightness sync err: {e}")
        return True

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="s")
    def get_display_status(self):
        return dbus.String(str(self.h_req.get_display_status()))

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="s")
    def get_cabc_mode(self):
        try:
            return dbus.String(str(self.h_req.get_cabc_mode()))
        except Exception:
            return dbus.String("off")

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="s")
    def get_color_profile(self):
        try:
            return dbus.String(str(self.h_req.get_color_profile()))
        except Exception:
            return dbus.String("hardcoded")

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="as")
    def get_color_profile_ids(self):
        try:
            return dbus.Array([str(x) for x in self.h_req.get_color_profile_ids()], signature="s")
        except Exception:
            return dbus.Array(["hardcoded"], signature="s")

    @dbus.service.method("com.nokia.mce.request", in_signature="s", out_signature="b")
    def req_color_profile_change(self, profile: str):
        try:
            return dbus.Boolean(bool(self.h_req.req_color_profile_change(dbus.String(profile))))
        except Exception:
            return dbus.Boolean(False)

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="u")
    def get_radio_states(self):
        try:
            return dbus.UInt32(int(self.h_req.get_radio_states()))
        except Exception:
            return dbus.UInt32(0)

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="ss")
    def get_call_state(self):
        try:
            s1, s2 = self.h_req.get_call_state()
            return (dbus.String(str(s1)), dbus.String(str(s2)))
        except Exception:
            return (dbus.String("none"), dbus.String("normal"))

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="s")
    def get_tklock_mode(self):
        return dbus.String("unlocked")

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="b")
    def get_psm_state(self):
        try:
            return dbus.Boolean(bool(self.h_req.get_psm_state()))
        except Exception:
            return dbus.Boolean(False)

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="s")
    def get_version(self):
        try:
            return dbus.String(str(self.h_req.get_version()))
        except Exception:
            return dbus.String("1.10.0")

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="s")
    def get_memory_level(self):
        try:
            return dbus.String(str(self.h_req.get_memory_level()))
        except Exception:
            return dbus.String("normal")

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="u")
    def get_touch_input_policy(self):
        return dbus.UInt32(1)

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="s")
    def get_display_blanking_policy(self):
        return dbus.String("active")

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="")
    def req_display_blanking_pause(self):
        try:
            self.h_req.req_display_blanking_pause()
        except Exception:
            pass

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="")
    def req_display_cancel_blanking_pause(self):
        try:
            self.h_req.req_display_cancel_blanking_pause()
        except Exception:
            pass

    @dbus.service.method("com.nokia.mce.request", in_signature="", out_signature="")
    def req_display_state_on(self):
        try:
            self.h_req.req_display_state_on()
        except Exception:
            pass

    @dbus.service.method("com.nokia.mce.request", in_signature="s", out_signature="v")
    def get_config(self, key: str):
        sk = str(key)
        if sk == "/system/osso/dsm/display/max_display_brightness_levels":
            return dbus.Int32(5, variant_level=1)
        if sk == "/system/osso/dsm/display/display_brightness":
            pct = int(self.h_req.get_config(dbus.String(sk)))
            return dbus.Int32(bright_host_to_guest(pct), variant_level=1)
        if sk in MCE_SAFE_CONFIG_KEYS:
            return self.h_req.get_config(dbus.String(sk))
        raise dbus.exceptions.DBusException(f"Unsupported key: {sk}", name="org.freedesktop.DBus.Error.InvalidArgs")

    @dbus.service.method("com.nokia.mce.request", in_signature="sv", out_signature="b")
    def set_config(self, key: str, val: Any):
        sk = str(key)
        if sk not in MCE_WRITABLE_CONFIG_KEYS:
            return dbus.Boolean(False)
        if sk == "/system/osso/dsm/display/display_brightness":
            iv = int(val)
            pct = bright_guest_to_host(iv) if iv <= 5 else max(1, min(100, iv))
            self.last_guest_level = bright_host_to_guest(pct)
            self.last_host_pct = pct
            write_text_atomic(self.from_host, f"{self.last_guest_level}\n")
            return dbus.Boolean(bool(self.h_req.set_config(dbus.String(sk), dbus.Int32(pct, variant_level=1))))
        return dbus.Boolean(bool(self.h_req.set_config(dbus.String(sk), val)))


# ---------------------------------------------------------------------------
# 3. Profile (com.nokia.profiled) & USB mode (com.meego.usb_moded)
# ---------------------------------------------------------------------------

class ProfileBridge(dbus.service.Object):
    def __init__(self, h_sess: dbus.bus.BusConnection, g_sess: dbus.bus.BusConnection, state: StateStore) -> None:
        self.h = dbus.Interface(h_sess.get_object("com.nokia.profiled", "/com/nokia/profiled"), "com.nokia.profiled")
        self.state = state
        self.bus_name = dbus.service.BusName("com.nokia.profiled", bus=g_sess)
        super().__init__(conn=g_sess, object_path="/com/nokia/profiled")
        try:
            state.set(profile_name=str(self.h.get_profile()))
        except Exception:
            pass
        h_sess.add_signal_receiver(self._on_changed, dbus_interface="com.nokia.profiled", signal_name="profile_changed", bus_name="com.nokia.profiled")
        log("profiled bridge ready")

    def _on_changed(self, changed: bool, active: bool, profile: str, values: Any) -> None:
        if active:
            self.state.set(profile_name=str(profile))
        try:
            vals = dbus.Array([dbus.Struct((dbus.String(a), dbus.String(b), dbus.String(c))) for a, b, c in values], signature="(sss)")
        except Exception:
            vals = dbus.Array([], signature="(sss)")
        self.profile_changed(dbus.Boolean(bool(changed)), dbus.Boolean(bool(active)), dbus.String(str(profile)), vals)

    @dbus.service.signal("com.nokia.profiled", signature="bbsa(sss)")
    def profile_changed(self, changed, active, profile, values): pass

    @dbus.service.method("com.nokia.profiled", in_signature="", out_signature="s")
    def get_profile(self): return dbus.String(str(self.h.get_profile()))

    @dbus.service.method("com.nokia.profiled", in_signature="s", out_signature="b")
    def set_profile(self, p): return dbus.Boolean(bool(self.h.set_profile(dbus.String(p))))

    @dbus.service.method("com.nokia.profiled", in_signature="", out_signature="as")
    def get_profiles(self): return dbus.Array([str(x) for x in self.h.get_profiles()], signature="s")

    @dbus.service.method("com.nokia.profiled", in_signature="s", out_signature="b")
    def has_profile(self, p): return dbus.Boolean(bool(self.h.has_profile(dbus.String(p))))

    @dbus.service.method("com.nokia.profiled", in_signature="s", out_signature="b")
    def has_value(self, k): return dbus.Boolean(bool(self.h.has_value(dbus.String(k))))

    @dbus.service.method("com.nokia.profiled", in_signature="s", out_signature="s")
    def get_type(self, k): return dbus.String(str(self.h.get_type(dbus.String(k))))

    @dbus.service.method("com.nokia.profiled", in_signature="s", out_signature="b")
    def is_writable(self, k): return dbus.Boolean(bool(self.h.is_writable(dbus.String(k))))

    @dbus.service.method("com.nokia.profiled", in_signature="", out_signature="as")
    def get_keys(self): return dbus.Array([str(x) for x in self.h.get_keys()], signature="s")

    @dbus.service.method("com.nokia.profiled", in_signature="ss", out_signature="s")
    def get_value(self, p, k): return dbus.String(str(self.h.get_value(dbus.String(p), dbus.String(k))))

    @dbus.service.method("com.nokia.profiled", in_signature="sss", out_signature="b")
    def set_value(self, p, k, v): return dbus.Boolean(bool(self.h.set_value(dbus.String(p), dbus.String(k), dbus.String(v))))

    @dbus.service.method("com.nokia.profiled", in_signature="s", out_signature="a(sss)")
    def get_values(self, p):
        res = self.h.get_values(dbus.String(p))
        return dbus.Array([dbus.Struct((dbus.String(a), dbus.String(b), dbus.String(c))) for a, b, c in res], signature="(sss)")


class UsbModedBridge(dbus.service.Object):
    def __init__(self, h_sys: dbus.bus.BusConnection, g_sys: dbus.bus.BusConnection) -> None:
        self.h = dbus.Interface(h_sys.get_object("com.meego.usb_moded", "/com/meego/usb_moded"), "com.meego.usb_moded")
        self.bus_name = dbus.service.BusName("com.meego.usb_moded", bus=g_sys)
        super().__init__(conn=g_sys, object_path="/com/meego/usb_moded")
        h_sys.add_signal_receiver(self._on_ind, dbus_interface="com.meego.usb_moded", signal_name="sig_usb_state_ind", bus_name="com.meego.usb_moded")
        log("usb_moded bridge ready (read-only)")

    def _on_ind(self, mode: str) -> None:
        self.sig_usb_state_ind(dbus.String(str(mode)))

    @dbus.service.signal("com.meego.usb_moded", signature="s")
    def sig_usb_state_ind(self, mode): pass

    @dbus.service.method("com.meego.usb_moded", in_signature="", out_signature="s")
    def mode_request(self): return dbus.String(str(self.h.mode_request()))

    @dbus.service.method("com.meego.usb_moded", in_signature="", out_signature="s")
    def get_config(self): return dbus.String(str(self.h.get_config()))

    @dbus.service.method("com.meego.usb_moded", in_signature="", out_signature="s")
    def get_modes(self): return dbus.String(str(self.h.get_modes()))


# ---------------------------------------------------------------------------
# 4. Bluetooth (BlueZ 5 -> BlueZ 4)
# ---------------------------------------------------------------------------

def _bz5_dev_to_bz4(props: dict[str, Any], adapter_path: str) -> dbus.Dictionary:
    d: dict[str, Any] = {
        "Address": dbus.String(str(props.get("Address", ""))),
        "Name": dbus.String(str(props.get("Name", props.get("Alias", "")))),
        "Alias": dbus.String(str(props.get("Alias", props.get("Name", "")))),
        "Icon": dbus.String(str(props.get("Icon", ""))),
        "Class": dbus.UInt32(int(props.get("Class", 0))),
        "UUIDs": dbus.Array([str(u) for u in props.get("UUIDs", [])], signature="s"),
        "Paired": dbus.Boolean(bool(props.get("Paired", False))),
        "Connected": dbus.Boolean(bool(props.get("Connected", False))),
        "Trusted": dbus.Boolean(bool(props.get("Trusted", False))),
        "Blocked": dbus.Boolean(bool(props.get("Blocked", False))),
        "LegacyPairing": dbus.Boolean(bool(props.get("LegacyPairing", False))),
        "Adapter": dbus.ObjectPath(adapter_path),
    }
    if "RSSI" in props:
        d["RSSI"] = dbus.Int16(int(props["RSSI"]))
    return dbus.Dictionary(d, signature="sv")


class Bluez4Device(dbus.service.Object):
    def __init__(self, h_sys: dbus.bus.BusConnection, g_sys: dbus.bus.BusConnection, path: str, adapter_path: str) -> None:
        self.h_sys = h_sys
        self.path = path
        self.adapter_path = adapter_path
        super().__init__(conn=g_sys, object_path=path)

    def _props_iface(self):
        return dbus.Interface(self.h_sys.get_object("org.bluez", self.path), "org.freedesktop.DBus.Properties")

    def _dev_iface(self):
        return dbus.Interface(self.h_sys.get_object("org.bluez", self.path), "org.bluez.Device1")

    @dbus.service.signal("org.bluez.Device", signature="sv")
    def PropertyChanged(self, name, value): pass

    @dbus.service.method("org.bluez.Device", in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        return _bz5_dev_to_bz4(dict(self._props_iface().GetAll("org.bluez.Device1")), self.adapter_path)

    @dbus.service.method("org.bluez.Device", in_signature="sv", out_signature="")
    def SetProperty(self, name: str, value: Any):
        sn = str(name)
        if sn in ("Alias", "Trusted", "Blocked"):
            self._props_iface().Set("org.bluez.Device1", sn, value)

    @dbus.service.method("org.bluez.Device", in_signature="", out_signature="")
    def Disconnect(self):
        self._dev_iface().Disconnect()

    @dbus.service.method("org.bluez.Device", in_signature="s", out_signature="a{us}")
    def DiscoverServices(self, _pattern: str):
        return dbus.Dictionary({}, signature="us")

    @dbus.service.method("org.bluez.Device", in_signature="", out_signature="")
    def CancelDiscovery(self):
        pass

    @dbus.service.method("org.bluez.Audio", in_signature="", out_signature="")
    def Connect(self):
        self._dev_iface().Connect()


class Bluez4Adapter(dbus.service.Object):
    def __init__(self, bridge: "BluezBridge", path: str) -> None:
        self.bridge = bridge
        self.path = path
        super().__init__(conn=bridge.g_sys, object_path=path)

    def _props_iface(self):
        return dbus.Interface(self.bridge.h_sys.get_object("org.bluez", self.path), "org.freedesktop.DBus.Properties")

    def _ad_iface(self):
        return dbus.Interface(self.bridge.h_sys.get_object("org.bluez", self.path), "org.bluez.Adapter1")

    def _find_dev_path(self, address: str) -> str | None:
        target = address.strip().upper().replace(":", "_")
        want = f"{self.path}/dev_{target}"
        if want in self.bridge.devices:
            return want
        objs = self.bridge.managed_objects()
        for p, ifaces in objs.items():
            if "org.bluez.Device1" in ifaces and str(p).startswith(self.path + "/"):
                if str(ifaces["org.bluez.Device1"].get("Address", "")).upper() == address.strip().upper():
                    return str(p)
        return None

    @dbus.service.signal("org.bluez.Adapter", signature="sv")
    def PropertyChanged(self, name, value): pass

    @dbus.service.signal("org.bluez.Adapter", signature="sa{sv}")
    def DeviceFound(self, address, props): pass

    @dbus.service.signal("org.bluez.Adapter", signature="s")
    def DeviceDisappeared(self, address): pass

    @dbus.service.signal("org.bluez.Adapter", signature="o")
    def DeviceCreated(self, path): pass

    @dbus.service.signal("org.bluez.Adapter", signature="o")
    def DeviceRemoved(self, path): pass

    @dbus.service.method("org.bluez.Adapter", in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        p = dict(self._props_iface().GetAll("org.bluez.Adapter1"))
        devs = [dbus.ObjectPath(dp) for dp in sorted(self.bridge.devices) if dp.startswith(self.path + "/")]
        return dbus.Dictionary({
            "Address": dbus.String(str(p.get("Address", ""))),
            "Name": dbus.String(str(p.get("Alias", p.get("Name", "")))),
            "Class": dbus.UInt32(int(p.get("Class", 0))),
            "Powered": dbus.Boolean(bool(p.get("Powered", False))),
            "Discoverable": dbus.Boolean(bool(p.get("Discoverable", False))),
            "Pairable": dbus.Boolean(bool(p.get("Pairable", True))),
            "PairableTimeout": dbus.UInt32(int(p.get("PairableTimeout", 0))),
            "DiscoverableTimeout": dbus.UInt32(int(p.get("DiscoverableTimeout", 180))),
            "Discovering": dbus.Boolean(bool(p.get("Discovering", False))),
            "Devices": dbus.Array(devs, signature="o"),
            "UUIDs": dbus.Array([str(u) for u in p.get("UUIDs", [])], signature="s"),
        }, signature="sv")

    @dbus.service.method("org.bluez.Adapter", in_signature="sv", out_signature="")
    def SetProperty(self, name: str, value: Any):
        sn = str(name)
        if sn == "Name":
            self._props_iface().Set("org.bluez.Adapter1", "Alias", dbus.String(str(value), variant_level=1))
        elif sn in ("Powered", "Discoverable", "Pairable"):
            self._props_iface().Set("org.bluez.Adapter1", sn, dbus.Boolean(bool(value), variant_level=1))
        elif sn in ("DiscoverableTimeout", "PairableTimeout"):
            self._props_iface().Set("org.bluez.Adapter1", sn, dbus.UInt32(int(value), variant_level=1))

    @dbus.service.method("org.bluez.Adapter", in_signature="", out_signature="")
    def StartDiscovery(self):
        self._ad_iface().StartDiscovery()

    @dbus.service.method("org.bluez.Adapter", in_signature="", out_signature="")
    def StopDiscovery(self):
        self._ad_iface().StopDiscovery()

    @dbus.service.method("org.bluez.Adapter", in_signature="", out_signature="ao")
    def ListDevices(self):
        return dbus.Array([dbus.ObjectPath(dp) for dp in sorted(self.bridge.devices) if dp.startswith(self.path + "/")], signature="o")

    @dbus.service.method("org.bluez.Adapter", in_signature="s", out_signature="o")
    def FindDevice(self, address: str):
        dp = self._find_dev_path(str(address))
        if not dp:
            raise dbus.exceptions.DBusException("Device does not exist", name="org.bluez.Error.DoesNotExist")
        self.bridge.ensure_device(dp)
        return dbus.ObjectPath(dp)

    @dbus.service.method("org.bluez.Adapter", in_signature="s", out_signature="o")
    def CreateDevice(self, address: str):
        return self.FindDevice(address)

    @dbus.service.method("org.bluez.Adapter", in_signature="sos", out_signature="o")
    def CreatePairedDevice(self, address: str, _agent: str, _cap: str):
        dp = self._find_dev_path(str(address))
        if not dp:
            raise dbus.exceptions.DBusException("Device does not exist", name="org.bluez.Error.DoesNotExist")
        self.bridge.ensure_device(dp)
        try:
            dev = dbus.Interface(self.bridge.h_sys.get_object("org.bluez", dp), "org.bluez.Device1")
            dev.Pair()
        except Exception as e:
            raise dbus.exceptions.DBusException(str(e), name="org.bluez.Error.AuthenticationFailed")
        return dbus.ObjectPath(dp)

    @dbus.service.method("org.bluez.Adapter", in_signature="s", out_signature="")
    def CancelDeviceCreation(self, address: str):
        dp = self._find_dev_path(str(address))
        if dp:
            try:
                dbus.Interface(self.bridge.h_sys.get_object("org.bluez", dp), "org.bluez.Device1").CancelPairing()
            except Exception:
                pass

    @dbus.service.method("org.bluez.Adapter", in_signature="o", out_signature="")
    def RemoveDevice(self, path: str):
        self._ad_iface().RemoveDevice(dbus.ObjectPath(str(path)))

    @dbus.service.method("org.bluez.Adapter", in_signature="os", out_signature="")
    def RegisterAgent(self, _agent: str, _cap: str):
        pass

    @dbus.service.method("org.bluez.Adapter", in_signature="o", out_signature="")
    def UnregisterAgent(self, _agent: str):
        pass

    @dbus.service.method("org.bluez.Adapter", in_signature="", out_signature="")
    def RequestSession(self):
        pass

    @dbus.service.method("org.bluez.Adapter", in_signature="", out_signature="")
    def ReleaseSession(self):
        pass


class BluezBridge(dbus.service.Object):
    def __init__(self, h_sys: dbus.bus.BusConnection, g_sys: dbus.bus.BusConnection, state: StateStore) -> None:
        self.h_sys = h_sys
        self.g_sys = g_sys
        self.state = state
        self.om = dbus.Interface(h_sys.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        self.adapters: dict[str, Bluez4Adapter] = {}
        self.devices: dict[str, Bluez4Device] = {}
        self.bus_name = dbus.service.BusName("org.bluez", bus=g_sys)
        super().__init__(conn=g_sys, object_path="/")
        self._sync_all()
        h_sys.add_signal_receiver(self._on_added, dbus_interface="org.freedesktop.DBus.ObjectManager", signal_name="InterfacesAdded", bus_name="org.bluez")
        h_sys.add_signal_receiver(self._on_removed, dbus_interface="org.freedesktop.DBus.ObjectManager", signal_name="InterfacesRemoved", bus_name="org.bluez")
        h_sys.add_signal_receiver(self._on_props, dbus_interface="org.freedesktop.DBus.Properties", signal_name="PropertiesChanged", bus_name="org.bluez", path_keyword="path")
        log(f"BlueZ 5->4 bridge ready (adapters={len(self.adapters)}, devices={len(self.devices)})")

    def managed_objects(self) -> dict[str, Any]:
        try:
            return dict(self.om.GetManagedObjects())
        except Exception:
            return {}

    def ensure_device(self, path: str) -> Bluez4Device:
        if path not in self.devices:
            ad = path.rsplit("/", 1)[0]
            self.devices[path] = Bluez4Device(self.h_sys, self.g_sys, path, ad)
        return self.devices[path]

    def _sync_all(self) -> None:
        objs = self.managed_objects()
        for p, ifaces in objs.items():
            sp = str(p)
            if "org.bluez.Adapter1" in ifaces and sp not in self.adapters:
                self.adapters[sp] = Bluez4Adapter(self, sp)
        for p, ifaces in objs.items():
            sp = str(p)
            if "org.bluez.Device1" in ifaces and sp.rsplit("/", 1)[0] in self.adapters:
                self.ensure_device(sp)
        self._update_context(objs)

    def _update_context(self, objs: dict[str, Any] | None = None) -> None:
        if objs is None:
            objs = self.managed_objects()
        en = vis = conn = False
        for ifaces in objs.values():
            if "org.bluez.Adapter1" in ifaces:
                ap = ifaces["org.bluez.Adapter1"]
                if bool(ap.get("Powered", False)):
                    en = True
                if bool(ap.get("Discoverable", False)):
                    vis = True
            if "org.bluez.Device1" in ifaces:
                if bool(ifaces["org.bluez.Device1"].get("Connected", False)):
                    conn = True
        self.state.set(bt_enabled="1" if en else "0", bt_visible="1" if vis else "0", bt_connected="1" if conn else "0")

    def _on_added(self, path: str, ifaces: dict[str, Any]) -> None:
        sp = str(path)
        if "org.bluez.Adapter1" in ifaces and sp not in self.adapters:
            self.adapters[sp] = Bluez4Adapter(self, sp)
            self.AdapterAdded(dbus.ObjectPath(sp))
        if "org.bluez.Device1" in ifaces:
            adp = sp.rsplit("/", 1)[0]
            if adp in self.adapters:
                dp = dict(ifaces["org.bluez.Device1"])
                bz4 = _bz5_dev_to_bz4(dp, adp)
                addr = str(dp.get("Address", ""))
                self.adapters[adp].DeviceFound(dbus.String(addr), bz4)
                if sp not in self.devices:
                    self.ensure_device(sp)
                    self.adapters[adp].DeviceCreated(dbus.ObjectPath(sp))
        self._update_context()

    def _on_removed(self, path: str, ifaces: list[str]) -> None:
        sp = str(path)
        if "org.bluez.Device1" in ifaces and sp in self.devices:
            adp = sp.rsplit("/", 1)[0]
            self.devices.pop(sp).remove_from_connection()
            if adp in self.adapters:
                self.adapters[adp].DeviceRemoved(dbus.ObjectPath(sp))
        if "org.bluez.Adapter1" in ifaces and sp in self.adapters:
            self.adapters.pop(sp).remove_from_connection()
            self.AdapterRemoved(dbus.ObjectPath(sp))
        self._update_context()

    def _on_props(self, iface: str, changed: dict[str, Any], _inv: list[str], path: str = "") -> None:
        if iface == "org.bluez.Adapter1" and path in self.adapters:
            ad = self.adapters[path]
            for k, v in changed.items():
                sk = "Name" if k == "Alias" else str(k)
                ad.PropertyChanged(dbus.String(sk), v)
            if any(k in changed for k in ("Powered", "Discoverable")):
                self._update_context()
        elif iface == "org.bluez.Device1" and path in self.devices:
            dev = self.devices[path]
            for k, v in changed.items():
                dev.PropertyChanged(dbus.String(str(k)), v)
            if "Connected" in changed:
                self._update_context()

    @dbus.service.signal("org.bluez.Manager", signature="o")
    def AdapterAdded(self, path): pass

    @dbus.service.signal("org.bluez.Manager", signature="o")
    def AdapterRemoved(self, path): pass

    @dbus.service.method("org.bluez.Manager", in_signature="", out_signature="o")
    def DefaultAdapter(self):
        if not self.adapters:
            raise dbus.exceptions.DBusException("No adapter", name="org.bluez.Error.NoSuchAdapter")
        return dbus.ObjectPath(sorted(self.adapters)[0])

    @dbus.service.method("org.bluez.Manager", in_signature="", out_signature="ao")
    def ListAdapters(self):
        return dbus.Array([dbus.ObjectPath(p) for p in sorted(self.adapters)], signature="o")

    @dbus.service.method("org.bluez.Manager", in_signature="s", out_signature="o")
    def FindAdapter(self, pattern: str):
        for p in sorted(self.adapters):
            if pattern in p:
                return dbus.ObjectPath(p)
        return self.DefaultAdapter()

    @dbus.service.method("org.bluez.Manager", in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        return dbus.Dictionary({"Adapters": self.ListAdapters()}, signature="sv")


# ---------------------------------------------------------------------------
# 5. NFC (org.sailfishos.nfc.{daemon,settings} -> com.nokia.nfc)
# ---------------------------------------------------------------------------

class NfcTargetProxy(dbus.service.Object):
    def __init__(self, h_sys: dbus.bus.BusConnection, g_sys: dbus.bus.BusConnection, path: str, host_tag: str) -> None:
        self.h_sys = h_sys
        self.host_tag = host_tag
        super().__init__(conn=g_sys, object_path=path)

    @dbus.service.method("com.nokia.nfc.Target", in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        uid = b""
        try:
            ti = dbus.Interface(self.h_sys.get_object("org.sailfishos.nfc.daemon", self.host_tag), "org.sailfishos.nfc.Tag")
            # GetAll returns (ver, present, tech, protocol, type, interfaces, nfcid1, ...)
            allv = ti.GetAll()
            if len(allv) > 6:
                uid = bytes(allv[6])
        except Exception:
            pass
        return dbus.Dictionary({
            "Type": dbus.String("tag"),
            "UID": dbus.ByteArray(uid),
        }, signature="sv")

    @dbus.service.method("com.nokia.nfc.Tag", in_signature="", out_signature="ay")
    def ReadNDEFData(self):
        try:
            ti = dbus.Interface(self.h_sys.get_object("org.sailfishos.nfc.daemon", self.host_tag), "org.sailfishos.nfc.Tag")
            recs = list(ti.GetNdefRecords())
            if recs:
                ri = dbus.Interface(self.h_sys.get_object("org.sailfishos.nfc.daemon", str(recs[0])), "org.sailfishos.nfc.NDEFRecord")
                return dbus.ByteArray(bytes(ri.GetRawData()))
        except Exception:
            pass
        return dbus.ByteArray(b"")


class NfcAdapterProxy(dbus.service.Object):
    def __init__(self, bridge: "NfcBridge", path: str) -> None:
        self.bridge = bridge
        self.path = path
        self.targets: dict[str, NfcTargetProxy] = {}
        self.h_ad = dbus.Interface(bridge.h_sys.get_object("org.sailfishos.nfc.daemon", path), "org.sailfishos.nfc.Adapter")
        super().__init__(conn=bridge.g_sys, object_path=path)
        bridge.h_sys.add_signal_receiver(self._on_en, dbus_interface="org.sailfishos.nfc.Adapter", signal_name="EnabledChanged", bus_name="org.sailfishos.nfc.daemon", path=path)
        bridge.h_sys.add_signal_receiver(self._on_pow, dbus_interface="org.sailfishos.nfc.Adapter", signal_name="PoweredChanged", bus_name="org.sailfishos.nfc.daemon", path=path)
        bridge.h_sys.add_signal_receiver(self._on_tags, dbus_interface="org.sailfishos.nfc.Adapter", signal_name="TagsChanged", bus_name="org.sailfishos.nfc.daemon", path=path)

    def _is_enabled(self) -> bool:
        try:
            return bool(self.h_ad.GetEnabled())
        except Exception:
            return False

    def _on_en(self, enabled: bool) -> None:
        st = "on" if enabled else "off"
        self.PropertyChanged(dbus.String("Powered"), dbus.Boolean(bool(enabled), variant_level=1))
        self.PropertyChanged(dbus.String("State"), dbus.String(st, variant_level=1))

    def _on_pow(self, powered: bool) -> None:
        self._on_en(bool(powered))

    def _on_tags(self, tags: list[str]) -> None:
        cur = {str(t) for t in tags}
        for old in list(self.targets):
            if old not in cur:
                obj = self.targets.pop(old)
                obj.remove_from_connection()
                self.TargetLost(dbus.ObjectPath(old))
        for t in sorted(cur):
            if t not in self.targets:
                self.targets[t] = NfcTargetProxy(self.bridge.h_sys, self.bridge.g_sys, t, t)
                self.TargetDetected(dbus.ObjectPath(t))

    @dbus.service.signal("com.nokia.nfc.Adapter", signature="sv")
    def PropertyChanged(self, name, value): pass

    @dbus.service.signal("com.nokia.nfc.Adapter", signature="o")
    def TargetDetected(self, path): pass

    @dbus.service.signal("com.nokia.nfc.Adapter", signature="o")
    def TargetLost(self, path): pass

    @dbus.service.method("com.nokia.nfc.Adapter", in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        en = self._is_enabled()
        return dbus.Dictionary({
            "Powered": dbus.Boolean(en),
            "State": dbus.String("on" if en else "off"),
            "Mode": dbus.String("on" if en else "off"),
            "Targets": dbus.Array([dbus.ObjectPath(p) for p in sorted(self.targets)], signature="o"),
        }, signature="sv")

    @dbus.service.method("com.nokia.nfc.Adapter", in_signature="sv", out_signature="")
    def SetProperty(self, name: str, value: Any):
        sn = str(name)
        if sn == "Powered":
            self.bridge.h_set.SetEnabled(dbus.Boolean(bool(value)))
        elif sn in ("State", "Mode"):
            self.bridge.h_set.SetEnabled(dbus.Boolean(str(value).lower() not in ("off", "0", "false", "disabled")))

    @dbus.service.method("com.nokia.nfc.Adapter", in_signature="o", out_signature="")
    def RegisterUIAgent(self, _p): pass

    @dbus.service.method("com.nokia.nfc.Adapter", in_signature="o", out_signature="")
    def UnregisterUIAgent(self, _p): pass

    @dbus.service.method("com.nokia.nfc.Adapter", in_signature="oss", out_signature="")
    def RegisterNDEFHandler(self, _p, _tnf, _typ): pass

    @dbus.service.method("com.nokia.nfc.Adapter", in_signature="oss", out_signature="")
    def UnregisterNDEFHandler(self, _p, _tnf, _typ): pass


class NfcBridge(dbus.service.Object):
    def __init__(self, h_sys: dbus.bus.BusConnection, g_sys: dbus.bus.BusConnection) -> None:
        self.h_sys = h_sys
        self.g_sys = g_sys
        self.h_daemon = dbus.Interface(h_sys.get_object("org.sailfishos.nfc.daemon", "/"), "org.sailfishos.nfc.Daemon")
        self.h_set = dbus.Interface(h_sys.get_object("org.sailfishos.nfc.settings", "/"), "org.sailfishos.nfc.Settings")
        self.adapters: dict[str, NfcAdapterProxy] = {}
        self.bus_name = dbus.service.BusName("com.nokia.nfc", bus=g_sys)
        super().__init__(conn=g_sys, object_path="/")
        _ver, paths = self.h_daemon.GetAll()
        for p in paths:
            sp = str(p)
            self.adapters[sp] = NfcAdapterProxy(self, sp)
        log(f"NFC bridge ready (adapters={list(self.adapters)})")

    @dbus.service.method("com.nokia.nfc.Manager", in_signature="", out_signature="ao")
    def ListAdapters(self):
        return dbus.Array([dbus.ObjectPath(p) for p in sorted(self.adapters)], signature="o")

    @dbus.service.method("com.nokia.nfc.Manager", in_signature="", out_signature="o")
    def DefaultAdapter(self):
        if not self.adapters:
            raise dbus.exceptions.DBusException("No NFC adapter", name="com.nokia.nfc.Error.NotFound")
        return dbus.ObjectPath(sorted(self.adapters)[0])

    @dbus.service.method("com.nokia.nfc.Manager", in_signature="s", out_signature="o")
    def FindAdapter(self, pattern: str):
        for p in sorted(self.adapters):
            if pattern in p:
                return dbus.ObjectPath(p)
        return self.DefaultAdapter()

    @dbus.service.method("com.nokia.nfc.Manager", in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        return dbus.Dictionary({"Adapters": self.ListAdapters()}, signature="sv")


# ---------------------------------------------------------------------------
# 6. GPS / Location (Geoclue Master -> com.nokia.positioningd.client)
# ---------------------------------------------------------------------------

class LocationBridge(dbus.service.Object):
    def __init__(self, h_sess: dbus.bus.BusConnection, g_sess: dbus.bus.BusConnection, state: StateStore) -> None:
        self.h_sess = h_sess
        self.g_sess = g_sess
        self.state = state
        self.next_id = 1
        # cid -> (service, path, active, min_interval_ms)
        self.clients: dict[int, list[Any]] = {}
        self.gc_path: str | None = None
        self.gc_match: Any = None
        self.last_pos_bytes = b""
        self.suspended = False
        self.bus_name = dbus.service.BusName("com.nokia.positioningd.client", bus=g_sess)
        super().__init__(conn=g_sess, object_path="/com/nokia/positioningd/client")
        g_sess.add_signal_receiver(self._on_name_owner, dbus_interface="org.freedesktop.DBus", signal_name="NameOwnerChanged")
        log("Location bridge ready (lazy Geoclue Master)")

    def _on_name_owner(self, name: str, _old: str, new: str) -> None:
        if new:
            return
        sn = str(name)
        dead = [cid for cid, c in self.clients.items() if c[0] == sn]
        for cid in dead:
            self.clients.pop(cid, None)
        if dead:
            self._sync_geoclue()

    def _any_active(self) -> bool:
        return (not self.suspended) and any(c[2] for c in self.clients.values())

    def _sync_geoclue(self) -> None:
        want = self._any_active()
        if want and not self.gc_path:
            try:
                master = dbus.Interface(
                    self.h_sess.get_object("org.freedesktop.Geoclue.Master", "/org/freedesktop/Geoclue/Master"),
                    "org.freedesktop.Geoclue.Master",
                )
                cp = str(master.Create())
                mc = dbus.Interface(self.h_sess.get_object("org.freedesktop.Geoclue.Master", cp), "org.freedesktop.Geoclue.MasterClient")
                # accuracy=0 (none/any), time=0, require_updates=False, resources=(1<<10)-1 (ALL)
                mc.SetRequirements(dbus.Int32(0), dbus.Int32(0), dbus.Boolean(False), dbus.Int32(1023))
                mc.PositionStart()
                self.gc_path = cp
                self.gc_match = self.h_sess.add_signal_receiver(
                    self._on_pos,
                    dbus_interface="org.freedesktop.Geoclue.Position",
                    signal_name="PositionChanged",
                    bus_name="org.freedesktop.Geoclue.Master",
                    path=cp,
                )
                self.state.set(loc_state="searching")
                log(f"Geoclue started ({cp})")
                try:
                    pos_i = dbus.Interface(self.h_sess.get_object("org.freedesktop.Geoclue.Master", cp), "org.freedesktop.Geoclue.Position")
                    fields, ts, lat, lon, alt, acc = pos_i.GetPosition()
                    self._on_pos(fields, ts, lat, lon, alt, acc)
                except Exception:
                    pass
            except Exception as e:
                log(f"Geoclue start failed: {e}")
        elif not want and self.gc_path:
            self._stop_geoclue()

    def _stop_geoclue(self) -> None:
        if not self.gc_path:
            return
        cp = self.gc_path
        self.gc_path = None
        if self.gc_match is not None:
            try:
                self.gc_match.remove()
            except Exception:
                pass
            self.gc_match = None
        try:
            mc = dbus.Interface(self.h_sess.get_object("org.freedesktop.Geoclue.Master", cp), "org.freedesktop.Geoclue.MasterClient")
            mc.PositionStop()
        except Exception:
            pass
        self.state.set(loc_state="off")
        log("Geoclue stopped")

    def _on_pos(self, fields: int, ts: int, lat: float, lon: float, alt: float, acc: Any) -> None:
        f = int(fields)
        if (f & 3) != 3:  # GEOCLUE_POSITION_FIELDS_LATITUDE | LONGITUDE
            return
        alt_v = float(alt) if (f & 4) else None
        attrs: dict[int, float] = {}
        try:
            if len(acc) >= 3:
                if float(acc[1]) > 0:
                    attrs[4] = float(acc[1])  # HorizontalAccuracy
                if float(acc[2]) > 0:
                    attrs[5] = float(acc[2])  # VerticalAccuracy
        except Exception:
            pass
        blob = serialize_qgeopositioninfo(float(ts) if ts else time.time(), float(lat), float(lon), alt_v, attrs)
        if not blob:
            return
        self.last_pos_bytes = blob
        self.state.set(loc_state="on", loc_lat=f"{float(lat):.6f}", loc_lon=f"{float(lon):.6f}")
        self._broadcast(blob)

    def _broadcast(self, blob: bytes) -> None:
        for cid, (svc, path, active, _iv) in list(self.clients.items()):
            if not active:
                continue
            try:
                msg = dbus.lowlevel.MethodCallMessage(svc, path, "com.nokia.qlocation.updates", "positionUpdate")
                msg.set_no_reply(True)
                msg.append(dbus.ByteArray(blob), signature="ay")
                self.g_sess.send_message(msg)
            except Exception:
                self.clients.pop(cid, None)

    @dbus.service.method("com.nokia.positioningd.client", in_signature="ss", out_signature="iuu")
    def registerListener(self, service: str, path: str):
        cid = self.next_id
        self.next_id += 1
        self.clients[cid] = [str(service), str(path), False, 1000]
        dlog(f"location registerListener cid={cid} {service} {path}")
        return (dbus.Int32(cid), dbus.UInt32(3), dbus.UInt32(1000))

    @dbus.service.method("com.nokia.positioningd.client", in_signature="iiii", out_signature="")
    def configSession(self, cid: int, command: int, _method: int, interval: int):
        c = self.clients.get(int(cid))
        if not c:
            return
        cmd = int(command)
        if cmd & 1:
            c[2] = True
            if self.last_pos_bytes:
                self._broadcast(self.last_pos_bytes)
        if cmd & 2:
            c[2] = False
        if cmd & 8 and int(interval) > 0:
            c[3] = int(interval)
        self._sync_geoclue()

    @dbus.service.method("com.nokia.positioningd.client", in_signature="b", out_signature="ay")
    def latestPosition(self, _sat_only: bool):
        return dbus.ByteArray(self.last_pos_bytes)

    def suspend(self) -> None:
        self.suspended = True
        self._stop_geoclue()

    def resume(self) -> None:
        self.suspended = False
        self._sync_geoclue()

    def close(self) -> None:
        self._stop_geoclue()


# ---------------------------------------------------------------------------
# 7. Cellular / Telephony / SMS (oFono /ril_0 -> com.nokia.csd.*)
# ---------------------------------------------------------------------------

_OFONO_REG_MAP = {
    "registered": ("home", "full-service", 0),
    "roaming": ("roam", "full-service", 1),
    "searching": ("searching", "no-coverage", 2),
    "denied": ("forbidden", "limited-service", 3),
    "unregistered": ("offline", "no-coverage", 4),
    "unknown": ("offline", "no-coverage", 4),
}
_OFONO_TECH_MAP = {
    "gsm": ("gsm", "gprs"),
    "edge": ("gsm", "edge"),
    "umts": ("umts", "umts"),
    "hspa": ("umts", "hspa"),
    "lte": ("umts", "hspa"),  # Harmattan sysuid displays 3.5G/H cleanly for unknown LTE token
}
_OFONO_CALL_STATE_MAP = {
    "active": 4,
    "held": 5,
    "dialing": 1,
    "alerting": 2,
    "incoming": 3,
    "waiting": 3,
    "disconnected": 7,
}


class CsdCallInstance(dbus.service.Object):
    def __init__(self, bridge: "CellularBridge", guest_path: str, ofono_path: str, props: dict[str, Any]) -> None:
        self.bridge = bridge
        self.ofono_path = ofono_path
        self.props = props
        super().__init__(conn=bridge.g_sys, object_path=guest_path)

    def _vc(self):
        return dbus.Interface(self.bridge.h_sys.get_object("org.ofono", self.ofono_path), "org.ofono.VoiceCall")

    @dbus.service.signal("com.nokia.csd.Call.Instance", signature="uuu")
    def CallStatus(self, status, cause_type, cause): pass

    @dbus.service.signal("com.nokia.csd.Call.Instance", signature="")
    def Terminated(self): pass

    @dbus.service.method("com.nokia.csd.Call.Instance", in_signature="", out_signature="")
    def Answer(self):
        self._vc().Answer()

    @dbus.service.method("com.nokia.csd.Call.Instance", in_signature="", out_signature="")
    def Release(self):
        self._vc().Hangup()

    @dbus.service.method("com.nokia.csd.Call.Instance", in_signature="b", out_signature="")
    def Hold(self, _hold: bool):
        pass

    @dbus.service.method("com.nokia.csd.Call.Instance", in_signature="", out_signature="a{sv}")
    def GetProperties(self):
        st = str(self.props.get("State", "disconnected"))
        return dbus.Dictionary({
            "LineIdentification": dbus.String(str(self.props.get("LineIdentification", ""))),
            "State": dbus.String(st),
            "Multiparty": dbus.Boolean(bool(self.props.get("Multiparty", False))),
        }, signature="sv")


class CsdCallProxy(dbus.service.Object):
    def __init__(self, bridge: "CellularBridge") -> None:
        self.bridge = bridge
        super().__init__(conn=bridge.g_sys, object_path="/com/nokia/csd/call")

    @dbus.service.signal("com.nokia.csd.Call", signature="os")
    def Coming(self, path, number): pass

    @dbus.service.signal("com.nokia.csd.Call", signature="os")
    def Created(self, path, number): pass

    @dbus.service.method("com.nokia.csd.Call", in_signature="", out_signature="ao")
    def GetCallInstances(self):
        return dbus.Array([dbus.ObjectPath(gp) for gp in self.bridge.calls_by_guest], signature="o")

    @dbus.service.method("com.nokia.csd.Call", in_signature="su", out_signature="o")
    def CreateWith(self, number: str, _clir: int):
        vcm = dbus.Interface(self.bridge.h_sys.get_object("org.ofono", self.bridge.modem), "org.ofono.VoiceCallManager")
        op = str(vcm.Dial(dbus.String(str(number)), dbus.String("")))
        gp = self.bridge.register_call(op, {"LineIdentification": str(number), "State": "dialing"})
        return dbus.ObjectPath(gp)

    @dbus.service.method("com.nokia.csd.Call", in_signature="s", out_signature="")
    def SendDTMF(self, tones: str):
        vcm = dbus.Interface(self.bridge.h_sys.get_object("org.ofono", self.bridge.modem), "org.ofono.VoiceCallManager")
        vcm.SendTones(dbus.String(str(tones)))


class CsdSimProxy(dbus.service.Object):
    def __init__(self, bridge: "CellularBridge") -> None:
        self.bridge = bridge
        super().__init__(conn=bridge.g_sys, object_path="/com/nokia/csd/sim")

    @dbus.service.method("com.nokia.csd.SIM.Identity", in_signature="", out_signature="s")
    def GetIMSI(self):
        return dbus.String(str(self.bridge.sim_props.get("SubscriberIdentity", "")))

    @dbus.service.method("com.nokia.csd.SIM", in_signature="", out_signature="s")
    def GetSPN(self):
        return dbus.String(str(self.bridge.sim_props.get("ServiceProviderName", "")))

    @dbus.service.method("com.nokia.csd.SIM", in_signature="", out_signature="b")
    def GetPresent(self):
        return dbus.Boolean(bool(self.bridge.sim_props.get("Present", False)))


class CsdSmsProxy(dbus.service.Object):
    def __init__(self, bridge: "CellularBridge") -> None:
        self.bridge = bridge
        super().__init__(conn=bridge.g_sys, object_path="/com/nokia/csd/sms")

    @dbus.service.signal("com.nokia.csd.SMS", signature="ayss")
    def IncomingSegment(self, pdu, smsc, msg_id): pass

    @dbus.service.method("com.nokia.csd.SMS", in_signature="", out_signature="s")
    def GetServiceCentreAddress(self):
        try:
            mm = dbus.Interface(self.bridge.h_sys.get_object("org.ofono", self.bridge.modem), "org.ofono.MessageManager")
            return dbus.String(str(mm.GetProperties().get("ServiceCenterAddress", "")))
        except Exception:
            return dbus.String("")

    @dbus.service.method("com.nokia.csd.SMS", in_signature="say", out_signature="s")
    def Send(self, _smsc: str, pdu: Any):
        dest, text = decode_sms_submit_pdu(bytes(pdu))
        if not dest:
            raise dbus.exceptions.DBusException("Empty destination", name="com.nokia.csd.SMS.Error.InvalidArgument")
        mm = dbus.Interface(self.bridge.h_sys.get_object("org.ofono", self.bridge.modem), "org.ofono.MessageManager")
        op = str(mm.SendMessage(dbus.String(dest), dbus.String(text)))
        return dbus.String(op)


class CsdNetProxy(dbus.service.Object):
    def __init__(self, bridge: "CellularBridge") -> None:
        self.bridge = bridge
        super().__init__(conn=bridge.g_sys, object_path="/com/nokia/csd/csnet")

    @dbus.service.signal("com.nokia.csd.CSNet.SignalBars", signature="uu")
    def SignalBarsChanged(self, bars, strength): pass

    @dbus.service.signal("com.nokia.csd.CSNet.NetworkRegistration", signature="uuusss")
    def RegistrationChanged(self, status, lac, ci, mnc, mcc, name): pass

    @dbus.service.method("com.nokia.csd.CSNet.SignalBars", in_signature="", out_signature="uu")
    def GetSignalBars(self):
        s = int(self.bridge.net_props.get("Strength", 0))
        b = min(5, max(0, (s * 5 + 50) // 100)) if s > 0 else 0
        return (dbus.UInt32(b), dbus.UInt32(s))

    @dbus.service.method("com.nokia.csd.CSNet.NetworkRegistration", in_signature="", out_signature="uuusss")
    def GetRegistrationStatus(self):
        p = self.bridge.net_props
        st_str = str(p.get("Status", "unknown"))
        code = _OFONO_REG_MAP.get(st_str, ("offline", "no-coverage", 4))[2]
        return (
            dbus.UInt32(code),
            dbus.UInt32(int(p.get("LocationAreaCode", 0))),
            dbus.UInt32(int(p.get("CellId", 0))),
            dbus.String(str(p.get("MobileNetworkCode", ""))),
            dbus.String(str(p.get("MobileCountryCode", ""))),
            dbus.String(str(p.get("Name", "") or self.bridge.sim_props.get("ServiceProviderName", ""))),
        )

    @dbus.service.method("com.nokia.csd.CSNet.NetworkOperator", in_signature="", out_signature="s")
    def GetOperatorName(self):
        return dbus.String(str(self.bridge.net_props.get("Name", "") or self.bridge.sim_props.get("ServiceProviderName", "")))


class CellularBridge:
    def __init__(self, h_sys: dbus.bus.BusConnection, g_sys: dbus.bus.BusConnection, state: StateStore) -> None:
        self.h_sys = h_sys
        self.g_sys = g_sys
        self.state = state
        mgr = dbus.Interface(h_sys.get_object("org.ofono", "/"), "org.ofono.Manager")
        modems = list(mgr.GetModems())
        if not modems:
            raise RuntimeError("No oFono modems")
        # On dual-SIM devices prefer an online/powered modem with a SIM present.
        def _modem_rank(item) -> tuple[int, int, int]:
            mp, mprops = item
            online = 1 if mprops.get("Online") else 0
            powered = 1 if mprops.get("Powered") else 0
            sim_ok = 0
            try:
                sp = dbus.Interface(h_sys.get_object("org.ofono", str(mp)), "org.ofono.SimManager").GetProperties()
                sim_ok = 1 if sp.get("Present") else 0
            except Exception:
                pass
            return (sim_ok, online, powered)
        modems.sort(key=_modem_rank, reverse=True)
        self.modem = str(modems[0][0])
        self.sim_props: dict[str, Any] = {}
        self.net_props: dict[str, Any] = {}
        self.conn_props: dict[str, Any] = {}
        self.calls_by_ofono: dict[str, str] = {}
        self.calls_by_guest: dict[str, CsdCallInstance] = {}
        self.next_call_id = 1
        self._refresh_props()

        self.bn_csnet = dbus.service.BusName("com.nokia.csd.CSNet", bus=g_sys)
        self.bn_sim = dbus.service.BusName("com.nokia.csd.SIM", bus=g_sys)
        self.bn_call = dbus.service.BusName("com.nokia.csd.Call", bus=g_sys)
        self.bn_sms = dbus.service.BusName("com.nokia.csd.SMS", bus=g_sys)
        self.net_proxy = CsdNetProxy(self)
        self.sim_proxy = CsdSimProxy(self)
        self.call_proxy = CsdCallProxy(self)
        self.sms_proxy = CsdSmsProxy(self)

        h_sys.add_signal_receiver(self._on_net_prop, dbus_interface="org.ofono.NetworkRegistration", signal_name="PropertyChanged", bus_name="org.ofono", path=self.modem)
        h_sys.add_signal_receiver(self._on_sim_prop, dbus_interface="org.ofono.SimManager", signal_name="PropertyChanged", bus_name="org.ofono", path=self.modem)
        h_sys.add_signal_receiver(self._on_conn_prop, dbus_interface="org.ofono.ConnectionManager", signal_name="PropertyChanged", bus_name="org.ofono", path=self.modem)
        h_sys.add_signal_receiver(self._on_call_added, dbus_interface="org.ofono.VoiceCallManager", signal_name="CallAdded", bus_name="org.ofono", path=self.modem)
        h_sys.add_signal_receiver(self._on_call_removed, dbus_interface="org.ofono.VoiceCallManager", signal_name="CallRemoved", bus_name="org.ofono", path=self.modem)
        h_sys.add_signal_receiver(self._on_sms_in, dbus_interface="org.ofono.MessageManager", signal_name="IncomingMessage", bus_name="org.ofono", path=self.modem)
        h_sys.add_signal_receiver(self._on_vc_prop, dbus_interface="org.ofono.VoiceCall", signal_name="PropertyChanged", bus_name="org.ofono", path_keyword="path")
        self._push_state()
        log(f"Cellular/oFono bridge ready (modem={self.modem}, sim={bool(self.sim_props.get('Present'))}, reg={self.net_props.get('Status', 'unknown')})")

    def _refresh_props(self) -> None:
        for iface, attr in (
            ("org.ofono.SimManager", "sim_props"),
            ("org.ofono.NetworkRegistration", "net_props"),
            ("org.ofono.ConnectionManager", "conn_props"),
        ):
            try:
                obj = dbus.Interface(self.h_sys.get_object("org.ofono", self.modem), iface)
                setattr(self, attr, dict(obj.GetProperties()))
            except Exception:
                pass

    def _push_state(self) -> None:
        present = bool(self.sim_props.get("Present", False))
        st_str = str(self.net_props.get("Status", "unknown"))
        reg, svc, _code = _OFONO_REG_MAP.get(st_str, ("offline", "no-coverage", 4))
        if not present:
            reg, svc = "no-sim", "no-coverage"
        strength = int(self.net_props.get("Strength", 0)) if present and reg in ("home", "roam") else 0
        bars = min(5, max(1, (strength * 5 + 50) // 100)) if strength > 0 else 0
        raw_tech = str(self.net_props.get("Technology", "")).lower()
        tech, dtech = _OFONO_TECH_MAP.get(raw_tech, ("", ""))
        name = str(self.net_props.get("Name", "") or (self.sim_props.get("ServiceProviderName", "") if reg in ("home", "roam") else ""))
        attached = bool(self.conn_props.get("Attached", False))
        call_st = "inactive"
        for ci in self.calls_by_guest.values():
            cs = str(ci.props.get("State", ""))
            if cs in ("incoming", "waiting"):
                call_st = "ringing"
            elif cs in ("active", "dialing", "alerting", "held"):
                call_st = "active"
                break
        self.state.set(
            cell_reg=reg, cell_service=svc, cell_bars=bars, cell_strength=strength,
            cell_name=name, cell_tech=tech, cell_data_tech=dtech if attached else "",
            cell_packet_data="1" if attached else "0", phone_call=call_st,
        )

    def _on_net_prop(self, k: str, v: Any) -> None:
        self.net_props[str(k)] = v
        self._push_state()
        if str(k) == "Strength":
            s = int(v)
            b = min(5, max(1, (s * 5 + 50) // 100)) if s > 0 else 0
            self.net_proxy.SignalBarsChanged(dbus.UInt32(b), dbus.UInt32(s))

    def _on_sim_prop(self, k: str, v: Any) -> None:
        self.sim_props[str(k)] = v
        self._push_state()

    def _on_conn_prop(self, k: str, v: Any) -> None:
        self.conn_props[str(k)] = v
        self._push_state()

    def register_call(self, ofono_path: str, props: dict[str, Any]) -> str:
        if ofono_path in self.calls_by_ofono:
            return self.calls_by_ofono[ofono_path]
        gp = f"/com/nokia/csd/call/{self.next_call_id}"
        self.next_call_id += 1
        inst = CsdCallInstance(self, gp, ofono_path, dict(props))
        self.calls_by_ofono[ofono_path] = gp
        self.calls_by_guest[gp] = inst
        self._push_state()
        return gp

    def _on_call_added(self, path: str, props: dict[str, Any]) -> None:
        sp = str(path)
        dp = dict(props)
        gp = self.register_call(sp, dp)
        num = str(dp.get("LineIdentification", ""))
        if str(dp.get("State", "")) in ("incoming", "waiting"):
            self.call_proxy.Coming(dbus.ObjectPath(gp), dbus.String(num))
        self.call_proxy.Created(dbus.ObjectPath(gp), dbus.String(num))

    def _on_call_removed(self, path: str) -> None:
        sp = str(path)
        gp = self.calls_by_ofono.pop(sp, None)
        if gp and gp in self.calls_by_guest:
            inst = self.calls_by_guest.pop(gp)
            inst.CallStatus(dbus.UInt32(7), dbus.UInt32(0), dbus.UInt32(0))
            inst.Terminated()
            inst.remove_from_connection()
        self._push_state()

    def _on_vc_prop(self, k: str, v: Any, path: str = "") -> None:
        gp = self.calls_by_ofono.get(str(path))
        if gp and gp in self.calls_by_guest:
            inst = self.calls_by_guest[gp]
            inst.props[str(k)] = v
            if str(k) == "State":
                code = _OFONO_CALL_STATE_MAP.get(str(v), 0)
                inst.CallStatus(dbus.UInt32(code), dbus.UInt32(0), dbus.UInt32(0))
            self._push_state()

    def _on_sms_in(self, message: str, info: dict[str, Any]) -> None:
        sender = str(info.get("Sender", ""))
        ts = str(info.get("SentTime", info.get("LocalSentTime", "")))
        pdu = encode_sms_deliver_pdu(sender, str(message), ts)
        self.sms_proxy.IncomingSegment(dbus.ByteArray(pdu), dbus.String(""), dbus.String(str(int(time.time()))))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def wait_for_bus(sock_path: Path, timeout_s: float) -> dbus.bus.BusConnection | None:
    dl = time.monotonic() + timeout_s
    while time.monotonic() < dl:
        if sock_path.exists():
            try:
                return dbus.bus.BusConnection(f"unix:path={sock_path}")
            except Exception:
                pass
        time.sleep(0.1)
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--guest-sysbus", required=True)
    ap.add_argument("--guest-sessbus", required=True)
    ap.add_argument("--sensor-sock", required=True)
    ap.add_argument("--state-dir", required=True)
    args = ap.parse_args()

    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lis3_path = state_dir / "lis3_position"
    if not lis3_path.exists():
        lis3_path.write_text("(    0,    0, 1000)\n", encoding="ascii")

    xdg_rt = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    os.environ.setdefault("XDG_RUNTIME_DIR", xdg_rt)
    os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={xdg_rt}/dbus/user_bus_socket")

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    dbus.mainloop.glib.threads_init()

    h_sys = dbus.SystemBus()
    h_sess = None
    try:
        h_sess = dbus.SessionBus()
    except Exception as e:
        log(f"host session bus unavailable: {e}")

    g_sys = wait_for_bus(Path(args.guest_sysbus), 15.0)
    g_sess = wait_for_bus(Path(args.guest_sessbus), 15.0)
    if g_sys is None:
        log("guest system bus timeout")
        return 1
    # Separate BusConnection for com.nokia.nfc so both org.bluez and com.nokia.nfc can export '/'.
    g_sys_nfc = wait_for_bus(Path(args.guest_sysbus), 2.0)

    state = StateStore(state_dir / "periph.status")
    sensors: SensorBridge | None = None
    location: LocationBridge | None = None
    bridges: list[Any] = []

    def try_init(label: str, fn):
        try:
            obj = fn()
            bridges.append(obj)
            return obj
        except Exception as e:
            log(f"{label} skipped: {e}")
            return None

    sensors = try_init("SensorService", lambda: SensorBridge(h_sys, g_sys, Path(args.sensor_sock), lis3_path, state))
    try_init("MCE", lambda: MceBridge(h_sys, g_sys, state_dir, state))
    try_init("usb_moded", lambda: UsbModedBridge(h_sys, g_sys))
    try_init("BlueZ", lambda: BluezBridge(h_sys, g_sys, state))
    if g_sys_nfc is not None:
        try_init("NFC", lambda: NfcBridge(h_sys, g_sys_nfc))
    try_init("Cellular", lambda: CellularBridge(h_sys, g_sys, state))
    if h_sess is not None and g_sess is not None:
        try_init("profiled", lambda: ProfileBridge(h_sess, g_sess, state))
        location = try_init("Location", lambda: LocationBridge(h_sess, g_sess, state))
    state.flush()
    log(f"ready ({len(bridges)} subsystems active)")

    loop = GLib.MainLoop()

    def on_bus_disc():
        log("guest system bus disconnected; exiting")
        loop.quit()

    g_sys.add_signal_receiver(on_bus_disc, dbus_interface="org.freedesktop.DBus.Local", signal_name="Disconnected")

    def on_sig(signum, _frame):
        if signum == signal.SIGUSR1:
            GLib.idle_add(lambda: (sensors.suspend() if sensors else None, location.suspend() if location else None, False)[-1])
        elif signum == signal.SIGUSR2:
            GLib.idle_add(lambda: (sensors.resume() if sensors else None, location.resume() if location else None, False)[-1])
        else:
            GLib.idle_add(loop.quit)

    signal.signal(signal.SIGUSR1, on_sig)
    signal.signal(signal.SIGUSR2, on_sig)
    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)

    try:
        loop.run()
    finally:
        if location:
            location.close()
        if sensors:
            sensors.close()
        log("exited cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
