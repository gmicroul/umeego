#!/usr/bin/env python3
"""On-demand host camera bridge daemon for umeego (GStreamer 1.0).

Listens on an AF_UNIX SOCK_STREAM socket and lazily initializes libgstreamer-1.0
only when a guest camera client sends OPEN, keeping zero extra camera/libhybris
memory resident while the camera is unused.

Wire protocol:
  Client -> Daemon (ASCII lines terminated by '\\n'):
    OPEN <dev> <w> <h>      Open camera (0=rear, 1=front) at viewfinder size
    SWITCH <dev> <w> <h>    Switch active camera or viewfinder size
    CAPTURE <w> <h>         Trigger still capture (JPEG decoded/scaled to I420)
    SET <key>=<val>         Update property (flash-mode, video-torch, zoom, flip)
    CLOSE                   Stop streaming and release hardware immediately

  Daemon -> Client (binary frames, little-endian):
    Header <BBHHHI> (12 bytes):
      type:     ord('V') viewfinder I420, ord('C') still capture I420, ord('E') error
      flags:    0
      w, h:     frame dimensions in pixels
      reserved: 0
      len:      payload length in bytes (w * h * 3 // 2 for I420)
    Payload:    len raw I420 bytes
"""
from __future__ import annotations

import argparse
import ctypes
import os
import select
import signal
import socket
import struct
import sys
import threading
import time
from pathlib import Path

HDR_FMT = "<BBHHHI"
CAM_FLAG_UYVY = 1
GST_STATE_NULL = 1
GST_STATE_READY = 2
GST_STATE_PAUSED = 3
GST_STATE_PLAYING = 4
GST_MAP_READ = 1
GST_MAP_WRITE = 2
GST_SECOND = 1_000_000_000


class _GstMapInfo(ctypes.Structure):
    _fields_ = [
        ("memory", ctypes.c_void_p),
        ("flags", ctypes.c_int),
        ("data", ctypes.POINTER(ctypes.c_uint8)),
        ("size", ctypes.c_size_t),
        ("maxsize", ctypes.c_size_t),
        ("user_data", ctypes.c_void_p * 4),
        ("_gst_reserved", ctypes.c_void_p * 4),
    ]


def _load_lib(name: str) -> ctypes.CDLL:
    last: OSError | None = None
    for path in (
        f"/usr/lib64/{name}",
        f"/usr/lib/aarch64-linux-gnu/{name}",
        f"/lib/aarch64-linux-gnu/{name}",
        name,
    ):
        try:
            return ctypes.CDLL(path)
        except OSError as exc:
            last = exc
    raise last if last is not None else OSError(f"Cannot load {name}")


