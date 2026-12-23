#!/usr/bin/env python3
"""umeego on-device configuration, compatibility diagnostics, and rootfs manager.

Supports zero-root, zero-PC import of:
  1. Official Nokia N9 PR1.3 FIASCO retail firmware (.bin, single-pass LZO -> sparse ext4 -> debugfs)
  2. Raw ext2/3/4 or MBR disk images (.ext4, .img, .raw)
  3. Rootfs tar archives (.tar, .tar.gz, .tgz, .tar.xz, .txz, .tar.bz2, .tbz2)
  4. Existing prepared rootfs directory (reference or copy)

No proprietary Nokia firmware is bundled or downloaded by umeego.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable

ProgressCb = Callable[[int, str], None]

# Pinned Nokia N9 PR1.3 retail firmware metadata (for verification badge only;
# other regional PR1.3 FIASCO .bin files with the same chunk stream also work).
PINNED_FW_NAME = "DFL61_HARMATTAN_40.2012.21-3_PR_LEGACY_001-OEM1-958_ARM.bin"
PINNED_FW_BYTES = 1_248_135_798
PINNED_FW_OFFSET = 2_813_388
PINNED_FW_PAYLOAD_BYTES = 1_198_369_408
PINNED_FW_PAYLOAD_SHA256 = "2f23138831687e7f9cc9fa89963f3fbc6012c0031d9de70b96e39e6d6939ea2f"

NOKIA_CHUNK_MAGIC = 0xB8C3B410
SPARSE_HDR_SIZE = 0x2000
MAX_IMG_BYTES = 8 * 1024**3
EST_ROOTFS_BYTES = 1_850_000_000

VALID_ROTATES = (0, 90, 180, 270)
VALID_LIS3_MAPS = (
    "x,y,z", "y,-x,z", "-x,-y,z", "-y,x,z",
    "x,-y,-z", "-x,y,-z", "y,x,-z", "-y,-x,-z",
)
VALID_FLIPS = (
    "none", "clockwise", "rotate-180", "counterclockwise",
    "horizontal-flip", "vertical-flip",
)

DEFAULT_CONFIG: dict[str, Any] = {
    "rootfs_path": "",
    "rotate": 270,
    "block_gestures": True,
    "multitouch": True,
    "compositor": True,
    "peripherals": True,
    "camera": True,
    "feedback": True,
    "auto_rotate": True,
    "im": True,
    "lis3_map": "x,y,z",
    "cam_flip_rear": "none",
    "cam_flip_front": "none",
}


class ImportCancelled(RuntimeError):
    """Raised when a user cancels an in-progress rootfs operation."""


def find_install_root() -> Path:
    env_root = os.environ.get("MEDROID_INSTALL_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    return Path(__file__).resolve().parent.parent


def default_data_dir() -> Path:
    home = Path.home()
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local/share"))
    primary = xdg_data / "umeego"
    if (primary / "rootfs/lib/ld-linux.so.3").exists():
        return primary
    for legacy in (xdg_data / "medroid", xdg_data / "harbour-medroid", home / ".local/share/medroid"):
        if (legacy / "rootfs/lib/ld-linux.so.3").exists():
            return legacy
    return primary


def runtime_dir() -> Path:
    xdg_rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    return xdg_rt / "medroid"


def config_path() -> Path:
    home = Path.home()
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    return xdg_cfg / "umeego/config.json"


def sanitize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    rp = raw.get("rootfs_path")
    if isinstance(rp, str):
        cfg["rootfs_path"] = rp.strip()
    rot = raw.get("rotate")
    if isinstance(rot, int) and rot in VALID_ROTATES:
        cfg["rotate"] = rot
    for key in (
        "block_gestures", "multitouch", "compositor", "peripherals",
        "camera", "feedback", "auto_rotate", "im",
    ):
        if isinstance(raw.get(key), bool):
            cfg[key] = raw[key]
    lm = raw.get("lis3_map")
    if isinstance(lm, str) and lm.strip():
        parts = [p.strip() for p in lm.split(",")]
        if len(parts) == 3 and all(p.lstrip("+-") in ("x", "y", "z") for p in parts):
            cfg["lis3_map"] = ",".join(parts)
    for fk in ("cam_flip_rear", "cam_flip_front"):
        fv = raw.get(fk)
        if isinstance(fv, str) and fv in VALID_FLIPS:
            cfg[fk] = fv
    return cfg


def load_config() -> dict[str, Any]:
    p = config_path()
    if not p.is_file():
        return dict(DEFAULT_CONFIG)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return sanitize_config(data)
    except (OSError, ValueError):
        return dict(DEFAULT_CONFIG)


def save_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = sanitize_config(raw)
    p = config_path()
    p.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return cfg


def resolve_rootfs(cfg: dict[str, Any] | None = None) -> Path:
    c = cfg if cfg is not None else load_config()
    rp = c.get("rootfs_path", "").strip()
    if rp:
        return Path(rp).expanduser()
    return default_data_dir() / "rootfs"


def is_valid_rootfs(path: Path) -> bool:
    try:
        return (
            path.is_dir()
            and (path / "lib/ld-linux.so.3").exists()
            and (path / "usr/bin/meegotouchhome").exists()
        )
    except OSError:
        return False


def dir_size_bytes(path: Path) -> int:
    total = 0
    seen_inodes: set[tuple[int, int]] = set()
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(st.st_mode):
                        if st.st_nlink > 1:
                            key = (st.st_dev, st.st_ino)
                            if key in seen_inodes:
                                continue
                            seen_inodes.add(key)
                        total += st.st_size
        except OSError:
            continue
    return total


def _chmod_and_retry(func, path, _exc_info) -> None:
    try:
        parent = os.path.dirname(path)
        if parent and os.path.isdir(parent):
            os.chmod(parent, os.stat(parent).st_mode | 0o700)
        st = os.lstat(path)
        if not stat.S_ISLNK(st.st_mode):
            os.chmod(path, st.st_mode | 0o700)
        func(path)
    except OSError:
        pass


def safe_rmtree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        path.unlink(missing_ok=True)
        return
    shutil.rmtree(path, onerror=_chmod_and_retry)


def _read_kv_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _find_debugfs() -> str | None:
    root = find_install_root()
    for cand in (root / "bin/debugfs", Path("/usr/sbin/debugfs"), Path("/sbin/debugfs")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which("debugfs")


def _find_lzo() -> str | None:
    for cand in (
        "/usr/lib64/liblzo2.so.2",
        "/usr/lib/aarch64-linux-gnu/liblzo2.so.2",
        "/lib/aarch64-linux-gnu/liblzo2.so.2",
        "/usr/lib/liblzo2.so.2",
    ):
        if Path(cand).exists():
            return cand
    return None


def _find_host_lib(name: str) -> str | None:
    for d in ("/usr/lib64", "/usr/lib/aarch64-linux-gnu", "/lib/aarch64-linux-gnu", "/usr/lib"):
        p = Path(d) / name
        if p.exists():
            return str(p)
    return None


def _find_gst_plugin(name: str) -> str | None:
    for d in (
        "/usr/lib64/gstreamer-1.0",
        "/usr/lib/aarch64-linux-gnu/gstreamer-1.0",
        "/usr/lib/gstreamer-1.0",
    ):
        p = Path(d) / name
        if p.exists():
            return str(p)
    return None


def _probe_aarch32(install_root: Path) -> tuple[bool, str]:
    probe = install_root / "guest-overlay/sailfish-exit"
    if not probe.is_file():
        probe = Path(__file__).resolve().parent.parent / "guest/sailfish-exit/sailfish-exit"
    if not probe.is_file():
        return False, "probe binary missing"
    try:
        # Invalid mode returns rc=2 immediately without touching sockets/files.
        r = subprocess.run([str(probe), "--probe"], capture_output=True, text=True, timeout=2)
        if r.returncode == 2:
            return True, "OK (ARM EABI EL0 active)"
        return True, f"OK (rc={r.returncode})"
    except OSError as exc:
        return False, f"unsupported ({exc.strerror or exc})"
    except subprocess.SubprocessError as exc:
        return False, f"failed ({exc})"


def _probe_userns() -> tuple[bool, str]:
    unshare = shutil.which("unshare") or "/usr/bin/unshare"
    if not Path(unshare).is_file():
        return False, "unshare missing"
    try:
        r = subprocess.run(
            [unshare, "-r", "-m", "-U", "-p", "-f", "/bin/true"],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode == 0:
            return True, "OK"
        err = (r.stderr or r.stdout or "").strip().splitlines()
        return False, err[-1] if err else f"rc={r.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def _probe_wayland(install_root: Path) -> tuple[bool, str, str]:
    viewer = install_root / "bin/medroid-viewer"
    if not viewer.is_file():
        return False, "viewer missing", ""
    xdg_rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", str(xdg_rt))
    if "WAYLAND_DISPLAY" not in env:
        env["WAYLAND_DISPLAY"] = "wayland-0" if (xdg_rt / "wayland-0").exists() else "../../display/wayland-0"
    try:
        r = subprocess.run([str(viewer), "--probe-only"], env=env, capture_output=True, text=True, timeout=3)
        line = (r.stdout or "").strip().splitlines()
        info = line[-1] if line else (r.stderr or "").strip()
        screen = ""
        for tok in info.split():
            if tok.startswith("out="):
                screen = tok[4:]
        has_compositor = "has_compositor=1" in info
        has_wl_shell = "has_wl_shell=1" in info
        if r.returncode == 0 or (has_compositor and has_wl_shell):
            return True, f"OK ({screen or 'connected'})", screen
        return False, info or f"rc={r.returncode}", screen
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc), ""


def run_checks() -> dict[str, Any]:
    root = find_install_root()
    os_rel = _read_kv_file(Path("/etc/sailfish-release")) or _read_kv_file(Path("/etc/os-release"))
    hw_rel = _read_kv_file(Path("/etc/hw-release"))
    a32_ok, a32_msg = _probe_aarch32(root)
    uns_ok, uns_msg = _probe_userns()
    wl_ok, wl_msg, screen = _probe_wayland(root)
    egl_ok = _find_host_lib("libEGL.so.1") is not None
    egl_plat = "null" if _find_host_lib("libhybris-common.so.1") is not None else "surfaceless"

    dbus_gi_ok = False
    dbus_gi_msg = ""
    try:
        import dbus  # noqa: F401
        from gi.repository import GLib  # noqa: F401
        dbus_gi_ok = True
        dbus_gi_msg = "OK"
    except Exception as exc:
        dbus_gi_msg = str(exc)

    gst_ok = _find_host_lib("libgstreamer-1.0.so.0") is not None
    droidcam_ok = gst_ok and _find_gst_plugin("libgstdroid.so") is not None
    sensor_ok = Path("/run/sensord.sock").exists()
    lzo_path = _find_lzo()
    dbg_path = _find_debugfs()
    xvfb_ok = (root / "bin/Xvfb").is_file()

    online_cpus = possible_cpus = ""
    try:
        online_cpus = Path("/sys/devices/system/cpu/online").read_text(encoding="ascii").strip()
        possible_cpus = Path("/sys/devices/system/cpu/possible").read_text(encoding="ascii").strip()
    except OSError:
        pass

    data_parent = default_data_dir()
    while not data_parent.exists() and data_parent != data_parent.parent:
        data_parent = data_parent.parent
    du = shutil.disk_usage(data_parent)

    return {
        "arch": platform.machine(),
        "kernel": platform.release(),
        "sailfish_version": os_rel.get("VERSION", os_rel.get("PRETTY_NAME", "Unknown")),
        "device_name": hw_rel.get("NAME", hw_rel.get("ID", "Ubuntu Touch device")),
        "screen": screen,
        "compat_aarch32": {"ok": a32_ok, "detail": a32_msg, "required": True},
        "userns": {"ok": uns_ok, "detail": uns_msg, "required": True},
        "wayland": {"ok": wl_ok, "detail": wl_msg, "required": True},
        "xvfb": {"ok": xvfb_ok, "detail": "OK" if xvfb_ok else "missing", "required": True},
        "egl": {"ok": egl_ok, "detail": f"OK ({egl_plat})" if egl_ok else "missing", "required": False},
        "dbus_gi": {"ok": dbus_gi_ok, "detail": dbus_gi_msg, "required": False},
        "camera": {"ok": droidcam_ok, "detail": "OK (droidcamsrc)" if droidcam_ok else ("GStreamer only" if gst_ok else "missing"), "required": False},
        "sensorfw": {"ok": sensor_ok, "detail": "OK" if sensor_ok else "not running", "required": False},
        "firmware_tools": {"ok": bool(lzo_path and dbg_path), "detail": "OK (liblzo2 + debugfs)" if (lzo_path and dbg_path) else "tar/dir only", "required": False},
        "online_cpus": online_cpus,
        "possible_cpus": possible_cpus,
        "big_cores_offline": bool(online_cpus and possible_cpus and online_cpus != possible_cpus),
        "free_bytes": du.free,
        "total_bytes": du.total,
        "ready_to_run": bool(a32_ok and uns_ok and wl_ok and xvfb_ok),
    }


def _check_cancel(cancel_ev: threading.Event | None) -> None:
    if cancel_ev is not None and cancel_ev.is_set():
        raise ImportCancelled("Cancelled by user")


def _parse_sparse_ranges(header: bytes) -> list[tuple[int, int]]:
    if len(header) != SPARSE_HDR_SIZE:
        raise ValueError("Truncated Nokia sparse header")
    ranges: list[tuple[int, int]] = []
    prev_end = 0
    for pos in range(0x40, SPARSE_HDR_SIZE, 8):
        start, blocks = struct.unpack_from("<II", header, pos)
        if not start and not blocks:
            continue
        end = (start + blocks) * 512
        if not blocks or start * 512 < prev_end or end > MAX_IMG_BYTES:
            raise ValueError("Invalid sparse map entry in Nokia firmware")
        ranges.append((start * 512, blocks * 512))
        prev_end = end
    if not ranges:
        raise ValueError("Empty sparse map in Nokia firmware")
    return ranges


def _load_lzo_decompress():
    lzo_path = _find_lzo()
    if not lzo_path:
        raise RuntimeError("liblzo2.so.2 not found on device")
    lib = ctypes.CDLL(lzo_path)
    fn = lib.lzo1x_decompress_safe
    fn.argtypes = [
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p,
    ]
    fn.restype = ctypes.c_int
    return fn


def _find_nokia_chunk_offset(src: Path) -> int:
    magic = struct.pack("<I", NOKIA_CHUNK_MAGIC)
    fsize = src.stat().st_size
    if fsize == PINNED_FW_BYTES:
        with src.open("rb") as f:
            f.seek(PINNED_FW_OFFSET)
            if f.read(4) == magic:
                return PINNED_FW_OFFSET
    scan_limit = min(fsize, 16 * 1024 * 1024)
    with src.open("rb") as f:
        head = f.read(scan_limit)
    pos = 0
    while True:
        idx = head.find(magic, pos)
        if idx < 0 or idx + 20 > len(head):
            return -1
        _m, res, comp, packed, plain = struct.unpack_from("<5I", head, idx)
        if res == 0 and comp in (0, 1) and 0 < packed <= 65536 and 0 < plain <= 65536:
            nxt = idx + 20 + packed
            if nxt + 4 <= len(head) and head[nxt : nxt + 4] == magic:
                return idx
        pos = idx + 4


def _stream_nokia_fiasco_to_ext4(
    src: Path,
    offset: int,
    out_ext4: Path,
    progress_cb: ProgressCb | None,
    cancel_ev: threading.Event | None,
) -> bool:
    dec = _load_lzo_decompress()
    out_buf = ctypes.create_string_buffer(65536)
    sz = ctypes.c_size_t()
    fsize = src.stat().st_size
    est_in = max(1, fsize - offset)
    check_hash = (fsize == PINNED_FW_BYTES and offset == PINNED_FW_OFFSET)
    hasher = hashlib.sha256() if check_hash else None
    hashed_len = 0

    def read_chunk(f):
        hdr = f.read(20)
        if len(hdr) != 20:
            raise ValueError("Unexpected EOF reading Nokia chunk header")
        magic, res, comp, packed, plain = struct.unpack("<5I", hdr)
        if magic != NOKIA_CHUNK_MAGIC or res != 0 or comp not in (0, 1):
            raise ValueError("Invalid Nokia chunk header")
        if not packed and not plain and not comp:
            return hdr, b"", 0, True
        if not 0 < packed <= 65536 or not 0 < plain <= 65536:
            raise ValueError("Out-of-range Nokia chunk size")
        data = f.read(packed)
        if len(data) != packed:
            raise ValueError("Truncated Nokia chunk payload")
        if comp:
            sz.value = plain
            if dec(data, packed, out_buf, ctypes.byref(sz), None) != 0 or sz.value != plain:
                raise ValueError("LZO1X decompression failed")
            return hdr, data, plain, False
        if packed != plain:
            raise ValueError("Uncompressed chunk size mismatch")
        ctypes.memmove(out_buf, data, plain)
        return hdr, data, plain, False

    if progress_cb:
        progress_cb(2, "Reading firmware sparse map...")

    with src.open("rb") as f:
        f.seek(offset)
        hdr_buf = bytearray()
        while len(hdr_buf) < SPARSE_HDR_SIZE:
            _, _, plain, eof = read_chunk(f)
            if eof:
                raise ValueError("Firmware ended before sparse header")
            hdr_buf.extend(memoryview(out_buf)[:plain])
        ranges = _parse_sparse_ranges(bytes(hdr_buf[:SPARSE_HDR_SIZE]))
        total_expected = sum(length for _, length in ranges)

    with src.open("rb") as f, out_ext4.open("wb") as o:
        o.truncate(ranges[-1][0] + ranges[-1][1])
        f.seek(offset)
        r_idx = 0
        r_off = 0
        skip = SPARSE_HDR_SIZE
        written = 0
        chunks = 0
        last_pct = 2
        while True:
            hdr, raw_data, plain, eof = read_chunk(f)
            if hasher is not None:
                rem_h = PINNED_FW_PAYLOAD_BYTES - hashed_len
                if rem_h > 0:
                    take_h = min(rem_h, len(hdr))
                    hasher.update(hdr[:take_h])
                    hashed_len += take_h
                rem_h = PINNED_FW_PAYLOAD_BYTES - hashed_len
                if rem_h > 0 and raw_data:
                    take_h = min(rem_h, len(raw_data))
                    hasher.update(raw_data[:take_h])
                    hashed_len += take_h
            if eof:
                if hasher is not None and hashed_len < PINNED_FW_PAYLOAD_BYTES:
                    tail = f.read(PINNED_FW_PAYLOAD_BYTES - hashed_len)
                    hasher.update(tail)
                    hashed_len += len(tail)
                break
            mv = memoryview(out_buf)[:plain]
            if skip:
                take = min(skip, len(mv))
                mv = mv[take:]
                skip -= take
            while mv:
                if r_idx >= len(ranges):
                    raise ValueError("Decompressed payload exceeds sparse map")
                base_off, r_len = ranges[r_idx]
                take = min(r_len - r_off, len(mv))
                o.seek(base_off + r_off)
                o.write(mv[:take])
                mv = mv[take:]
                r_off += take
                written += take
                if r_off == r_len:
                    r_idx += 1
                    r_off = 0
            chunks += 1
            if (chunks & 0x7F) == 0:
                _check_cancel(cancel_ev)
                if progress_cb:
                    pct = 2 + min(43, int((f.tell() - offset) * 43 / est_in))
                    if pct > last_pct:
                        last_pct = pct
                        progress_cb(pct, f"Decompressing firmware ({pct}%)...")
        if written != total_expected:
            raise ValueError(f"Sparse rootfs length mismatch ({written} != {total_expected})")

    if not _is_ext_image(out_ext4):
        raise ValueError("Decompressed image is not a valid ext2/3/4 filesystem")
    return bool(hasher is not None and hashed_len == PINNED_FW_PAYLOAD_BYTES and hasher.hexdigest() == PINNED_FW_PAYLOAD_SHA256)


def _is_ext_image(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            f.seek(0x438)
            return f.read(2) == b"\x53\xEF"
    except OSError:
        return False


def _find_mbr_linux_partition(path: Path) -> tuple[int, int] | None:
    try:
        fsize = path.stat().st_size
        if fsize < 1024 * 1024:
            return None
        with path.open("rb") as f:
            mbr = f.read(512)
        if len(mbr) != 512 or mbr[510:512] != b"\x55\xAA":
            return None
        best: tuple[int, int] | None = None
        for i in range(4):
            ent = mbr[446 + i * 16 : 462 + i * 16]
            ptype = ent[4]
            lba, cnt = struct.unpack_from("<II", ent, 8)
            if ptype == 0x83 and lba > 0 and cnt > 0:
                off, length = lba * 512, cnt * 512
                if off + length <= fsize and (best is None or length > best[1]):
                    with path.open("rb") as f:
                        f.seek(off + 0x438)
                        if f.read(2) == b"\x53\xEF":
                            best = (off, length)
        return best
    except OSError:
        return None


def _copy_sparse_slice(
    src: Path, off: int, length: int, dst: Path,
    progress_cb: ProgressCb | None, cancel_ev: threading.Event | None,
) -> None:
    chunk = 4 * 1024 * 1024
    rem = length
    done = 0
    last_pct = 2
    with src.open("rb") as s, dst.open("wb") as d:
        s.seek(off)
        while rem > 0:
            _check_cancel(cancel_ev)
            buf = s.read(min(chunk, rem))
            if not buf:
                raise ValueError("Truncated disk image")
            if not buf.strip(b"\0"):
                d.seek(len(buf), os.SEEK_CUR)
            else:
                d.write(buf)
            rem -= len(buf)
            done += len(buf)
            if progress_cb:
                pct = 2 + min(28, int(done * 28 / max(1, length)))
                if pct > last_pct:
                    last_pct = pct
                    progress_cb(pct, f"Reading ext4 partition ({pct}%)...")
        if os.fstat(d.fileno()).st_size < length:
            d.truncate(length)


def _extract_ext4_with_debugfs(
    ext4_path: Path,
    staging: Path,
    pct_start: int,
    pct_end: int,
    progress_cb: ProgressCb | None,
    cancel_ev: threading.Event | None,
) -> None:
    dbg = _find_debugfs()
    if not dbg:
        raise RuntimeError("debugfs binary not available")
    staging.mkdir(parents=True, exist_ok=True)
    # debugfs rdump interprets commands on stdin/file; avoid spaces/quotes by using a command file.
    cmd_file = staging.parent / ".tmp-debugfs.cmd"
    safe_dst = str(staging).replace('"', '\\"')
    cmd_file.write_text(f'rdump / "{safe_dst}"\n', encoding="utf-8")
    unshare = shutil.which("unshare") or "/usr/bin/unshare"
    cmd = [dbg, "-f", str(cmd_file), str(ext4_path)]
    if Path(unshare).is_file():
        cmd = [unshare, "-r", *cmd]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        span = max(1, pct_end - pct_start)
        last_pct = pct_start
        while proc.poll() is None:
            if cancel_ev is not None and cancel_ev.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                raise ImportCancelled("Cancelled by user")
            time.sleep(0.5)
            if progress_cb:
                cur = dir_size_bytes(staging)
                pct = pct_start + min(span - 1, int(cur * span / EST_ROOTFS_BYTES))
                if pct > last_pct:
                    last_pct = pct
                    mb = cur // (1024 * 1024)
                    progress_cb(pct, f"Extracting rootfs ({mb} MB)...")
        if proc.returncode != 0:
            raise RuntimeError(f"debugfs extraction failed (rc={proc.returncode})")
    finally:
        cmd_file.unlink(missing_ok=True)


class _CountingReader:
    def __init__(self, fp, total: int, cb: ProgressCb | None, cancel_ev: threading.Event | None) -> None:
        self._fp = fp
        self._total = max(1, total)
        self._cb = cb
        self._cancel = cancel_ev
        self._pos = 0
        self._last_pct = 1

    def read(self, size: int = -1) -> bytes:
        _check_cancel(self._cancel)
        data = self._fp.read(size)
        self._pos += len(data)
        if self._cb:
            pct = 1 + min(90, int(self._pos * 90 / self._total))
            if pct > self._last_pct:
                self._last_pct = pct
                self._cb(pct, f"Extracting archive ({pct}%)...")
        return data


def _safe_rel_member(name: str) -> PurePosixPath | None:
    cleaned = name.lstrip("/")
    if not cleaned:
        return None
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return PurePosixPath(*parts)


def _extract_tar_archive(
    src: Path,
    staging: Path,
    progress_cb: ProgressCb | None,
    cancel_ev: threading.Event | None,
) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    fsize = src.stat().st_size
    deferred_dirs: list[tuple[Path, int]] = []
    deferred_links: list[tuple[Path, Path]] = []

    with src.open("rb") as raw:
        reader = _CountingReader(raw, fsize, progress_cb, cancel_ev)
        with tarfile.open(fileobj=reader, mode="r|*") as tf:
            for member in tf:
                _check_cancel(cancel_ev)
                rel = _safe_rel_member(member.name)
                if rel is None:
                    continue
                target = staging.joinpath(*rel.parts)
                # Ensure no symlink in existing parent chain escapes staging.
                cur = staging
                for part in rel.parts[:-1]:
                    cur = cur / part
                    if cur.is_symlink():
                        cur.unlink()
                    cur.mkdir(mode=0o755, exist_ok=True)
                mode = member.mode & 0o777
                if member.isdir():
                    if target.is_symlink():
                        target.unlink()
                    target.mkdir(mode=0o755, exist_ok=True)
                    deferred_dirs.append((target, mode | 0o700))
                elif member.issym():
                    if target.exists() or target.is_symlink():
                        if target.is_dir() and not target.is_symlink():
                            safe_rmtree(target)
                        else:
                            target.unlink()
                    os.symlink(member.linkname, target)
                elif member.islnk():
                    lrel = _safe_rel_member(member.linkname)
                    if lrel is not None:
                        deferred_links.append((target, staging.joinpath(*lrel.parts)))
                elif member.isfile():
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    src_f = tf.extractfile(member)
                    if src_f is not None:
                        with src_f, target.open("wb") as out_f:
                            shutil.copyfileobj(src_f, out_f, 256 * 1024)
                        try:
                            os.chmod(target, mode | 0o200)
                        except OSError:
                            pass
                # Device nodes, FIFOs, etc. are skipped safely (bind-mounted at runtime).

    for target, link_src in deferred_links:
        if link_src.exists() and not link_src.is_dir():
            try:
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.link(link_src, target)
            except OSError:
                try:
                    shutil.copy2(link_src, target)
                except OSError:
                    pass

    for dpath, dmode in reversed(deferred_dirs):
        try:
            os.chmod(dpath, dmode)
        except OSError:
            pass

    # Unwrap a single leading directory (e.g. rootfs/lib/ld-linux.so.3).
    if not (staging / "lib/ld-linux.so.3").exists():
        entries = list(staging.iterdir())
        if len(entries) == 1 and entries[0].is_dir() and (entries[0] / "lib/ld-linux.so.3").exists():
            sub = entries[0]
            tmp_sub = staging.parent / ".tmp-unwrap-rootfs"
            safe_rmtree(tmp_sub)
            os.replace(sub, tmp_sub)
            safe_rmtree(staging)
            os.replace(tmp_sub, staging)


def _finalize_rootfs(staging: Path, src_kind: str, verified: bool) -> None:
    try:
        os.chmod(staging, 0o755)
    except OSError:
        pass
    if not is_valid_rootfs(staging):
        raise ValueError("Not a valid MeeGo 1.2 Harmattan rootfs (missing ld-linux.so.3 or meegotouchhome)")

    for rel in (
        "dev", "dev/input", "dev/shm", "proc", "sys", "tmp", "var/run", "run/medroid",
        "root", "mnt", "etc", "home/user", "home/user/MyDocs/DCIM",
        "home/user/.config/mcompositor", "home/user/.local/share/applications",
        "home/user/.local/share/tracker", "home/user/.gstreamer-0.10",
        "usr/local/sbin", "usr/local/libexec/medroid",
        "usr/local/lib/medroid-egl", "usr/local/lib/medroid-helpers",
    ):
        d = staging / rel
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, os.stat(d).st_mode | 0o700)
        except OSError:
            pass

    # Seed /home/user from /etc/skel when extracted from retail firmware without a /home partition.
    skel = staging / "etc/skel"
    home_user = staging / "home/user"
    if skel.is_dir() and not (home_user / ".profile").exists():
        shutil.copytree(skel, home_user, symlinks=True, dirs_exist_ok=True)

    # Seed default Harmattan quick-launch dock symlinks if absent.
    ql_dir = home_user / ".local/share/applications"
    defaults = (
        ("quicklaunchbar0.desktop", "/usr/share/applications/call-history.desktop"),
        ("quicklaunchbar1.desktop", "/usr/share/applications/camera-ui.desktop"),
        ("quicklaunchbar2.desktop", "/usr/share/applications/browser.desktop"),
        ("quicklaunchbar3.desktop", "/usr/share/applications/search.desktop"),
    )
    for name, target in defaults:
        lp = ql_dir / name
        if not lp.exists() and not lp.is_symlink() and (staging / target.lstrip("/")).exists():
            try:
                os.symlink(target, lp)
            except OSError:
                pass

    # Ensure /etc/resolv.conf & /etc/hosts are not dangling symlinks (for bind-mount at runtime).
    for ef in ("etc/resolv.conf", "etc/hosts"):
        ep = staging / ef
        if ep.is_symlink() and not ep.exists():
            ep.unlink(missing_ok=True)
        if not ep.exists():
            ep.write_text("", encoding="ascii")

    # Retail N9 PR1.3 only ships libEGL.so/libGLESv2.so (without .so.1/.so.2);
    # create symlinks so launcher's bind-mount covers DT_RPATH=/usr/lib apps too.
    usr_lib = staging / "usr/lib"
    if (usr_lib / "libEGL.so").exists() and not (usr_lib / "libEGL.so.1").exists():
        try:
            os.symlink("libEGL.so", usr_lib / "libEGL.so.1")
        except OSError:
            pass
    if (usr_lib / "libGLESv2.so").exists():
        for alias in ("libGLESv2.so.1", "libGLESv2.so.2"):
            if not (usr_lib / alias).exists():
                try:
                    os.symlink("libGLESv2.so", usr_lib / alias)
                except OSError:
                    pass

    # Ensure common write-target dirs for runtime mounts are writable by owner.
    for rel in ("usr/bin", "usr/share/applications", "usr/lib/gstreamer-0.10", "etc/meegofeedbackd"):
        d = staging / rel
        if d.is_dir():
            try:
                os.chmod(d, os.stat(d).st_mode | 0o700)
            except OSError:
                pass

    meta = {
        "source_kind": src_kind,
        "sha256_verified": verified,
        "imported_at": int(time.time()),
    }
    try:
        (staging / ".medroid-meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def import_rootfs(
    src_path: str | Path,
    dst_rootfs: str | Path | None = None,
    progress_cb: ProgressCb | None = None,
    cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
    src = Path(src_path).expanduser()
    if not src.exists():
        raise FileNotFoundError(f"Source not found: {src}")

    if src.is_dir():
        if not is_valid_rootfs(src):
            raise ValueError("Selected folder is not a valid MeeGo Harmattan rootfs")
        if progress_cb:
            progress_cb(100, "Rootfs folder verified")
        return {"mode": "link", "rootfs": str(src.resolve()), "verified": False}

    target_dir = Path(dst_rootfs) if dst_rootfs is not None else (default_data_dir() / "rootfs")
    parent = target_dir.parent
    parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    staging = parent / ".rootfs-staging"
    tmp_ext4 = parent / ".tmp-import.ext4"
    old_bak = parent / ".rootfs-old"
    safe_rmtree(staging)
    safe_rmtree(old_bak)
    tmp_ext4.unlink(missing_ok=True)

    free_bytes = shutil.disk_usage(parent).free
    lname = src.name.lower()
    verified = False
    kind = "unknown"

    try:
        chunk_off = _find_nokia_chunk_offset(src) if lname.endswith(".bin") else -1
        if chunk_off >= 0:
            kind = "nokia-fiasco"
            if free_bytes < 4_000_000_000:
                raise RuntimeError(f"Need at least 4.0 GB free space to extract firmware (available: {free_bytes / 1e9:.1f} GB)")
            verified = _stream_nokia_fiasco_to_ext4(src, chunk_off, tmp_ext4, progress_cb, cancel_ev)
            _extract_ext4_with_debugfs(tmp_ext4, staging, 46, 94, progress_cb, cancel_ev)
        elif _is_ext_image(src):
            kind = "ext4"
            if free_bytes < 2_200_000_000:
                raise RuntimeError(f"Need at least 2.2 GB free space (available: {free_bytes / 1e9:.1f} GB)")
            _extract_ext4_with_debugfs(src, staging, 2, 94, progress_cb, cancel_ev)
        elif (part := _find_mbr_linux_partition(src)) is not None:
            kind = "mbr-ext4"
            if free_bytes < 4_000_000_000:
                raise RuntimeError(f"Need at least 4.0 GB free space (available: {free_bytes / 1e9:.1f} GB)")
            _copy_sparse_slice(src, part[0], part[1], tmp_ext4, progress_cb, cancel_ev)
            _extract_ext4_with_debugfs(tmp_ext4, staging, 32, 94, progress_cb, cancel_ev)
        elif tarfile.is_tarfile(src) or lname.endswith((".tar", ".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2")):
            kind = "tar"
            if free_bytes < 2_200_000_000:
                raise RuntimeError(f"Need at least 2.2 GB free space (available: {free_bytes / 1e9:.1f} GB)")
            _extract_tar_archive(src, staging, progress_cb, cancel_ev)
        else:
            raise ValueError("Unsupported file format (expected Nokia PR1.3 .bin, .tar.*, .ext4, .img, or folder)")

        if progress_cb:
            progress_cb(96, "Finalizing rootfs...")
        _check_cancel(cancel_ev)
        _finalize_rootfs(staging, kind, verified)

        if target_dir.exists():
            os.replace(target_dir, old_bak)
        os.replace(staging, target_dir)
        safe_rmtree(old_bak)
        if progress_cb:
            progress_cb(100, "Import complete")
        return {"mode": "imported", "rootfs": str(target_dir), "kind": kind, "verified": verified}
    except BaseException:
        safe_rmtree(staging)
        if not target_dir.exists() and old_bak.exists():
            try:
                os.replace(old_bak, target_dir)
            except OSError:
                pass
        raise
    finally:
        tmp_ext4.unlink(missing_ok=True)
        (parent / ".tmp-debugfs.cmd").unlink(missing_ok=True)


def export_rootfs(
    src_rootfs: str | Path,
    out_path: str | Path,
    progress_cb: ProgressCb | None = None,
    cancel_ev: threading.Event | None = None,
) -> Path:
    src = Path(src_rootfs)
    if not is_valid_rootfs(src):
        raise ValueError("No valid rootfs to export")
    out = Path(out_path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    total = max(1, dir_size_bytes(src))
    done = 0
    last_pct = 0
    skip_top = {"proc", "sys", "dev", "tmp", "run"}
    mode = "w:gz" if out.name.lower().endswith((".gz", ".tgz")) else "w"
    try:
        with tarfile.open(tmp, mode) as tf:
            for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
                rel_dir = Path(dirpath).relative_to(src)
                if rel_dir == Path("."):
                    dirnames[:] = [d for d in sorted(dirnames) if d not in skip_top]
                elif rel_dir == Path("var"):
                    dirnames[:] = [d for d in sorted(dirnames) if d != "run"]
                else:
                    dirnames.sort()
                for name in sorted(filenames):
                    _check_cancel(cancel_ev)
                    fp = Path(dirpath) / name
                    try:
                        st = fp.lstat()
                    except OSError:
                        continue
                    if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                        continue
                    arc = str(fp.relative_to(src))
                    tf.add(fp, arcname=arc, recursive=False)
                    if stat.S_ISREG(st.st_mode):
                        done += st.st_size
                        if progress_cb:
                            pct = min(99, int(done * 99 / total))
                            if pct > last_pct:
                                last_pct = pct
                                progress_cb(pct, f"Exporting backup ({pct}%)...")
                for dname in list(dirnames):
                    dp = Path(dirpath) / dname
                    if dp.is_symlink():
                        tf.add(dp, arcname=str(dp.relative_to(src)), recursive=False)
                        dirnames.remove(dname)
        os.replace(tmp, out)
        if progress_cb:
            progress_cb(100, f"Exported to {out.name}")
        return out
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def remove_rootfs(target: str | Path) -> None:
    p = Path(target).resolve()
    home = Path.home().resolve()
    if p in (Path("/"), home) or not is_valid_rootfs(p):
        raise ValueError(f"Refusing to remove non-rootfs path: {p}")
    safe_rmtree(p)


def build_launcher_cmd(install_root: Path, cfg: dict[str, Any], extra: list[str] | None = None) -> list[str]:
    launcher = install_root / "bin/medroid-native-launcher.py"
    if not launcher.is_file():
        launcher = Path(__file__).resolve().parent / "medroid-native-launcher.py"
    rootfs = resolve_rootfs(cfg)
    cmd = [
        sys.executable, "-B", str(launcher),
        "--log",
        "--rootfs", str(rootfs),
        "--rotate", str(cfg["rotate"]),
    ]
    if not cfg.get("block_gestures", True):
        cmd.append("--no-gesture-block")
    if not cfg.get("multitouch", True):
        cmd.append("--no-mt")
    if not cfg.get("compositor", True):
        cmd.append("--no-compositor")
    if not cfg.get("peripherals", True):
        cmd.append("--no-periph")
    if not cfg.get("camera", True):
        cmd.append("--no-camera")
    if not cfg.get("feedback", True):
        cmd.append("--no-feedback")
    if not cfg.get("auto_rotate", True):
        cmd.append("--no-auto-rotate")
    if not cfg.get("im", True):
        cmd.append("--no-im")
    if cfg.get("lis3_map"):
        cmd += ["--lis3-map", str(cfg["lis3_map"])]
    if cfg.get("cam_flip_rear") and cfg["cam_flip_rear"] != "none":
        cmd += ["--cam-flip-rear", str(cfg["cam_flip_rear"])]
    if cfg.get("cam_flip_front") and cfg["cam_flip_front"] != "none":
        cmd += ["--cam-flip-front", str(cfg["cam_flip_front"])]
    if extra:
        cmd.extend(extra)
    return cmd


def main() -> int:
    ap = argparse.ArgumentParser(description="umeego rootfs & diagnostics CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="Run device compatibility checks (JSON)")
    sub.add_parser("status", help="Show rootfs & config status (JSON)")
    p_imp = sub.add_parser("import", help="Import N9 PR1.3 firmware .bin, .tar.*, .ext4, or dir")
    p_imp.add_argument("source")
    p_imp.add_argument("--dest", default="")
    p_exp = sub.add_parser("export", help="Export rootfs backup archive")
    p_exp.add_argument("output")
    sub.add_parser("remove", help="Remove managed rootfs")
    args = ap.parse_args()

    if args.cmd == "check":
        print(json.dumps(run_checks(), indent=2))
        return 0
    if args.cmd == "status":
        cfg = load_config()
        rf = resolve_rootfs(cfg)
        valid = is_valid_rootfs(rf)
        print(json.dumps({
            "config": cfg,
            "rootfs": str(rf),
            "valid": valid,
            "size_bytes": dir_size_bytes(rf) if valid else 0,
        }, indent=2))
        return 0
    if args.cmd == "import":
        def cb(pct: int, msg: str) -> None:
            print(f"[{pct:3d}%] {msg}", flush=True)
        res = import_rootfs(args.source, args.dest or None, progress_cb=cb)
        if res["mode"] == "link":
            cfg = load_config()
            cfg["rootfs_path"] = res["rootfs"]
            save_config(cfg)
        elif not args.dest:
            cfg = load_config()
            cfg["rootfs_path"] = ""
            save_config(cfg)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "export":
        def cb(pct: int, msg: str) -> None:
            print(f"[{pct:3d}%] {msg}", flush=True)
        rf = resolve_rootfs()
        out = export_rootfs(rf, args.output, progress_cb=cb)
        print(f"Exported: {out}")
        return 0
    if args.cmd == "remove":
        cfg = load_config()
        rf = resolve_rootfs(cfg)
        if cfg.get("rootfs_path"):
            cfg["rootfs_path"] = ""
            save_config(cfg)
        remove_rootfs(rf)
        print(f"Removed: {rf}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