class _Gst:
    """Minimal ctypes binding to system libgstreamer-1.0."""

    def __init__(self) -> None:
        self.gst = _load_lib("libgstreamer-1.0.so.0")
        self.app = _load_lib("libgstapp-1.0.so.0")
        self.gobj = _load_lib("libgobject-2.0.so.0")
        self.glib = _load_lib("libglib-2.0.so.0")

        g, a, o, l = self.gst, self.app, self.gobj, self.glib
        g.gst_init.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        g.gst_parse_launch.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        g.gst_parse_launch.restype = ctypes.c_void_p
        g.gst_bin_get_by_name.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        g.gst_bin_get_by_name.restype = ctypes.c_void_p
        g.gst_element_set_state.argtypes = [ctypes.c_void_p, ctypes.c_int]
        g.gst_element_set_state.restype = ctypes.c_int
        g.gst_element_get_state.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64,
        ]
        g.gst_element_get_state.restype = ctypes.c_int
        g.gst_object_unref.argtypes = [ctypes.c_void_p]
        g.gst_mini_object_unref.argtypes = [ctypes.c_void_p]
        g.gst_sample_get_buffer.argtypes = [ctypes.c_void_p]
        g.gst_sample_get_buffer.restype = ctypes.c_void_p
        g.gst_sample_get_caps.argtypes = [ctypes.c_void_p]
        g.gst_sample_get_caps.restype = ctypes.c_void_p
        g.gst_caps_get_structure.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        g.gst_caps_get_structure.restype = ctypes.c_void_p
        g.gst_structure_get_int.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int),
        ]
        g.gst_structure_get_int.restype = ctypes.c_int
        g.gst_buffer_map.argtypes = [ctypes.c_void_p, ctypes.POINTER(_GstMapInfo), ctypes.c_int]
        g.gst_buffer_map.restype = ctypes.c_int
        g.gst_buffer_unmap.argtypes = [ctypes.c_void_p, ctypes.POINTER(_GstMapInfo)]
        g.gst_buffer_new_allocate.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        g.gst_buffer_new_allocate.restype = ctypes.c_void_p

        a.gst_app_sink_try_pull_sample.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        a.gst_app_sink_try_pull_sample.restype = ctypes.c_void_p
        a.gst_app_src_push_buffer.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        a.gst_app_src_push_buffer.restype = ctypes.c_int
        a.gst_app_src_end_of_stream.argtypes = [ctypes.c_void_p]
        a.gst_app_src_end_of_stream.restype = ctypes.c_int

        o.g_signal_emit_by_name.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        o.g_object_set.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        l.g_error_free.argtypes = [ctypes.c_void_p]

        g.gst_init(None, None)

    def set_int(self, obj: int, name: bytes, val: int) -> None:
        self.gobj.g_object_set(obj, name, ctypes.c_int(val), None)

    def set_float(self, obj: int, name: bytes, val: float) -> None:
        self.gobj.g_object_set(obj, name, ctypes.c_double(val), None)

    def parse(self, desc: str) -> int:
        err = ctypes.c_void_p(0)
        p = self.gst.gst_parse_launch(desc.encode("utf-8"), ctypes.byref(err))
        if err.value:
            msg = ctypes.c_char_p.from_address(err.value + 8).value
            print(f"medroid-camd: parse warning/err: {msg}", file=sys.stderr, flush=True)
            self.glib.g_error_free(err)
        return p or 0

    def sample_bytes_and_size(self, sample: int) -> tuple[bytes, int, int]:
        w = ctypes.c_int(0)
        h = ctypes.c_int(0)
        caps = self.gst.gst_sample_get_caps(sample)
        if caps:
            st = self.gst.gst_caps_get_structure(caps, 0)
            if st:
                self.gst.gst_structure_get_int(st, b"width", ctypes.byref(w))
                self.gst.gst_structure_get_int(st, b"height", ctypes.byref(h))
        buf = self.gst.gst_sample_get_buffer(sample)
        if not buf:
            return b"", w.value, h.value
        mi = _GstMapInfo()
        if not self.gst.gst_buffer_map(buf, ctypes.byref(mi), GST_MAP_READ):
            return b"", w.value, h.value
        try:
            data = ctypes.string_at(mi.data, mi.size) if mi.size > 0 else b""
            return data, w.value, h.value
        finally:
            self.gst.gst_buffer_unmap(buf, ctypes.byref(mi))


def nv21_to_i420(nv21: bytes, w: int, h: int) -> bytes:
    ysz = w * h
    if len(nv21) < ysz + (ysz // 2):
        return b""
    uv = memoryview(nv21)[ysz : ysz + (ysz // 2)]
    # NV21 stores interleaved V, U bytes; I420 stores planar Y, U, V.
    return nv21[:ysz] + uv[1::2].tobytes() + uv[0::2].tobytes()


def uyvy_to_i420(uyvy: bytes, w: int, h: int) -> bytes:
    if len(uyvy) < w * h * 2:
        return b""
    mv = memoryview(uyvy)[: w * h * 2]
    y = mv[1::2].tobytes()
    stride = w * 2
    u_rows = bytearray((w // 2) * (h // 2))
    v_rows = bytearray((w // 2) * (h // 2))
    hw = w // 2
    for r in range(0, h - 1, 2):
        row = mv[r * stride : (r + 1) * stride]
        dst = (r // 2) * hw
        u_rows[dst : dst + hw] = row[0::4]
        v_rows[dst : dst + hw] = row[2::4]
    return y + bytes(u_rows) + bytes(v_rows)


_SAFE_FLIPS = {
    "none", "clockwise", "rotate-180", "counterclockwise",
    "horizontal-flip", "vertical-flip", "upper-left-diagonal", "upper-right-diagonal",
}


class CameraSession:
    def __init__(self, gst: _Gst, conn: socket.socket) -> None:
        self.gst = gst
        self.conn = conn
        self.send_lock = threading.Lock()
        self.pipe_lock = threading.Lock()
        self.pipe = 0
        self.cam = 0
        self.vf_sink = 0
        self.img_sink = 0
        self.dev = 0
        self.w = 640
        self.h = 480
        self.fmt = "I420"
        self.raw_nv21 = True
        self.stop_ev = threading.Event()
        self.vf_thread: threading.Thread | None = None
        self.last_frame = b""
        self.last_fmt = "I420"
        self.last_w = 0
        self.last_h = 0
        self.frames_sent = 0
        self.flip_rear = os.environ.get("MEDROID_CAM_FLIP_REAR", "none")
        self.flip_front = os.environ.get("MEDROID_CAM_FLIP_FRONT", "none")
        if self.flip_rear not in _SAFE_FLIPS:
            self.flip_rear = "none"
        if self.flip_front not in _SAFE_FLIPS:
            self.flip_front = "none"

    def send_frame(self, ftype: int, w: int, h: int, payload: bytes, flags: int = 0) -> bool:
        hdr = struct.pack(HDR_FMT, ftype, flags & 0xFF, w & 0xFFFF, h & 0xFFFF, 0, len(payload))
        with self.send_lock:
            try:
                self.conn.sendall(hdr)
                if payload:
                    self.conn.sendall(payload)
                return True
            except OSError:
                self.stop_ev.set()
                return False

    def close_pipeline(self) -> None:
        with self.pipe_lock:
            if not self.pipe:
                return
            self.gst.gst.gst_element_set_state(self.pipe, GST_STATE_NULL)
            st = ctypes.c_int(0)
            self.gst.gst.gst_element_get_state(self.pipe, ctypes.byref(st), None, 2 * GST_SECOND)
            for obj in (self.vf_sink, self.img_sink, self.cam, self.pipe):
                if obj:
                    self.gst.gst.gst_object_unref(obj)
            print(f"medroid-camd: closed dev={self.dev} frames={self.frames_sent}",
                  file=sys.stderr, flush=True)
            self.pipe = 0
            self.cam = 0
            self.vf_sink = 0
            self.img_sink = 0

    def _vf_loop(self) -> None:
        g = self.gst
        while not self.stop_ev.is_set():
            with self.pipe_lock:
                sink = self.vf_sink
                fmt = self.fmt
                raw_nv21 = self.raw_nv21
            if not sink:
                break
            sample = g.app.gst_app_sink_try_pull_sample(sink, 100_000_000)  # 100 ms
            if not sample:
                continue
            try:
                raw, sw, sh = g.sample_bytes_and_size(sample)
            finally:
                g.gst.gst_mini_object_unref(sample)
            if not raw or sw <= 0 or sh <= 0:
                continue
            payload = nv21_to_i420(raw, sw, sh) if raw_nv21 else raw
            if not payload:
                continue
            self.last_frame = payload
            self.last_fmt = fmt
            self.last_w = sw
            self.last_h = sh
            flags = CAM_FLAG_UYVY if fmt == "UYVY" else 0
            if not self.send_frame(ord("V"), sw, sh, payload, flags):
                break
            self.frames_sent += 1
            if self.frames_sent == 1:
                print(f"medroid-camd: first vf frame {sw}x{sh} {fmt} ({len(payload)} B)",
                      file=sys.stderr, flush=True)

    def _try_open(self, dev: int, src_w: int, src_h: int, w: int, h: int, fmt: str, flip: str) -> tuple[int, int, int, int, int]:
        need_conv = (flip != "none") or (fmt != "I420") or (src_w != w) or (src_h != h)
        if need_conv:
            flip_s = f"videoflip method={flip} ! " if flip != "none" else ""
            scale_s = f"videoscale method=0 ! " if (src_w != w or src_h != h or flip in ("clockwise", "counterclockwise", "upper-left-diagonal", "upper-right-diagonal")) else ""
            vf_tail = (
                f"{flip_s}videoconvert ! {scale_s}"
                f"video/x-raw,format={fmt},width={w},height={h} ! "
            )
        else:
            vf_tail = ""
        # async=false on both appsinks prevents imgsrc from blocking pipeline preroll.
        desc = (
            f"droidcamsrc name=cam camera-device={dev} mode=1 "
            f"cam.vfsrc ! video/x-raw,format=NV21,width={src_w},height={src_h} ! "
            f"queue leaky=downstream max-size-buffers=2 ! {vf_tail}"
            f"appsink name=vf drop=true max-buffers=2 sync=false async=false "
            f"cam.imgsrc ! image/jpeg ! "
            f"appsink name=img drop=true max-buffers=1 sync=false async=false"
        )
        pipe = self.gst.parse(desc)
        if not pipe:
            return (0, 0, 0, 0, 0)
        cam = self.gst.gst.gst_bin_get_by_name(pipe, b"cam")
        vf = self.gst.gst.gst_bin_get_by_name(pipe, b"vf")
        img = self.gst.gst.gst_bin_get_by_name(pipe, b"img")
        if not (cam and vf and img):
            for obj in (vf, img, cam, pipe):
                if obj:
                    self.gst.gst.gst_object_unref(obj)
            return (0, 0, 0, 0, 0)
        rc = self.gst.gst.gst_element_set_state(pipe, GST_STATE_PLAYING)
        st = ctypes.c_int(0)
        self.gst.gst.gst_element_get_state(pipe, ctypes.byref(st), None, 3 * GST_SECOND)
        if rc == 0 or st.value < GST_STATE_PLAYING:
            self.gst.gst.gst_element_set_state(pipe, GST_STATE_NULL)
            self.gst.gst.gst_element_get_state(pipe, ctypes.byref(st), None, 2 * GST_SECOND)
            for obj in (vf, img, cam, pipe):
                self.gst.gst.gst_object_unref(obj)
            return (0, 0, 0, 0, 0)
        return (pipe, cam, vf, img, st.value)

    def open_pipeline(self, dev: int, w: int, h: int, fmt: str = "I420") -> bool:
        dev = 1 if dev == 1 else 0
        fmt = "UYVY" if fmt.upper() == "UYVY" else "I420"
        w = max(160, min(1280, (w // 2) * 2 or 640))
        h = max(120, min(960, (h // 2) * 2 or 480))
        with self.pipe_lock:
            if self.pipe and self.dev == dev and self.w == w and self.h == h and self.fmt == fmt:
                return True
        self.stop_stream()
        flip = self.flip_front if dev == 1 else self.flip_rear
        wide = (w * 10 > h * 15)
        candidates = [(1280, 720), (640, 480)] if wide else [(640, 480)]
        pipe = cam = vf = img = st_val = 0
        chosen = (640, 480)
        for sw, sh in candidates:
            pipe, cam, vf, img, st_val = self._try_open(dev, sw, sh, w, h, fmt, flip)
            if pipe:
                chosen = (sw, sh)
                break
        if not pipe:
            print(f"medroid-camd: open dev={dev} {w}x{h} {fmt} failed", file=sys.stderr, flush=True)
            return False
        with self.pipe_lock:
            self.pipe = pipe
            self.cam = cam
            self.vf_sink = vf
            self.img_sink = img
            self.dev = dev
            self.w = w
            self.h = h
            self.fmt = fmt
            self.raw_nv21 = (flip == "none" and fmt == "I420" and chosen == (w, h))
            self.frames_sent = 0
        self.stop_ev.clear()
        self.vf_thread = threading.Thread(target=self._vf_loop, daemon=True)
        self.vf_thread.start()
        print(f"medroid-camd: opened dev={dev} src={chosen[0]}x{chosen[1]} out={w}x{h} {fmt} state={st_val} flip={flip}",
              file=sys.stderr, flush=True)
        return True

    def stop_stream(self) -> None:
        self.stop_ev.set()
        if self.vf_thread and self.vf_thread.is_alive():
            self.vf_thread.join(timeout=2.0)
        self.vf_thread = None
        self.close_pipeline()

    def _decode_jpeg(self, jpeg: bytes, cw: int, ch: int, flip: str, fmt: str) -> tuple[bytes, int, int]:
        g = self.gst
        flip_s = f"videoflip method={flip} ! " if flip != "none" else ""
        scale_s = f"videoscale ! video/x-raw,width={cw},height={ch} ! " if (cw > 0 and ch > 0) else ""
        desc = (
            f"appsrc name=src caps=image/jpeg ! jpegdec ! {flip_s}"
            f"{scale_s}videoconvert ! video/x-raw,format={fmt} ! "
            f"appsink name=sink sync=false async=false max-buffers=1"
        )
        p = g.parse(desc)
        if not p:
            return b"", 0, 0
        src = g.gst.gst_bin_get_by_name(p, b"src")
        sink = g.gst.gst_bin_get_by_name(p, b"sink")
        try:
            if not (src and sink):
                return b"", 0, 0
            g.gst.gst_element_set_state(p, GST_STATE_PLAYING)
            buf = g.gst.gst_buffer_new_allocate(None, len(jpeg), None)
            if not buf:
                return b"", 0, 0
            mi = _GstMapInfo()
            if g.gst.gst_buffer_map(buf, ctypes.byref(mi), GST_MAP_WRITE):
                ctypes.memmove(mi.data, jpeg, len(jpeg))
                g.gst.gst_buffer_unmap(buf, ctypes.byref(mi))
            else:
                g.gst.gst_mini_object_unref(buf)
                return b"", 0, 0
            g.app.gst_app_src_push_buffer(src, buf)  # takes ownership
            g.app.gst_app_src_end_of_stream(src)
            sample = g.app.gst_app_sink_try_pull_sample(sink, 3 * GST_SECOND)
            if not sample:
                return b"", 0, 0
            try:
                return g.sample_bytes_and_size(sample)
            finally:
                g.gst.gst_mini_object_unref(sample)
        finally:
            g.gst.gst_element_set_state(p, GST_STATE_NULL)
            for obj in (src, sink, p):
                if obj:
                    g.gst.gst_object_unref(obj)

    def capture(self, cw: int, ch: int, fmt: str = "I420") -> None:
        fmt = "UYVY" if fmt.upper() == "UYVY" else "I420"
        flags = CAM_FLAG_UYVY if fmt == "UYVY" else 0
        cw = max(0, min(2048, (cw // 2) * 2))
        ch = max(0, min(1536, (ch // 2) * 2))
        with self.pipe_lock:
            cam = self.cam
            img_sink = self.img_sink
            flip = self.flip_front if self.dev == 1 else self.flip_rear
        if not (cam and img_sink):
            self.send_frame(ord("E"), 0, 0, b"")
            return
        # Drain any stale still sample before triggering a new capture.
        while True:
            stale = self.gst.app.gst_app_sink_try_pull_sample(img_sink, 0)
            if not stale:
                break
            self.gst.gst.gst_mini_object_unref(stale)
        t0 = time.monotonic()
        self.gst.gobj.g_signal_emit_by_name(cam, b"start-capture")
        sample = self.gst.app.gst_app_sink_try_pull_sample(img_sink, 4 * GST_SECOND)
        self.gst.gobj.g_signal_emit_by_name(cam, b"stop-capture")
        if sample:
            try:
                jpeg, _, _ = self.gst.sample_bytes_and_size(sample)
            finally:
                self.gst.gst.gst_mini_object_unref(sample)
            if jpeg:
                tw, th = (cw or 1280), (ch or 720)
                raw, ow, oh = self._decode_jpeg(jpeg, tw, th, flip, fmt)
                if raw and ow > 0 and oh > 0:
                    dt = time.monotonic() - t0
                    print(f"medroid-camd: capture jpeg={len(jpeg)}B -> {fmt} {ow}x{oh} ({dt:.2f}s)",
                          file=sys.stderr, flush=True)
                    self.send_frame(ord("C"), ow, oh, raw, flags)
                    return
        # Fallback to latest viewfinder frame if ISP JPEG timed out.
        if self.last_frame and self.last_w > 0 and self.last_h > 0:
            if fmt == "UYVY" and self.last_fmt == "UYVY":
                fb = self.last_frame
            elif fmt == "I420":
                fb = uyvy_to_i420(self.last_frame, self.last_w, self.last_h) if self.last_fmt == "UYVY" else self.last_frame
            else:
                fb = b""
            if fb:
                print(f"medroid-camd: capture fallback vf {self.last_w}x{self.last_h} {fmt}",
                      file=sys.stderr, flush=True)
                self.send_frame(ord("C"), self.last_w, self.last_h, fb, flags)
                return
        self.send_frame(ord("E"), 0, 0, b"")

    def set_prop(self, key: str, val: str) -> None:
        if key == "flip-rear" and val in _SAFE_FLIPS:
            self.flip_rear = val
            return
        if key == "flip-front" and val in _SAFE_FLIPS:
            self.flip_front = val
            return
        with self.pipe_lock:
            cam = self.cam
            if not cam:
                return
            try:
                if key == "video-torch":
                    self.gst.set_int(cam, b"video-torch", 1 if val in ("1", "true", "on") else 0)
                elif key == "zoom":
                    z = max(1.0, min(8.0, float(val)))
                    self.gst.set_float(cam, b"zoom", z)
            except (ValueError, OSError):
                pass


def main() -> int:
    ap = argparse.ArgumentParser(description="umeego on-demand host camera daemon")
    ap.add_argument("--sock", required=True, help="AF_UNIX stream socket path")
    args = ap.parse_args()

    sock_path = Path(args.sock)
    try:
        sock_path.unlink()
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    os.chmod(str(sock_path), 0o600)
    srv.listen(4)
    srv.settimeout(0.5)

    stop_flag = [False]
    release_flag = [False]

    def on_term(_s, _f):
        stop_flag[0] = True

    def on_release(_s, _f):
        release_flag[0] = True

    signal.signal(signal.SIGINT, on_term)
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGUSR1, on_release)

    gst_holder: list[_Gst | None] = [None]
    print(f"medroid-camd: listening on {sock_path}", file=sys.stderr, flush=True)

    try:
        while not stop_flag[0]:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                release_flag[0] = False
                continue
            except OSError:
                break

            release_flag[0] = False
            sess: CameraSession | None = None
            buf = b""
            try:
                while not stop_flag[0] and not release_flag[0]:
                    r, _, _ = select.select([conn], [], [], 0.25)
                    if not r:
                        continue
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        cmd = line.decode("ascii", errors="ignore").strip()
                        if not cmd:
                            continue
                        parts = cmd.split()
                        op = parts[0].upper()
                        if op in ("OPEN", "SWITCH"):
                            dev = int(parts[1]) if len(parts) > 1 else 0
                            w = int(parts[2]) if len(parts) > 2 else 640
                            h = int(parts[3]) if len(parts) > 3 else 480
                            fmt = parts[4].upper() if len(parts) > 4 else "I420"
                            if gst_holder[0] is None:
                                try:
                                    gst_holder[0] = _Gst()
                                except OSError as exc:
                                    print(f"medroid-camd: GStreamer unavailable: {exc}",
                                          file=sys.stderr, flush=True)
                                    conn.sendall(struct.pack(HDR_FMT, ord("E"), 0, 0, 0, 0, 0))
                                    continue
                            if sess is None:
                                sess = CameraSession(gst_holder[0], conn)
                            if not sess.open_pipeline(dev, w, h, fmt):
                                sess.send_frame(ord("E"), 0, 0, b"")
                        elif op == "CAPTURE" and sess is not None:
                            cw = int(parts[1]) if len(parts) > 1 else 1280
                            ch = int(parts[2]) if len(parts) > 2 else 720
                            cfmt = parts[3].upper() if len(parts) > 3 else "I420"
                            threading.Thread(target=sess.capture, args=(cw, ch, cfmt), daemon=True).start()
                        elif op == "SET" and sess is not None and len(parts) > 1 and "=" in parts[1]:
                            k, v = parts[1].split("=", 1)
                            sess.set_prop(k, v)
                        elif op == "CLOSE" and sess is not None:
                            sess.stop_stream()
            except (OSError, ValueError):
                pass
            finally:
                if sess is not None:
                    sess.stop_stream()
                try:
                    conn.close()
                except OSError:
                    pass
    finally:
        try:
            srv.close()
        except OSError:
            pass
        try:
            sock_path.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
