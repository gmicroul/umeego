#!/usr/bin/env python3
"""umeego native AArch32 launcher for Ubuntu Touch (zero QEMU, zero root).

Coordinates:
1. medroid-viewer (Wayland + libhybris Adreno GLES2 + qt_extended_surface)
2. Xvfb (64-bit host X11 server, 1014x480x24)
3. medroid-x11-bridge (XDamage + MIT-SHM -> medroid_shm, QMP-compat -> XTest)
4. Optional medroid-glesd (64-bit host GLES2 daemon on libn00_hybris_egl.so)
5. Unprivileged user+mount+pid namespace running genuine PR1.3 ARMv7 binaries
   directly on the host Linux aarch64 kernel (CONFIG_COMPAT).
"""
from __future__ import annotations

import argparse
import ctypes
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path


def find_child_pidns(unshare_pid: int) -> str | None:
    """unshare -p -f stays in the host PID ns and forks the container init child."""
    try:
        mine = os.readlink("/proc/self/ns/pid")
    except OSError:
        return None
    try:
        own = os.readlink(f"/proc/{unshare_pid}/ns/pid")
        if own != mine:
            return own
    except OSError:
        return None
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            st = Path(f"/proc/{name}/status").read_text(encoding="ascii", errors="ignore")
        except OSError:
            continue
        for line in st.splitlines():
            if line.startswith("PPid:"):
                if line.split()[1] == str(unshare_pid):
                    try:
                        ns = os.readlink(f"/proc/{name}/ns/pid")
                        if ns != mine:
                            return ns
                    except OSError:
                        pass
                break
    return None


def pidns_members(root_pid: int) -> list[int]:
    """Return all host PIDs currently sharing the container PID namespace."""
    target = find_child_pidns(root_pid)
    if not target:
        return []
    out: list[int] = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            if os.readlink(f"/proc/{pid}/ns/pid") == target:
                out.append(pid)
        except OSError:
            pass
    return out


def signal_guest_tree(root_pid: int, sig: int, saved: list[int] | None = None) -> list[int]:
    pids = saved if saved is not None else pidns_members(root_pid)
    if not pids:
        return []
    # For SIGSTOP, freeze children before init; for SIGCONT, resume init first.
    ordered = sorted(pids, reverse=(sig == signal.SIGSTOP))
    signaled: list[int] = []
    for pid in ordered:
        try:
            os.kill(pid, sig)
            signaled.append(pid)
        except OSError:
            pass
    return signaled


def x11_socket_ready(disp_num: int) -> bool:
    fs_path = Path(f"/tmp/.X11-unix/X{disp_num}")
    if fs_path.exists():
        return True
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.1)
            s.connect(f"\0/tmp/.X11-unix/X{disp_num}".encode("ascii"))
            return True
    except OSError:
        return False


def find_free_display(preferred: int = 9) -> int:
    for d in [preferred, 19, 29, 39]:
        if not Path(f"/tmp/.X{d}-lock").exists() and not x11_socket_ready(d):
            return d
    return preferred


_SAFE_EVENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class _DBusIter(ctypes.Structure):
    _fields_ = [("dummy", ctypes.c_void_p * 16)]


class HostDbusBridge:
    """Zero-fork persistent system D-Bus client for host ngfd and sensorfw."""

    DBUS_BUS_SYSTEM = 1
    _ORIENT_MAP = {
        1: b"left\n",    # PoseData::LeftUp
        2: b"right\n",   # PoseData::RightUp
        3: b"bottom\n",  # PoseData::BottomUp
        4: b"top\n",     # PoseData::BottomDown
    }

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lib = None
        self._conn = None
        self._err_logged = False
        self._init_dbus()

    def _init_dbus(self) -> None:
        lib = None
        for lib_name in (
            "/usr/lib64/libdbus-1.so.3",
            "/usr/lib/aarch64-linux-gnu/libdbus-1.so.3",
            "libdbus-1.so.3",
        ):
            try:
                lib = ctypes.CDLL(lib_name)
                break
            except OSError:
                continue
        if lib is None:
            print("medroid-native: libdbus unavailable", file=sys.stderr, flush=True)
            return
        lib.dbus_threads_init_default.restype = ctypes.c_int
        lib.dbus_error_init.argtypes = [ctypes.c_void_p]
        lib.dbus_error_free.argtypes = [ctypes.c_void_p]
        lib.dbus_bus_get_private.argtypes = [ctypes.c_int, ctypes.c_void_p]
        lib.dbus_bus_get_private.restype = ctypes.c_void_p
        lib.dbus_connection_open_private.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        lib.dbus_connection_open_private.restype = ctypes.c_void_p
        lib.dbus_bus_register.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.dbus_bus_register.restype = ctypes.c_int
        lib.dbus_bus_request_name.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_void_p]
        lib.dbus_bus_request_name.restype = ctypes.c_int
        lib.dbus_connection_read_write.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.dbus_connection_read_write.restype = ctypes.c_int
        lib.dbus_connection_pop_message.argtypes = [ctypes.c_void_p]
        lib.dbus_connection_pop_message.restype = ctypes.c_void_p
        lib.dbus_message_new_method_return.argtypes = [ctypes.c_void_p]
        lib.dbus_message_new_method_return.restype = ctypes.c_void_p
        lib.dbus_message_get_type.argtypes = [ctypes.c_void_p]
        lib.dbus_message_get_type.restype = ctypes.c_int
        lib.dbus_message_get_path.argtypes = [ctypes.c_void_p]
        lib.dbus_message_get_path.restype = ctypes.c_char_p
        lib.dbus_message_get_interface.argtypes = [ctypes.c_void_p]
        lib.dbus_message_get_interface.restype = ctypes.c_char_p
        lib.dbus_message_get_member.argtypes = [ctypes.c_void_p]
        lib.dbus_message_get_member.restype = ctypes.c_char_p
        lib.dbus_message_get_sender.argtypes = [ctypes.c_void_p]
        lib.dbus_message_get_sender.restype = ctypes.c_char_p
        lib.dbus_message_get_no_reply.argtypes = [ctypes.c_void_p]
        lib.dbus_message_get_no_reply.restype = ctypes.c_int
        lib.dbus_connection_set_exit_on_disconnect.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.dbus_connection_close.argtypes = [ctypes.c_void_p]
        lib.dbus_connection_unref.argtypes = [ctypes.c_void_p]
        lib.dbus_connection_send.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        lib.dbus_connection_send.restype = ctypes.c_int
        lib.dbus_connection_flush.argtypes = [ctypes.c_void_p]
        lib.dbus_connection_send_with_reply_and_block.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
        ]
        lib.dbus_connection_send_with_reply_and_block.restype = ctypes.c_void_p
        lib.dbus_message_new_method_call.argtypes = [
            ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
        ]
        lib.dbus_message_new_method_call.restype = ctypes.c_void_p
        lib.dbus_message_set_no_reply.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.dbus_message_unref.argtypes = [ctypes.c_void_p]
        lib.dbus_message_iter_init_append.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.dbus_message_iter_append_basic.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.dbus_message_iter_open_container.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p,
        ]
        lib.dbus_message_iter_close_container.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.dbus_message_iter_init.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.dbus_message_iter_init.restype = ctypes.c_int
        lib.dbus_message_iter_get_arg_type.argtypes = [ctypes.c_void_p]
        lib.dbus_message_iter_get_arg_type.restype = ctypes.c_int
        lib.dbus_message_iter_recurse.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.dbus_message_iter_next.argtypes = [ctypes.c_void_p]
        lib.dbus_message_iter_next.restype = ctypes.c_int
        lib.dbus_message_iter_get_basic.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

        lib.dbus_threads_init_default()
        err = ctypes.create_string_buffer(64)
        lib.dbus_error_init(err)
        conn = lib.dbus_bus_get_private(self.DBUS_BUS_SYSTEM, err)
        if not conn:
            msg = ctypes.c_char_p.from_buffer(err, 8).value
            print(f"medroid-native: system dbus connect failed: {msg}", file=sys.stderr, flush=True)
            lib.dbus_error_free(err)
            return
        lib.dbus_connection_set_exit_on_disconnect(conn, 0)
        self._lib = lib
        self._conn = conn

    @property
    def connected(self) -> bool:
        return self._conn is not None

    def play_ngf(self, event: str, wait_reply: bool = False) -> int:
        with self._lock:
            lib, conn = self._lib, self._conn
            if not lib or not conn:
                return 0
            msg = lib.dbus_message_new_method_call(
                b"com.nokia.NonGraphicFeedback1.Backend",
                b"/com/nokia/NonGraphicFeedback1",
                b"com.nokia.NonGraphicFeedback1",
                b"Play",
            )
            if not msg:
                return 0
            try:
                it, sub = _DBusIter(), _DBusIter()
                lib.dbus_message_iter_init_append(msg, ctypes.byref(it))
                ev = ctypes.c_char_p(event.encode("ascii"))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("s"), ctypes.byref(ev))
                lib.dbus_message_iter_open_container(ctypes.byref(it), ord("a"), b"{sv}", ctypes.byref(sub))
                lib.dbus_message_iter_close_container(ctypes.byref(it), ctypes.byref(sub))
                if not wait_reply:
                    lib.dbus_message_set_no_reply(msg, 1)
                    ok = lib.dbus_connection_send(conn, msg, None)
                    lib.dbus_connection_flush(conn)
                    return 1 if ok else 0
                err = ctypes.create_string_buffer(64)
                lib.dbus_error_init(err)
                reply = lib.dbus_connection_send_with_reply_and_block(conn, msg, 500, err)
                if not reply:
                    if not self._err_logged:
                        m = ctypes.c_char_p.from_buffer(err, 8).value
                        print(f"medroid-native: ngfd Play({event}) error: {m}", file=sys.stderr, flush=True)
                        self._err_logged = True
                    lib.dbus_error_free(err)
                    return 0
                try:
                    rit = _DBusIter()
                    if lib.dbus_message_iter_init(reply, ctypes.byref(rit)):
                        if lib.dbus_message_iter_get_arg_type(ctypes.byref(rit)) == ord("u"):
                            eid = ctypes.c_uint32(0)
                            lib.dbus_message_iter_get_basic(ctypes.byref(rit), ctypes.byref(eid))
                            return int(eid.value)
                    return 0
                finally:
                    lib.dbus_message_unref(reply)
            finally:
                lib.dbus_message_unref(msg)

    def stop_ngf(self, event_id: int) -> None:
        if event_id <= 0:
            return
        with self._lock:
            lib, conn = self._lib, self._conn
            if not lib or not conn:
                return
            msg = lib.dbus_message_new_method_call(
                b"com.nokia.NonGraphicFeedback1.Backend",
                b"/com/nokia/NonGraphicFeedback1",
                b"com.nokia.NonGraphicFeedback1",
                b"Stop",
            )
            if not msg:
                return
            try:
                it = _DBusIter()
                lib.dbus_message_iter_init_append(msg, ctypes.byref(it))
                eid = ctypes.c_uint32(event_id)
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("u"), ctypes.byref(eid))
                lib.dbus_message_set_no_reply(msg, 1)
                lib.dbus_connection_send(conn, msg, None)
                lib.dbus_connection_flush(conn)
            finally:
                lib.dbus_message_unref(msg)

    def load_orientation_plugin(self) -> None:
        with self._lock:
            lib, conn = self._lib, self._conn
            if not lib or not conn:
                return
            msg = lib.dbus_message_new_method_call(
                b"com.nokia.SensorService",
                b"/SensorManager",
                b"local.SensorManager",
                b"loadPlugin",
            )
            if not msg:
                return
            try:
                it = _DBusIter()
                lib.dbus_message_iter_init_append(msg, ctypes.byref(it))
                name = ctypes.c_char_p(b"orientationsensor")
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("s"), ctypes.byref(name))
                err = ctypes.create_string_buffer(64)
                lib.dbus_error_init(err)
                reply = lib.dbus_connection_send_with_reply_and_block(conn, msg, 500, err)
                if reply:
                    lib.dbus_message_unref(reply)
                else:
                    lib.dbus_error_free(err)
            finally:
                lib.dbus_message_unref(msg)

    def read_orientation_edge(self) -> bytes | None:
        with self._lock:
            lib, conn = self._lib, self._conn
            if not lib or not conn:
                return None
            msg = lib.dbus_message_new_method_call(
                b"com.nokia.SensorService",
                b"/SensorManager/orientationsensor",
                b"local.OrientationSensor",
                b"orientation",
            )
            if not msg:
                return None
            try:
                err = ctypes.create_string_buffer(64)
                lib.dbus_error_init(err)
                reply = lib.dbus_connection_send_with_reply_and_block(conn, msg, 300, err)
                if not reply:
                    lib.dbus_error_free(err)
                    return None
                try:
                    it, sub = _DBusIter(), _DBusIter()
                    if not lib.dbus_message_iter_init(reply, ctypes.byref(it)):
                        return None
                    if lib.dbus_message_iter_get_arg_type(ctypes.byref(it)) != ord("r"):
                        return None
                    lib.dbus_message_iter_recurse(ctypes.byref(it), ctypes.byref(sub))
                    if lib.dbus_message_iter_get_arg_type(ctypes.byref(sub)) != ord("t"):
                        return None
                    if not lib.dbus_message_iter_next(ctypes.byref(sub)):
                        return None
                    if lib.dbus_message_iter_get_arg_type(ctypes.byref(sub)) != ord("u"):
                        return None
                    val = ctypes.c_uint32(0)
                    lib.dbus_message_iter_get_basic(ctypes.byref(sub), ctypes.byref(val))
                    return self._ORIENT_MAP.get(int(val.value))
                finally:
                    lib.dbus_message_unref(reply)
            finally:
                lib.dbus_message_unref(msg)

    @property
    def lib(self):
        return self._lib

    def close(self) -> None:
        with self._lock:
            if self._lib and self._conn:
                self._lib.dbus_connection_close(self._conn)
                self._lib.dbus_connection_unref(self._conn)
                self._conn = None


def run_guest_resource_manager(lib, sysbus_sock: Path, stop_ev: threading.Event) -> None:
    """Serve org.maemo.resource.manager on the guest system bus (libresource 0.0.18).

    Harmattan's sound settings preview, music/video players, and camera-ui wait
    for resourcesGranted() from OHM's resource manager before playing audio or
    activating streams. Granting registered resource sets immediately unblocks
    playback without running full OHM inside the container.
    """
    while not stop_ev.is_set() and not sysbus_sock.exists():
        stop_ev.wait(0.05)
    if stop_ev.is_set():
        return
    err = ctypes.create_string_buffer(64)
    addr = f"unix:path={sysbus_sock}".encode("utf-8")
    conn = None
    for _ in range(40):
        if stop_ev.is_set():
            return
        lib.dbus_error_init(err)
        conn = lib.dbus_connection_open_private(addr, err)
        if conn:
            break
        lib.dbus_error_free(err)
        stop_ev.wait(0.05)
    if not conn:
        print("medroid-native: resource-mgr failed to connect to guest sysbus", file=sys.stderr, flush=True)
        return
    lib.dbus_connection_set_exit_on_disconnect(conn, 0)
    try:
        lib.dbus_error_init(err)
        if not lib.dbus_bus_register(conn, err):
            m = ctypes.c_char_p.from_buffer(err, 8).value
            print(f"medroid-native: resource-mgr register failed: {m}", file=sys.stderr, flush=True)
            lib.dbus_error_free(err)
            return
        lib.dbus_error_init(err)
        # DBUS_NAME_FLAG_DO_NOT_QUEUE = 0x4
        rc = lib.dbus_bus_request_name(conn, b"org.maemo.resource.manager", 0x4, err)
        if rc < 0:
            lib.dbus_error_free(err)
            return
        print("medroid-native: resource-mgr ready (org.maemo.resource.manager)", file=sys.stderr, flush=True)

        sets: dict[tuple[bytes, int], int] = {}
        grants = 0

        def send_status(req_msg, rid: int, reqno: int) -> None:
            if lib.dbus_message_get_no_reply(req_msg):
                return
            rep = lib.dbus_message_new_method_return(req_msg)
            if not rep:
                return
            try:
                it = _DBusIter()
                lib.dbus_message_iter_init_append(rep, ctypes.byref(it))
                v_type = ctypes.c_int32(9)   # RESMSG_STATUS
                v_id = ctypes.c_uint32(rid)
                v_req = ctypes.c_uint32(reqno)
                v_err = ctypes.c_int32(0)
                v_str = ctypes.c_char_p(b"")
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("i"), ctypes.byref(v_type))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("u"), ctypes.byref(v_id))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("u"), ctypes.byref(v_req))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("i"), ctypes.byref(v_err))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("s"), ctypes.byref(v_str))
                lib.dbus_connection_send(conn, rep, None)
            finally:
                lib.dbus_message_unref(rep)

        def send_grant(sender: bytes, rid: int, reqno: int, resrc: int) -> None:
            cpath = f"/org/maemo/resource/client{rid}".encode("ascii")
            gm = lib.dbus_message_new_method_call(sender, cpath, b"org.maemo.resource.client", b"grant")
            if not gm:
                return
            try:
                lib.dbus_message_set_no_reply(gm, 1)
                it = _DBusIter()
                lib.dbus_message_iter_init_append(gm, ctypes.byref(it))
                v_type = ctypes.c_int32(5)   # RESMSG_GRANT
                v_id = ctypes.c_uint32(rid)
                v_req = ctypes.c_uint32(reqno)
                v_res = ctypes.c_uint32(resrc)
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("i"), ctypes.byref(v_type))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("u"), ctypes.byref(v_id))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("u"), ctypes.byref(v_req))
                lib.dbus_message_iter_append_basic(ctypes.byref(it), ord("u"), ctypes.byref(v_res))
                lib.dbus_connection_send(conn, gm, None)
            finally:
                lib.dbus_message_unref(gm)

        def read_u32_or_i32(it_ref) -> int | None:
            t = lib.dbus_message_iter_get_arg_type(it_ref)
            if t == ord("i"):
                v = ctypes.c_int32(0)
                lib.dbus_message_iter_get_basic(it_ref, ctypes.byref(v))
                return int(v.value)
            if t == ord("u"):
                v = ctypes.c_uint32(0)
                lib.dbus_message_iter_get_basic(it_ref, ctypes.byref(v))
                return int(v.value)
            return None

        while not stop_ev.is_set():
            if not lib.dbus_connection_read_write(conn, 250):
                break
            while not stop_ev.is_set():
                msg = lib.dbus_connection_pop_message(conn)
                if not msg:
                    break
                try:
                    if lib.dbus_message_get_type(msg) != 1:  # DBUS_MESSAGE_TYPE_METHOD_CALL
                        continue
                    iface = lib.dbus_message_get_interface(msg) or b""
                    member = lib.dbus_message_get_member(msg) or b""
                    sender = lib.dbus_message_get_sender(msg) or b""
                    if iface != b"org.maemo.resource.manager" or not sender:
                        continue
                    it = _DBusIter()
                    if not lib.dbus_message_iter_init(msg, ctypes.byref(it)):
                        continue
                    mtype = read_u32_or_i32(ctypes.byref(it))
                    if mtype is None or not lib.dbus_message_iter_next(ctypes.byref(it)):
                        continue
                    rid = read_u32_or_i32(ctypes.byref(it))
                    if rid is None or not lib.dbus_message_iter_next(ctypes.byref(it)):
                        continue
                    reqno = read_u32_or_i32(ctypes.byref(it))
                    if reqno is None:
                        continue
                    arg4 = 0
                    if lib.dbus_message_iter_next(ctypes.byref(it)):
                        v4 = read_u32_or_i32(ctypes.byref(it))
                        if v4 is not None:
                            arg4 = v4 & 0xffffffff

                    key = (sender, rid)
                    if member in (b"register", b"update"):
                        if len(sets) >= 512 and key not in sets:
                            sets.pop(next(iter(sets)))
                        sets[key] = arg4
                        send_status(msg, rid, reqno)
                    elif member == b"unregister":
                        sets.pop(key, None)
                        send_status(msg, rid, reqno)
                    elif member == b"acquire":
                        resrc = sets.get(key, 0)
                        send_status(msg, rid, reqno)
                        send_grant(sender, rid, reqno, resrc)
                        grants += 1
                        if grants <= 10 or grants % 25 == 0:
                            print(f"medroid-native: resource grant id={rid} mask=0x{resrc:x} count={grants}",
                                  file=sys.stderr, flush=True)
                    elif member == b"release":
                        send_status(msg, rid, reqno)
                        send_grant(sender, rid, reqno, 0)
                    elif member in (b"audio", b"video"):
                        send_status(msg, rid, reqno)
                    else:
                        send_status(msg, rid, reqno)
                    lib.dbus_connection_flush(conn)
                finally:
                    lib.dbus_message_unref(msg)
    finally:
        lib.dbus_connection_close(conn)
        lib.dbus_connection_unref(conn)


def query_connman_status() -> str:
    """Query host ConnMan state/services and return a compact key=value block."""
    offline = 0
    state = "disconnected"
    net_type = ""
    name = ""
    strength = 0
    try:
        r = subprocess.run(
            ["dbus-send", "--system", "--print-reply", "--dest=net.connman",
             "/", "net.connman.Manager.GetProperties"],
            capture_output=True, text=True, timeout=2,
        )
        if r.returncode == 0:
            m = re.search(r'"OfflineMode"\s+variant\s+boolean\s+(true|false)', r.stdout)
            if m and m.group(1) == "true":
                offline = 1
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        r = subprocess.run(
            ["dbus-send", "--system", "--print-reply", "--dest=net.connman",
             "/", "net.connman.Manager.GetServices"],
            capture_output=True, text=True, timeout=2,
        )
        if r.returncode == 0:
            best_rank = 0
            for block in r.stdout.split("object path \"/net/connman/service/")[1:]:
                ms = re.search(r'"State"\s+variant\s+string\s+"([^"]+)"', block)
                mt = re.search(r'"Type"\s+variant\s+string\s+"([^"]+)"', block)
                if not ms or not mt:
                    continue
                st = ms.group(1)
                if st in ("online", "ready"):
                    rank, mapped_st = 2, "connected"
                elif st in ("association", "configuration", "login"):
                    rank, mapped_st = 1, "connecting"
                else:
                    continue
                if rank <= best_rank:
                    continue
                best_rank = rank
                state = mapped_st
                raw_t = mt.group(1)
                net_type = {"wifi": "WLAN", "cellular": "GPRS"}.get(raw_t, raw_t)
                mn = re.search(r'"Name"\s+variant\s+string\s+"([^"\r\n]*)"', block)
                name = mn.group(1) if mn else ""
                mstr = re.search(r'"Strength"\s+variant\s+byte\s+(\d+)', block)
                strength = min(100, int(mstr.group(1))) if mstr else (100 if net_type == "ethernet" else 0)
                if rank == 2:
                    break
    except (OSError, subprocess.SubprocessError):
        pass
    return f"offline={offline}\nstate={state}\ntype={net_type}\nname={name}\nstrength={strength}\n"


def write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, text.encode("utf-8", errors="replace"))
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


def _decode_png_rgba(data: bytes) -> tuple[int, int, bytes] | None:
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    w = h = bd = ct = 0
    idat = bytearray()
    plte = b""
    trns = b""
    while pos + 12 <= len(data):
        ln, tag = struct.unpack_from(">I4s", data, pos)
        if pos + 12 + ln > len(data):
            return None
        chunk = data[pos + 8 : pos + 8 + ln]
        pos += 12 + ln
        if tag == b"IHDR":
            if ln != 13:
                return None
            w, h, bd, ct, comp, flt, inter = struct.unpack(">IIBBBBB", chunk)
            if comp != 0 or flt != 0 or inter != 0 or bd != 8 or w <= 0 or h <= 0 or w > 512 or h > 512:
                return None
        elif tag == b"IDAT":
            idat.extend(chunk)
        elif tag == b"PLTE":
            plte = chunk
        elif tag == b"tRNS":
            trns = chunk
        elif tag == b"IEND":
            break
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ct)
    if not bpp or not idat:
        return None
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    stride = w * bpp
    if len(raw) < h * (stride + 1):
        return None
    out = bytearray(h * stride)
    idx = 0
    for y in range(h):
        ft = raw[idx]
        idx += 1
        row_off = y * stride
        prev_off = row_off - stride
        for x in range(stride):
            v = raw[idx]
            idx += 1
            a = out[row_off + x - bpp] if x >= bpp else 0
            b = out[prev_off + x] if y > 0 else 0
            c = out[prev_off + x - bpp] if (y > 0 and x >= bpp) else 0
            if ft == 0:
                out[row_off + x] = v
            elif ft == 1:
                out[row_off + x] = (v + a) & 0xFF
            elif ft == 2:
                out[row_off + x] = (v + b) & 0xFF
            elif ft == 3:
                out[row_off + x] = (v + ((a + b) >> 1)) & 0xFF
            elif ft == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                out[row_off + x] = (v + pr) & 0xFF
            else:
                return None
    if ct == 6:
        return w, h, bytes(out)
    rgba = bytearray(w * h * 4)
    if ct == 2:
        for k in range(w * h):
            rgba[k * 4 : k * 4 + 3] = out[k * 3 : k * 3 + 3]
            rgba[k * 4 + 3] = 255
    elif ct == 4:
        for k in range(w * h):
            g, a = out[k * 2], out[k * 2 + 1]
            rgba[k * 4 : k * 4 + 4] = bytes((g, g, g, a))
    elif ct == 0:
        for k in range(w * h):
            g = out[k]
            rgba[k * 4 : k * 4 + 4] = bytes((g, g, g, 255))
    elif ct == 3:
        for k in range(w * h):
            pi = out[k]
            if pi * 3 + 3 <= len(plte):
                rgba[k * 4 : k * 4 + 3] = plte[pi * 3 : pi * 3 + 3]
            rgba[k * 4 + 3] = trns[pi] if pi < len(trns) else 255
    return w, h, bytes(rgba)


def build_ubuntu_touch_icon(out_path: Path) -> bool:
    """Stage the bundled Ubuntu Touch return icon for the guest desktop."""
    src = Path(__file__).resolve().parent.parent / "guest-overlay/sailfish-exit.png"
    if not src.is_file():
        return False
    try:
        shutil.copyfile(src, out_path)
        return True
    except OSError:
        return False


_DEFAULT_MCOMP_CONF = """[General]
startup-anim-duration=200
crossfade-duration=250
switcher-keysym=BackSpace
ping-interval-ms=5000
hung-dialog-reappear-ms=30000
damages-for-starting-anim=2
damage-timeout-ms=500
expect-resize-timeout-ms=800
splash-timeout-ms=15000
default-current-window-angle=270
lockscreen-map-timeout-ms=1000
default-statusbar-height=36
default-desktop-angle=270
close-timeout-ms=5000
sheet-anim-duration=350
chained-anim-duration=500
callui-anim-duration=400
home-zoom=0.8
home-dim=0.6
swipe-duration=300
swipe-threshold=10
cancel-short-edge-swipe=0.5
cancel-long-edge-swipe=0.25
quick-launch-bar-timeout-ms=100
quick-launch-bar-animation-ms=300
quick-launch-bar-panel-zoom=1.6
quick-launch-bar-app-dim=0.4
quick-launch-bar-panel-opacity=0.6
quick-launch-bar-open-threshold=60
quick-launch-bar-swipe-down-threshold=20
"""


def resolve_default_data_dir(home: Path) -> Path:
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local/share"))
    primary = xdg_data / "umeego"
    if (primary / "rootfs/lib/ld-linux.so.3").exists():
        return primary
    for legacy in (xdg_data / "medroid", xdg_data / "harbour-medroid", home / ".local/share/medroid"):
        if (legacy / "rootfs/lib/ld-linux.so.3").exists():
            return legacy
    return primary


def detect_battery_dir() -> Path | None:
    ps = Path("/sys/class/power_supply")
    if not ps.is_dir():
        return None
    preferred = ps / "battery"
    if (preferred / "capacity").is_file() and os.access(preferred / "capacity", os.R_OK):
        return preferred
    try:
        for entry in sorted(ps.iterdir()):
            tfile = entry / "type"
            cap = entry / "capacity"
            if not (tfile.is_file() and cap.is_file() and os.access(cap, os.R_OK)):
                continue
            try:
                if tfile.read_text(encoding="ascii", errors="ignore").strip().lower() == "battery":
                    return entry
            except OSError:
                continue
    except OSError:
        pass
    return None


def detect_pulse_sink() -> str:
    pactl = shutil.which("pactl")
    if not pactl:
        return "sink.primary_output"
    try:
        r = subprocess.run([pactl, "list", "short", "sinks"], capture_output=True, text=True, timeout=2)
        if r.returncode == 0:
            sinks = [ln.split("\t")[1] for ln in r.stdout.splitlines() if len(ln.split("\t")) >= 2]
            if "sink.primary_output" in sinks:
                return "sink.primary_output"
            for s in sinks:
                if s and "null" not in s:
                    return s
    except (OSError, subprocess.SubprocessError):
        pass
    return "sink.primary_output"


def detect_wayland_display(xdg_rt: Path) -> str:
    if (xdg_rt / "wayland-0").exists():
        return "wayland-0"
    return "../../display/wayland-0"


def detect_egl_platform() -> str:
    override = os.environ.get("MEDROID_EGL_PLATFORM", "").strip()
    if override:
        return override
    if any(Path(p).exists() for p in (
        "/usr/lib64/libhybris-common.so.1",
        "/usr/lib/aarch64-linux-gnu/libhybris-common.so.1",
        "/lib/aarch64-linux-gnu/libhybris-common.so.1",
    )):
        return "null"
    return "surfaceless"


HOST_GESTURE_SCHEMA = "com.lomiri.Shell"
HOST_GESTURE_LOCK = {
    "edge-drag-width": "0",
    "enable-indicator-menu": "false",
}


def _gsettings_env(xdg_rt: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", str(xdg_rt))
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={xdg_rt}/bus")
    return env


def _gsettings_get(env: dict[str, str], key: str) -> str | None:
    try:
        r = subprocess.run(
            ["gsettings", "get", HOST_GESTURE_SCHEMA, key],
            env=env, capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    value = r.stdout.strip()
    if value.startswith("uint32 "):
        value = value.split(None, 1)[1]
    return value


def _gsettings_set(env: dict[str, str], key: str, value: str) -> bool:
    try:
        r = subprocess.run(
            ["gsettings", "set", HOST_GESTURE_SCHEMA, key, str(value)],
            env=env, capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def lock_host_gestures(rt_dir: Path, xdg_rt: Path) -> dict[str, str] | None:
    if not shutil.which("gsettings"):
        return None
    env = _gsettings_env(xdg_rt)
    state_path = rt_dir / "gesture-lock.json"
    if state_path.exists():
        try:
            stale = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stale = {}
        for key, value in stale.items():
            if key in HOST_GESTURE_LOCK:
                _gsettings_set(env, key, value)
        try:
            state_path.unlink()
        except OSError:
            pass
    saved: dict[str, str] = {}
    for key in HOST_GESTURE_LOCK:
        old = _gsettings_get(env, key)
        if old is not None:
            saved[key] = old
    if not saved:
        return None
    try:
        state_path.write_text(json.dumps(saved), encoding="utf-8")
    except OSError:
        pass
    for key in saved:
        _gsettings_set(env, key, HOST_GESTURE_LOCK[key])
    print(f"medroid-native: host gestures locked (saved={saved})", file=sys.stderr, flush=True)
    return saved


def restore_host_gestures(rt_dir: Path, xdg_rt: Path, saved: dict[str, str] | None) -> None:
    state_path = rt_dir / "gesture-lock.json"
    if not saved:
        try:
            state_path.unlink()
        except OSError:
            pass
        return
    env = _gsettings_env(xdg_rt)
    for key, old in saved.items():
        current = _gsettings_get(env, key)
        if current is not None and current == HOST_GESTURE_LOCK.get(key):
            _gsettings_set(env, key, old)
    try:
        state_path.unlink()
    except OSError:
        pass
    print(f"medroid-native: host gestures restored (saved={saved})", file=sys.stderr, flush=True)


def main() -> int:
    home = Path.home()
    base = resolve_default_data_dir(home)
    bin_dir = Path(__file__).resolve().parent
    install_root = bin_dir.parent
    x11_lib = bin_dir / "x11lib"
    xkb_dir = install_root / "share/X11/xkb"
    default_boot = install_root / "guest/medroid-native-boot.sh"
    # Keep viewer WM_CLASS distinct from umeego so tapping the umeego desktop
    # icon always opens the Lomiri manager/settings UI while MeeGo runs.
    default_wm_class = "umeego-viewer"

    ap = argparse.ArgumentParser(description="Launch MeeGo Harmattan PR1.3 natively (AArch32 userns)")
    ap.add_argument("--rootfs", default=str(base / "rootfs"))
    ap.add_argument("--viewer", default=str(bin_dir / "medroid-viewer"))
    ap.add_argument("--xvfb", default=str(bin_dir / "Xvfb"))
    ap.add_argument("--bridge", default=str(bin_dir / "medroid-x11-bridge"))
    ap.add_argument("--glesd", default=str(bin_dir / "medroid-glesd"))
    ap.add_argument("--camd", default=str(bin_dir / "medroid-camd.py"))
    ap.add_argument("--periphd", default=str(bin_dir / "medroid-periphd.py"))
    ap.add_argument("--boot-script", default=str(default_boot))
    ap.add_argument("--wm-class", default=default_wm_class)
    ap.add_argument("--lis3-map", default="")
    ap.add_argument("--cam-flip-rear", default="")
    ap.add_argument("--cam-flip-front", default="")
    ap.add_argument("--display", type=int, default=0, help="X display number (0 = auto, prefer 9)")
    ap.add_argument("--width", type=int, default=1014)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--rotate", type=int, default=270, choices=(0, 90, 180, 270))
    ap.add_argument("--touch-interval", type=int, default=8)
    ap.add_argument("--refresh-ms", type=int, default=10)
    ap.add_argument("--no-compositor", action="store_true")
    ap.add_argument("--minimal-ui", action="store_true")
    ap.add_argument("--no-im", action="store_true")
    ap.add_argument("--no-gesture-block", action="store_true")
    ap.add_argument("--no-auto-rotate", action="store_true")
    ap.add_argument("--no-feedback", action="store_true")
    ap.add_argument("--no-camera", action="store_true")
    ap.add_argument("--no-periph", action="store_true")
    ap.add_argument("--no-mt", action="store_true")
    ap.add_argument("--no-viewer", action="store_true", help="Headless Xvfb+guest (for diagnostics)")
    ap.add_argument("--log", action="store_true")
    ap.add_argument("--auto-exit", type=int, default=0)
    ap.add_argument("--guest-cmd", default="", help="Override /usr/local/sbin/medroid-native-boot")
    args = ap.parse_args()

    xdg_rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    rt_dir = xdg_rt / "medroid"
    rt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    lock_f = (rt_dir / "launcher.lock").open("a+")
    try:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("medroid-native: another instance is already running", file=sys.stderr, flush=True)
        return 0

    log_f = None
    if args.log:
        log_f = (rt_dir / "launcher.log").open("wb")
        os.dup2(log_f.fileno(), sys.stderr.fileno())

    rootfs = Path(args.rootfs)
    for label, p in (("rootfs", rootfs / "lib/ld-linux.so.3"),
                     ("xvfb", Path(args.xvfb)),
                     ("bridge", Path(args.bridge)),
                     ("boot-script", Path(args.boot_script))):
        if not p.exists():
            print(f"medroid-native: missing {label}: {p}", file=sys.stderr, flush=True)
            return 2
    if not args.no_viewer and not Path(args.viewer).is_file():
        print(f"medroid-native: missing viewer: {args.viewer}", file=sys.stderr, flush=True)
        return 2

    shm_path = Path("/dev/shm") / f"medroid-fb-{os.getuid()}.bin"
    mt_shm_path = Path("/dev/shm") / f"medroid-mt-{os.getuid()}.bin"
    notify_sock = rt_dir / "frame.sock"
    qmp_sock = rt_dir / "qmp.sock"
    ctl_sock = rt_dir / "ctl.sock"
    gles_sock = rt_dir / "gles.sock"
    cam_sock = rt_dir / "cam.sock"
    feedback_sock = rt_dir / "feedback.sock"
    ts_fifo = rt_dir / "ts.fifo"
    tok_file = rt_dir / "hostctl.token"
    pid_file = rt_dir / "launcher.pid"
    state_file = rt_dir / "launcher.state"
    guest_tmp = rt_dir / "guest-tmp"
    guest_var_run = rt_dir / "guest-var-run"
    state_dir = rt_dir / "state"
    xkb_out = rt_dir / "xkb-out"
    for p in (notify_sock, qmp_sock, ctl_sock, gles_sock, cam_sock, feedback_sock, ts_fifo, tok_file, mt_shm_path):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    try:
        pid_file.write_text(f"{os.getpid()}\n", encoding="ascii")
        state_file.write_text("starting\n", encoding="ascii")
    except OSError:
        pass
    for d in (guest_tmp, guest_var_run, state_dir, xkb_out):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
        d.mkdir(mode=0o755, parents=True)
    (guest_tmp / ".X11-unix").mkdir(mode=0o777, exist_ok=True)
    (guest_tmp / ".X11-unix").chmod(0o1777)

    token = secrets.token_hex(16)
    fd_tok = os.open(str(tok_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd_tok, (token + "\n").encode("ascii"))
    os.close(fd_tok)

    procs: list[subprocess.Popen] = []
    viewer: subprocess.Popen | None = None
    xvfb: subprocess.Popen | None = None
    bridge: subprocess.Popen | None = None
    glesd: subprocess.Popen | None = None
    camd: subprocess.Popen | None = None
    periphd: subprocess.Popen | None = None
    guest: subprocess.Popen | None = None
    disp_num = args.display if args.display > 0 else find_free_display(9)
    disp_str = f":{disp_num}"
    host_xsock = Path(f"/tmp/.X11-unix/X{disp_num}")

    stop_ev = threading.Event()
    resume_ev = threading.Event()
    paused_pids: list[int] = []
    pause_lock = threading.Lock()
    guest_pid_holder = [0]
    dbus_bridge: HostDbusBridge | None = None
    fb_srv: socket.socket | None = None

    def is_paused() -> bool:
        with pause_lock:
            return bool(paused_pids)

    def handle_sig(_s, _f):
        stop_ev.set()

    def handle_usr1(_s, _f):
        resume_ev.set()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGUSR1, handle_usr1)

    saved_gestures: dict[str, str] | None = None
    try:
        if not args.no_gesture_block:
            saved_gestures = lock_host_gestures(rt_dir, xdg_rt)
        print(f"medroid-native: rootfs={rootfs} display={disp_str} {args.width}x{args.height} "
              f"rot={args.rotate} no_comp={args.no_compositor} minimal={args.minimal_ui}",
              file=sys.stderr, flush=True)

        # 1. Start viewer
        if not args.no_viewer:
            v_env = os.environ.copy()
            v_env.setdefault("XDG_RUNTIME_DIR", str(xdg_rt))
            v_env.setdefault("WAYLAND_DISPLAY", detect_wayland_display(xdg_rt))
            fullscreen_shim = bin_dir / "lib" / "libmedroid_fullscreen.so"
            if fullscreen_shim.is_file():
                preload = v_env.get("LD_PRELOAD", "")
                v_env["LD_PRELOAD"] = f"{fullscreen_shim}:{preload}" if preload else str(fullscreen_shim)
            v_cmd = [
                args.viewer,
                "--shm", str(shm_path),
                "--notify-sock", str(notify_sock),
                "--qmp-sock", str(qmp_sock),
                "--ctl-sock", str(ctl_sock),
                "--token", token,
                "--wm-class", args.wm_class,
                "--rotate", str(args.rotate),
                "--touch-interval", str(args.touch_interval),
            ]
            if args.no_gesture_block:
                v_cmd.append("--no-gesture-block")
            if not args.no_mt:
                v_cmd.append("--mt")
            if args.auto_exit > 0:
                v_cmd += ["--auto-exit", str(args.auto_exit)]
            viewer = subprocess.Popen(v_cmd, env=v_env)
            procs.append(viewer)
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl and (not notify_sock.exists() or not ctl_sock.exists()):
                if viewer.poll() is not None:
                    print("medroid-native: viewer exited prematurely", file=sys.stderr, flush=True)
                    return viewer.returncode or 1
                time.sleep(0.03)

        # 2. Start optional medroid-glesd (64-bit host GLES2 daemon)
        if not args.no_compositor and Path(args.glesd).is_file():
            g_env = os.environ.copy()
            g_env["EGL_PLATFORM"] = detect_egl_platform()
            g_env["LD_LIBRARY_PATH"] = f"{bin_dir / 'lib'}:{g_env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
            pathshim = bin_dir / "lib" / "libmedroid_pathshim.so"
            if pathshim.is_file():
                preload = g_env.get("LD_PRELOAD", "")
                g_env["LD_PRELOAD"] = f"{pathshim}:{preload}" if preload else str(pathshim)
            for real_gles in (
                "/usr/lib/aarch64-linux-gnu/libGLESv2.so.2",
                "/usr/lib64/libGLESv2.so.2",
            ):
                if Path(real_gles).is_file():
                    g_env["MEDROID_REAL_GLES2"] = real_gles
                    break
            glesd = subprocess.Popen([args.glesd, "--sock", str(gles_sock)], env=g_env, start_new_session=True)
            procs.append(glesd)
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl and not gles_sock.exists():
                time.sleep(0.02)

        # 2b. Start optional on-demand medroid-camd (lazy GStreamer 1.0 droidcamsrc bridge)
        if not args.no_camera and Path(args.camd).is_file():
            c_env = os.environ.copy()
            c_env["PYTHONDONTWRITEBYTECODE"] = "1"
            if args.cam_flip_rear:
                c_env["MEDROID_CAM_FLIP_REAR"] = args.cam_flip_rear
            if args.cam_flip_front:
                c_env["MEDROID_CAM_FLIP_FRONT"] = args.cam_flip_front
            camd = subprocess.Popen(
                [sys.executable, "-B", args.camd, "--sock", str(cam_sock)],
                env=c_env, stdout=sys.stderr, stderr=sys.stderr, start_new_session=True,
            )
            procs.append(camd)
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl and not cam_sock.exists():
                if camd.poll() is not None:
                    break
                time.sleep(0.02)

        # 3. Start Xvfb
        x_env = os.environ.copy()
        x_env["LD_LIBRARY_PATH"] = f"{x11_lib}:{bin_dir / 'lib'}"
        x_env["PATH"] = f"{bin_dir}:{x_env.get('PATH', '/usr/bin:/bin')}"
        xkb_shim = x11_lib / "libmedroid_xkb_shim.so"
        xvfb_env = x_env.copy()
        if xkb_shim.is_file():
            xvfb_env["LD_PRELOAD"] = str(xkb_shim)
            xvfb_env["MEDROID_XKBCOMP"] = str(bin_dir / "xkbcomp")
            xvfb_env["MEDROID_XKB_OUT"] = str(xkb_out)
        x_cmd = [
            args.xvfb, disp_str,
            "-screen", "0", f"{args.width}x{args.height}x24",
            "-br", "-nolisten", "tcp", "-ac", "-noreset",
            "-extension", "GLX",
            "-fp", "built-ins",
        ]
        if xkb_dir.is_dir():
            x_cmd += ["-xkbdir", str(xkb_dir)]
        xvfb = subprocess.Popen(x_cmd, env=xvfb_env, start_new_session=True)
        procs.append(xvfb)
        dl = time.monotonic() + 8.0
        while time.monotonic() < dl and not x11_socket_ready(disp_num):
            if xvfb.poll() is not None:
                print(f"medroid-native: Xvfb exited ({xvfb.returncode})", file=sys.stderr, flush=True)
                return xvfb.returncode or 1
            time.sleep(0.03)
        if not x11_socket_ready(disp_num):
            print(f"medroid-native: Xvfb did not open display :{disp_num}", file=sys.stderr, flush=True)
            return 1

        # 4. Start X11 <-> SHM/QMP bridge
        b_cmd = [
            args.bridge,
            "--display", disp_str,
            "--shm", str(shm_path),
            "--qmp-sock", str(qmp_sock),
            "--refresh-ms", str(args.refresh_ms),
        ]
        if notify_sock.exists():
            b_cmd += ["--notify-sock", str(notify_sock)]
        if not args.no_feedback:
            b_cmd += ["--ts-fifo", str(ts_fifo)]
        if not args.no_mt:
            b_cmd += ["--mt-shm", str(mt_shm_path)]
        bridge = subprocess.Popen(b_cmd, env=x_env, stdout=subprocess.PIPE, start_new_session=True)
        procs.append(bridge)
        if not args.no_feedback:
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl and not ts_fifo.exists():
                time.sleep(0.02)

        def bridge_reader() -> None:
            nonlocal paused_pids
            assert bridge is not None and bridge.stdout is not None
            for raw in bridge.stdout:
                line = raw.decode("ascii", errors="ignore").strip()
                if not line.startswith("BRIDGE_CMD "):
                    continue
                cmd = line.split(" ", 1)[1]
                gpid = guest_pid_holder[0]
                if cmd == "stop" and gpid:
                    for dp in (camd, periphd):
                        if dp is not None and dp.poll() is None:
                            try:
                                dp.send_signal(signal.SIGUSR1)
                            except OSError:
                                pass
                    with pause_lock:
                        paused_pids = signal_guest_tree(gpid, signal.SIGSTOP)
                    try:
                        state_file.write_text("paused\n", encoding="ascii")
                    except OSError:
                        pass
                    print(f"medroid-native: paused {len(paused_pids)} guest PIDs", file=sys.stderr, flush=True)
                elif cmd == "cont" and gpid:
                    with pause_lock:
                        to_resume = paused_pids or None
                        paused_pids = []
                    resumed = signal_guest_tree(gpid, signal.SIGCONT, to_resume)
                    if periphd is not None and periphd.poll() is None:
                        try:
                            periphd.send_signal(signal.SIGUSR2)
                        except OSError:
                            pass
                    try:
                        state_file.write_text("running\n", encoding="ascii")
                    except OSError:
                        pass
                    print(f"medroid-native: resumed {len(resumed)} guest PIDs", file=sys.stderr, flush=True)
                elif cmd == "quit":
                    stop_ev.set()

        threading.Thread(target=bridge_reader, daemon=True).start()

        # 4b. Host peripheral bridges (ngfd vibration/alerts, sensorfw orientation, ConnMan network)
        lis3_file = state_dir / "lis3_position"
        lis3_file.write_text("(    0,    0, 1000)\n", encoding="ascii")
        sensor_sock = guest_tmp / "sensord.sock"
        periph_enabled = (not args.no_periph) and Path(args.periphd).is_file()
        if periph_enabled:
            p_env = os.environ.copy()
            p_env["PYTHONDONTWRITEBYTECODE"] = "1"
            p_env.setdefault("XDG_RUNTIME_DIR", str(xdg_rt))
            p_env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={xdg_rt}/dbus/user_bus_socket")
            if args.lis3_map:
                p_env["MEDROID_LIS3_MAP"] = args.lis3_map
            periphd = subprocess.Popen(
                [
                    sys.executable, "-B", args.periphd,
                    "--guest-sysbus", str(guest_var_run / "dbus/system_bus_socket"),
                    "--guest-sessbus", str(guest_tmp / "n00-shell-session-bus"),
                    "--sensor-sock", str(sensor_sock),
                    "--state-dir", str(state_dir),
                ],
                env=p_env, stdout=sys.stderr, stderr=sys.stderr, start_new_session=True,
            )
            procs.append(periphd)

        dbus_bridge = HostDbusBridge()
        if dbus_bridge is not None and dbus_bridge.lib is not None:
            threading.Thread(
                target=run_guest_resource_manager,
                args=(dbus_bridge.lib, guest_var_run / "dbus/system_bus_socket", stop_ev),
                daemon=True,
            ).start()
        try:
            online_cpus = Path("/sys/devices/system/cpu/online").read_text(encoding="ascii").strip()
            poss_cpus = Path("/sys/devices/system/cpu/possible").read_text(encoding="ascii").strip()
            if online_cpus != poss_cpus:
                print(f"medroid-native: note: online CPUs={online_cpus} (possible={poss_cpus}; "
                      f"power saving may keep big cores offline)", file=sys.stderr, flush=True)
        except OSError:
            pass
        if not args.no_feedback and dbus_bridge is not None and dbus_bridge.connected:
            fb_srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            fb_srv.bind(str(feedback_sock))
            os.chmod(str(feedback_sock), 0o600)
            fb_srv.settimeout(0.5)

            def feedback_loop() -> None:
                assert fb_srv is not None and dbus_bridge is not None
                active: dict[str, int] = {}
                last_sent: dict[str, float] = {}
                played = 0
                while not stop_ev.is_set():
                    try:
                        raw = fb_srv.recv(256)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if is_paused() or not raw:
                        continue
                    msg = raw.decode("ascii", errors="ignore").strip()
                    if not msg:
                        continue
                    if msg.startswith("STOP:"):
                        key = msg[5:]
                        hid = active.pop(key, 0)
                        if hid:
                            dbus_bridge.stop_ngf(hid)
                        continue
                    if msg.startswith("PLAY:"):
                        parts = msg.split(":", 2)
                        if len(parts) == 3 and parts[1] and _SAFE_EVENT_RE.match(parts[2]):
                            key, ev = parts[1], parts[2]
                            hid = dbus_bridge.play_ngf(ev, wait_reply=True)
                            if hid:
                                if len(active) >= 64:
                                    active.pop(next(iter(active)))
                                active[key] = hid
                            played += 1
                            if played <= 8 or played % 50 == 0:
                                print(f"medroid-native: feedback play={ev} id={hid} count={played}",
                                      file=sys.stderr, flush=True)
                        continue
                    if _SAFE_EVENT_RE.match(msg):
                        now_m = time.monotonic()
                        if (now_m - last_sent.get(msg, 0.0)) < 0.015:
                            continue
                        last_sent[msg] = now_m
                        dbus_bridge.play_ngf(msg, wait_reply=False)
                        played += 1
                        if played <= 8 or played % 50 == 0:
                            print(f"medroid-native: feedback haptic={msg} count={played}",
                                  file=sys.stderr, flush=True)

            threading.Thread(target=feedback_loop, daemon=True).start()

        if not args.no_auto_rotate and dbus_bridge is not None and dbus_bridge.connected:
            def orientation_loop() -> None:
                assert dbus_bridge is not None
                ctrl_fifo = guest_tmp / "n00-qemu-orientation/control"
                fd = -1
                last_edge = b"top\n"
                loaded_tried = False
                try:
                    while not stop_ev.is_set():
                        if is_paused():
                            stop_ev.wait(0.5)
                            continue
                        if fd < 0:
                            if ctrl_fifo.exists():
                                try:
                                    fd = os.open(str(ctrl_fifo), os.O_WRONLY | os.O_NONBLOCK)
                                except OSError:
                                    fd = -1
                            if fd < 0:
                                stop_ev.wait(0.25)
                                continue
                        edge = dbus_bridge.read_orientation_edge()
                        if edge is None and not loaded_tried:
                            dbus_bridge.load_orientation_plugin()
                            loaded_tried = True
                            edge = dbus_bridge.read_orientation_edge()
                        if edge is not None and edge != last_edge:
                            try:
                                os.write(fd, edge)
                                last_edge = edge
                                print(f"medroid-native: orientation -> {edge.decode().strip()}",
                                      file=sys.stderr, flush=True)
                            except OSError:
                                try:
                                    os.close(fd)
                                except OSError:
                                    pass
                                fd = -1
                        stop_ev.wait(0.5)
                finally:
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass

            threading.Thread(target=orientation_loop, daemon=True).start()

        net_file = state_dir / "net.status"
        resolv_copy = guest_tmp / "resolv.conf"
        init_net = query_connman_status()
        write_text_atomic(net_file, init_net)
        summary = " ".join(l for l in init_net.splitlines() if not l.startswith("name="))
        print(f"medroid-native: network {summary}", file=sys.stderr, flush=True)

        def net_key(text: str) -> tuple[str, int]:
            core = []
            strength = 0
            for ln in text.splitlines():
                if ln.startswith("strength="):
                    try:
                        strength = int(ln.split("=", 1)[1])
                    except ValueError:
                        strength = 0
                else:
                    core.append(ln)
            return ("\n".join(core), strength)

        def network_loop(last_text: str) -> None:
            last_core, last_str = net_key(last_text)
            while not stop_ev.wait(6.0):
                if is_paused():
                    continue
                cur = query_connman_status()
                cur_core, cur_str = net_key(cur)
                core_changed = cur_core != last_core
                if core_changed or abs(cur_str - last_str) >= 10:
                    last_core, last_str = cur_core, cur_str
                    write_text_atomic(net_file, cur)
                    if core_changed:
                        try:
                            if Path("/etc/resolv.conf").is_file() and resolv_copy.exists():
                                resolv_copy.write_bytes(Path("/etc/resolv.conf").read_bytes())
                        except OSError:
                            pass
                    s = " ".join(l for l in cur.splitlines() if not l.startswith("name="))
                    print(f"medroid-native: network {s}", file=sys.stderr, flush=True)

        threading.Thread(target=network_loop, args=(init_net,), daemon=True).start()

        # Prepare patched meegofeedbackd pulseaudio.conf pointing at host default sink
        # and raising linear-to-cubic PA volumes (stock 21000/65536 is -29.6 dB, nearly silent).
        pulse_sock = xdg_rt / "pulse/native"
        pulse_cookie = home / ".config/pulse/cookie"
        mfb_pulse_src = rootfs / "etc/meegofeedbackd/pulseaudio.conf"
        mfb_pulse_dst = guest_tmp / "meegofeedbackd-pulse.conf"
        if mfb_pulse_src.is_file():
            try:
                sink_name = detect_pulse_sink()
                txt = mfb_pulse_src.read_text(encoding="utf-8", errors="replace")
                txt = txt.replace("sink=sink.voice.raw", f"sink={sink_name}")
                txt = re.sub(r"(?m)^volume-low=.*$", "volume-low=45000", txt)
                txt = re.sub(r"(?m)^volume-medium=.*$", "volume-medium=58000", txt)
                txt = re.sub(r"(?m)^volume-high=.*$", "volume-high=65536", txt)
                mfb_pulse_dst.write_text(txt, encoding="utf-8")
            except OSError:
                pass

        # Prepare patched mcompositor.conf so portrait swipe-down (X11 right, x: 0->863)
        # closes apps and portrait right-swipe (X11 down, y: 0->479) returns to home.
        # Seed standard Harmattan defaults when booting a fresh retail rootfs without one.
        mcomp_src = rootfs / "home/user/.config/mcompositor/mcompositor.conf"
        mcomp_dst = guest_tmp / "mcompositor.conf"
        try:
            raw_mcomp = (
                mcomp_src.read_text(encoding="utf-8", errors="replace")
                if mcomp_src.is_file() else ""
            )
            if not raw_mcomp.strip():
                raw_mcomp = _DEFAULT_MCOMP_CONF
            lines = [
                ln for ln in raw_mcomp.splitlines()
                if not ln.startswith(("swipe-width=", "swipe-action-"))
            ]
            lines += [
                "swipe-width=28",
                "swipe-action-up=away",
                "swipe-action-down=away",
                "swipe-action-left=away",
                "swipe-action-right=close",
            ]
            mcomp_dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass

        # Prepare /etc/camera.conf routing libqcamera through medroidcamsrc + jpegenc,
        # clearing DSP-only Harmattan filters, and providing a software MJPEG video
        # profile so encodebin does not invoke Nokia N9's unavailable libgstdsp.so.
        cam_conf_dst = guest_tmp / "camera.conf"
        cam_gep_dst = guest_tmp / "libqcamera.gep"
        cam_desktop_dst = guest_tmp / "camera-ui.desktop"
        cam_service_dst = guest_tmp / "com.nokia.maemo.CameraService.service"
        cam_plugin_src = bin_dir.parent / "guest-helpers/libgstmedroidcam.so"
        if not args.no_camera and cam_sock.exists() and cam_plugin_src.is_file():
            try:
                cam_conf_dst.write_text(
                    "[video-source]\n"
                    "element=medroidcamsrc\n\n"
                    "[image-encoder]\n"
                    "element=jpegenc\n\n"
                    "[viewfinder-sink]\n"
                    "element=ximagesink\n\n"
                    "[preview-source-filters]\n"
                    "elements=identity\n\n"
                    "[image-post-processing-filters]\n"
                    "elements=identity\n\n"
                    "[viewfinder-filters]\n"
                    "elements=identity\n",
                    encoding="utf-8",
                )
                cam_gep_dst.write_text(
                    "[GStreamer Encoding Target]\n"
                    "name=video-recording\n"
                    "category=device\n"
                    "description=Video encoding profiles\n\n"
                    "[profile-mpeg4-video]\n"
                    "name=mpeg4-video\n"
                    "type=container\n"
                    "description[c]=Software MJPEG video profile\n"
                    "format=video/x-matroska\n\n"
                    "[streamprofile-mpeg4-video-0]\n"
                    "parent=mpeg4-video\n"
                    "type=video\n"
                    "format=image/jpeg\n"
                    "presence=1\n"
                    "pass=0\n"
                    "variableframerate=true\n\n"
                    "[streamprofile-mpeg4-video-1]\n"
                    "parent=mpeg4-video\n"
                    "type=audio\n"
                    "format=audio/x-raw-int, endianness=(int)1234, signed=(boolean)true, width=(int)16, depth=(int)16\n"
                    "presence=1\n",
                    encoding="utf-8",
                )
                cam_exec = (
                    "/usr/bin/env MEDROID_GL_KEEP_VAA0=1 QT_GRAPHICSSYSTEM=opengl "
                    "/usr/bin/camera-ui -glviewfinder"
                )
                cd_src = rootfs / "usr/share/applications/camera-ui.desktop"
                if cd_src.is_file():
                    cd_txt = cd_src.read_text(encoding="utf-8", errors="replace")
                    cd_txt = re.sub(r"(?m)^Exec=.*$", f"Exec={cam_exec}", cd_txt)
                    cam_desktop_dst.write_text(cd_txt, encoding="utf-8")
                cs_src = rootfs / "usr/share/dbus-1/services/com.nokia.maemo.CameraService.service"
                if cs_src.is_file():
                    cs_txt = cs_src.read_text(encoding="utf-8", errors="replace")
                    cs_txt = re.sub(r"(?m)^Exec=.*$", f"Exec={cam_exec}", cs_txt)
                    cam_service_dst.write_text(cs_txt, encoding="utf-8")
            except OSError:
                pass

        # Stage the Ubuntu Touch return icon for the guest desktop.
        return_icon_dst = guest_tmp / "sailfish-exit.png"
        if build_ubuntu_touch_icon(return_icon_dst):
            print("medroid-native: using Ubuntu Touch return icon",
                  file=sys.stderr, flush=True)

        # Stage a responsive full-height MeeGo launcher layout so the app grid
        # reflows across the taller 480x1014 portrait framebuffer.
        home_css_dst = guest_tmp / "meegotouchhome.css"
        home_css_src = rootfs / "usr/share/themes/base/meegotouch/meegotouchhome/style/meegotouchhome.css"
        if home_css_src.is_file():
            try:
                css_text = home_css_src.read_text(encoding="utf-8", errors="replace")
                css_text, css_count = re.subn(
                    r"(LauncherStyle\.Portrait\s*\{)([^}]*)(\})",
                    lambda m: m.group(1) + re.sub(
                        r"(?m)^(\s*(?:minimum-size|preferred-size|maximum-size):\s*)100%\s+\S+;",
                        r"\g<1>100% 100%;",
                        m.group(2),
                    ) + m.group(3),
                    css_text,
                    count=1,
                )
                if css_count:
                    css_text = re.sub(
                        r"(MWidgetStyle#SwipeLauncherPannedWidget\s*\{)([^}]*)(\})",
                        lambda m: m.group(1) + re.sub(
                            r"(?m)^(\s*padding-bottom:\s*)[^;]+;",
                            r"\g<1>4.0mm;",
                            m.group(2),
                            count=1,
                        ) + m.group(3),
                        css_text,
                        count=1,
                    )
                    home_css_dst.write_text(css_text, encoding="utf-8")
                    cache_dir = rootfs / "var/cache/meegotouch/css"
                    if cache_dir.is_dir():
                        for cache_file in cache_dir.glob("*meegotouchhome*"):
                            try:
                                cache_file.unlink()
                            except OSError:
                                pass
                elif home_css_dst.exists():
                    home_css_dst.unlink()
            except OSError:
                pass

        # 5. Launch PR1.3 rootfs inside unprivileged user + mount + pid namespace
        q = shlex.quote
        overlay_dir = install_root / "guest-overlay"
        invoker_direct = install_root / "guest/invoker-direct.sh"
        bat_dir = detect_battery_dir()
        unshare_bin = shutil.which("unshare") or "/usr/bin/unshare"
        chroot_bin = shutil.which("chroot") or "/usr/sbin/chroot"
        off = time.localtime().tm_gmtoff
        tz_sign = "-" if off >= 0 else "+"
        tz_h, tz_rem = divmod(abs(int(off)), 3600)
        tz_str = os.environ.get("TZ") or f"UTC{tz_sign}{tz_h:02d}:{tz_rem // 60:02d}"
        guest_entry = args.guest_cmd or "/usr/local/sbin/medroid-native-boot"
        enter_sh = f"""
set -eu
R={q(str(rootfs))}
mount --make-rprivate /
mkdir -p "$R/dev" "$R/proc" "$R/sys" "$R/tmp" "$R/var/run" "$R/run/medroid" "$R/usr/local/sbin"
for d in null zero random urandom full tty; do
    if [ -e "/dev/$d" ]; then
        : > "$R/dev/$d"
        mount --bind "/dev/$d" "$R/dev/$d"
    fi
done
mkdir -p "$R/dev/shm"
mount --bind /dev/shm "$R/dev/shm"
mount --bind {q(str(guest_tmp))} "$R/tmp"
mount --bind {q(str(guest_var_run))} "$R/var/run"
mkdir -p "$R/tmp/.X11-unix"
if [ -S {q(str(host_xsock))} ]; then
    : > "$R/tmp/.X11-unix/X{disp_num}"
    mount --bind {q(str(host_xsock))} "$R/tmp/.X11-unix/X{disp_num}"
fi
if [ -S {q(str(ctl_sock))} ]; then
    : > "$R/run/medroid/hostctl.sock"
    mount --bind {q(str(ctl_sock))} "$R/run/medroid/hostctl.sock"
fi
: > "$R/run/medroid/hostctl.token"
mount --bind {q(str(tok_file))} "$R/run/medroid/hostctl.token"
if [ -S {q(str(gles_sock))} ]; then
    : > "$R/run/medroid/gles.sock"
    mount --bind {q(str(gles_sock))} "$R/run/medroid/gles.sock"
fi
if [ -S {q(str(cam_sock))} ]; then
    : > "$R/run/medroid/cam.sock"
    mount --bind {q(str(cam_sock))} "$R/run/medroid/cam.sock"
fi
if [ -S {q(str(feedback_sock))} ]; then
    : > "$R/run/medroid/feedback.sock"
    mount --bind {q(str(feedback_sock))} "$R/run/medroid/feedback.sock"
fi
mkdir -p "$R/run/medroid/state"
mount --bind {q(str(state_dir))} "$R/run/medroid/state"
if [ -f {q(str(lis3_file))} ]; then
    mkdir -p "$R/sys/devices/platform/lis3lv02d"
    [ -e "$R/sys/devices/platform/lis3lv02d/position" ] || : > "$R/sys/devices/platform/lis3lv02d/position"
    mount --bind {q(str(lis3_file))} "$R/sys/devices/platform/lis3lv02d/position" 2>/dev/null || true
fi
if [ -S {q(str(pulse_sock))} ]; then
    mkdir -p "$R/var/run/pulse"
    : > "$R/var/run/pulse/native"
    mount --bind {q(str(pulse_sock))} "$R/var/run/pulse/native" 2>/dev/null || true
fi
if [ -r {q(str(pulse_cookie))} ]; then
    mkdir -p "$R/run/medroid/pulse"
    : > "$R/run/medroid/pulse/cookie"
    mount --bind {q(str(pulse_cookie))} "$R/run/medroid/pulse/cookie" 2>/dev/null || true
fi
if [ -f {q(str(mfb_pulse_dst))} ] && [ -e "$R/etc/meegofeedbackd/pulseaudio.conf" ]; then
    mount --bind {q(str(mfb_pulse_dst))} "$R/etc/meegofeedbackd/pulseaudio.conf" 2>/dev/null || true
fi
if [ -f {q(str(mcomp_dst))} ]; then
    mkdir -p "$R/home/user/.config/mcompositor" "$R/home/user/MyDocs/DCIM" "$R/home/user/.local/share/applications" "$R/root"
    [ -e "$R/home/user/.config/mcompositor/new-mcompositor.conf" ] || : > "$R/home/user/.config/mcompositor/new-mcompositor.conf"
    mount --bind {q(str(mcomp_dst))} "$R/home/user/.config/mcompositor/new-mcompositor.conf" 2>/dev/null || true
    if [ ! -e "$R/home/user/.config/mcompositor/mcompositor.conf" ]; then
        : > "$R/home/user/.config/mcompositor/mcompositor.conf"
        mount --bind {q(str(mcomp_dst))} "$R/home/user/.config/mcompositor/mcompositor.conf" 2>/dev/null || true
    fi
fi
mkdir -p "$R/dev/input"
: > "$R/dev/input/vibra"
mount --bind /dev/null "$R/dev/input/vibra" 2>/dev/null || true
if [ -p {q(str(ts_fifo))} ]; then
    : > "$R/dev/input/ts"
    mount --bind {q(str(ts_fifo))} "$R/dev/input/ts" 2>/dev/null || true
fi
: > "$R/usr/local/sbin/medroid-native-boot"
mount --bind {q(str(args.boot_script))} "$R/usr/local/sbin/medroid-native-boot"
if [ -d {q(str(bin_dir.parent / 'guest-egl'))} ]; then
    mkdir -p "$R/usr/local/lib/medroid-egl"
    mount --bind {q(str(bin_dir.parent / 'guest-egl'))} "$R/usr/local/lib/medroid-egl"
    # Also bind-mount over /usr/lib/libEGL & libGLESv2 targets so binaries with
    # DT_RPATH=/usr/lib (e.g. Angry Birds) cannot bypass LD_LIBRARY_PATH to fgles2.
    if [ -f {q(str(bin_dir.parent / 'guest-egl/libmedroid_gles_guest.so'))} ]; then
        gl_seen=""
        for gl_link in libEGL.so libEGL.so.1 libGLESv2.so libGLESv2.so.1 libGLESv2.so.2; do
            if [ -e "$R/usr/lib/$gl_link" ]; then
                gl_real=$(readlink -f "$R/usr/lib/$gl_link" 2>/dev/null || true)
                case " $gl_seen " in
                    *" $gl_real "*) continue ;;
                esac
                case "$gl_real" in
                    "$R/usr/lib/"*)
                        mount --bind {q(str(bin_dir.parent / 'guest-egl/libmedroid_gles_guest.so'))} "$gl_real" 2>/dev/null || true
                        gl_seen="$gl_seen $gl_real"
                        ;;
                esac
            fi
        done
    fi
fi
if [ -d {q(str(bin_dir.parent / 'guest-helpers'))} ]; then
    mkdir -p "$R/usr/local/lib/medroid-helpers"
    mount --bind {q(str(bin_dir.parent / 'guest-helpers'))} "$R/usr/local/lib/medroid-helpers"
fi
if [ -f {q(str(cam_conf_dst))} ] && [ -f {q(str(cam_plugin_src))} ] && [ -d "$R/usr/lib/gstreamer-0.10" ]; then
    : > "$R/usr/lib/gstreamer-0.10/libgstmedroidcam.so"
    mount --bind {q(str(cam_plugin_src))} "$R/usr/lib/gstreamer-0.10/libgstmedroidcam.so" 2>/dev/null || true
    [ -e "$R/etc/camera.conf" ] || : > "$R/etc/camera.conf"
    mount --bind {q(str(cam_conf_dst))} "$R/etc/camera.conf" 2>/dev/null || true
    if [ -f {q(str(cam_gep_dst))} ] && [ -e "$R/usr/share/libqcamera/libqcamera.gep" ]; then
        mount --bind {q(str(cam_gep_dst))} "$R/usr/share/libqcamera/libqcamera.gep" 2>/dev/null || true
    fi
    if [ -e "$R/usr/lib/gstreamer-0.10/libgstdsp.so" ]; then
        mount --bind /dev/null "$R/usr/lib/gstreamer-0.10/libgstdsp.so" 2>/dev/null || true
    fi
    if [ -f {q(str(cam_desktop_dst))} ] && [ -e "$R/usr/share/applications/camera-ui.desktop" ]; then
        mount --bind {q(str(cam_desktop_dst))} "$R/usr/share/applications/camera-ui.desktop" 2>/dev/null || true
    fi
    if [ -f {q(str(cam_service_dst))} ] && [ -e "$R/usr/share/dbus-1/services/com.nokia.maemo.CameraService.service" ]; then
        mount --bind {q(str(cam_service_dst))} "$R/usr/share/dbus-1/services/com.nokia.maemo.CameraService.service" 2>/dev/null || true
    fi
fi
if [ {'1' if periph_enabled else '0'} = 1 ]; then
    for svc in \
        "$R/usr/share/dbus-1/system-services/com.nokia.nfc.service" \
        "$R/usr/share/dbus-1/system-services/com.nokia.positioningd.odnp.service" \
        "$R/usr/share/dbus-1/system-services/org.freedesktop.Gypsy.service" \
        "$R/usr/share/dbus-1/services/profiled.service" \
        "$R/usr/share/dbus-1/services/com.nokia.positioningd.client.service" \
        "$R/usr/share/dbus-1/services/com.nokia.positioningd.context.service"; do
        [ -e "$svc" ] && mount --bind /dev/null "$svc" 2>/dev/null || true
    done
fi
if [ -f {q(str(invoker_direct))} ] && [ -e "$R/usr/bin/invoker" ]; then
    mount --bind {q(str(invoker_direct))} "$R/usr/bin/invoker" 2>/dev/null || true
fi
if [ -d {q(str(overlay_dir))} ]; then
    mkdir -p "$R/usr/bin" "$R/usr/share/applications" "$R/usr/local/libexec/medroid" \
             "$R/usr/share/meegotouch/targets" \
             "$R/usr/share/icons/hicolor/80x80/apps" "$R/usr/share/icons/hicolor/scalable/apps" \
             "$R/usr/share/themes/blanco/meegotouch/icons"
    if [ -f {q(str(overlay_dir / 'custom.conf'))} ]; then
        [ -e "$R/usr/share/meegotouch/targets/custom.conf" ] || : > "$R/usr/share/meegotouch/targets/custom.conf"
        mount --bind {q(str(overlay_dir / 'custom.conf'))} "$R/usr/share/meegotouch/targets/custom.conf" 2>/dev/null || true
    fi
    if [ -f {q(str(overlay_dir / 'sailfish-exit'))} ]; then
        [ -e "$R/usr/bin/sailfish-exit" ] || : > "$R/usr/bin/sailfish-exit"
        mount --bind {q(str(overlay_dir / 'sailfish-exit'))} "$R/usr/bin/sailfish-exit" 2>/dev/null || true
    fi
    if [ -f {q(str(overlay_dir / 'sailfish-exit.desktop'))} ]; then
        [ -e "$R/usr/share/applications/sailfish-exit.desktop" ] || : > "$R/usr/share/applications/sailfish-exit.desktop"
        mount --bind {q(str(overlay_dir / 'sailfish-exit.desktop'))} "$R/usr/share/applications/sailfish-exit.desktop" 2>/dev/null || true
    fi
    if [ -f {q(str(overlay_dir / 'sailfish-exit.svg'))} ]; then
        [ -e "$R/usr/share/icons/hicolor/scalable/apps/sailfish-exit.svg" ] || : > "$R/usr/share/icons/hicolor/scalable/apps/sailfish-exit.svg"
        mount --bind {q(str(overlay_dir / 'sailfish-exit.svg'))} "$R/usr/share/icons/hicolor/scalable/apps/sailfish-exit.svg" 2>/dev/null || true
    fi
    for ov_f in n00-orientation-provider n00-compositor-handoff.so n00-compositor-handoff-fbo.so medroid-guest-relay.sh; do
        if [ -f {q(str(overlay_dir))}/"$ov_f" ]; then
            [ -e "$R/usr/local/libexec/medroid/$ov_f" ] || : > "$R/usr/local/libexec/medroid/$ov_f"
            mount --bind {q(str(overlay_dir))}/"$ov_f" "$R/usr/local/libexec/medroid/$ov_f" 2>/dev/null || true
        fi
    done
fi
if [ -f {q(str(home_css_dst))} ]; then
    if [ ! -e "$R/usr/share/themes/base/meegotouch/meegotouchhome/style/meegotouchhome.css" ]; then
        mkdir -p "$R/usr/share/themes/base/meegotouch/meegotouchhome/style"
        : > "$R/usr/share/themes/base/meegotouch/meegotouchhome/style/meegotouchhome.css"
    fi
    mount --bind {q(str(home_css_dst))} "$R/usr/share/themes/base/meegotouch/meegotouchhome/style/meegotouchhome.css" 2>/dev/null || true
fi
ic_src=""
if [ -f {q(str(return_icon_dst))} ]; then
    ic_src={q(str(return_icon_dst))}
elif [ -f {q(str(overlay_dir / 'sailfish-exit.png'))} ]; then
    ic_src={q(str(overlay_dir / 'sailfish-exit.png'))}
fi
if [ -n "$ic_src" ]; then
    for ic_dst in \
        "$R/usr/share/icons/hicolor/80x80/apps/sailfish-exit.png" \
        "$R/usr/share/themes/blanco/meegotouch/icons/icon-l-sailfish-exit.png"; do
        mkdir -p "$(dirname "$ic_dst")"
        [ -e "$ic_dst" ] || : > "$ic_dst"
        mount --bind "$ic_src" "$ic_dst" 2>/dev/null || true
    done
fi
BAT_DIR={q(str(bat_dir) if bat_dir else '')}
if [ -n "$BAT_DIR" ] && [ -r "$BAT_DIR/capacity" ]; then
    mkdir -p "$R/run/medroid/battery"
    for bf in capacity status; do
        if [ -r "$BAT_DIR/$bf" ]; then
            : > "$R/run/medroid/battery/$bf"
            mount -o bind,ro "$BAT_DIR/$bf" "$R/run/medroid/battery/$bf" 2>/dev/null || true
        fi
    done
fi
mount -t proc proc "$R/proc"
if [ -r /etc/resolv.conf ]; then
    cp -L /etc/resolv.conf {q(str(guest_tmp / 'resolv.conf'))} 2>/dev/null || true
    mkdir -p "$R/etc"
    [ -e "$R/etc/resolv.conf" ] || : > "$R/etc/resolv.conf"
    [ -f {q(str(guest_tmp / 'resolv.conf'))} ] && mount --bind {q(str(guest_tmp / 'resolv.conf'))} "$R/etc/resolv.conf" 2>/dev/null || true
fi
if [ -r /etc/hosts ]; then
    mkdir -p "$R/etc"
    [ -e "$R/etc/hosts" ] || : > "$R/etc/hosts"
    mount -o bind,ro /etc/hosts "$R/etc/hosts" 2>/dev/null || true
fi
exec env -i \
    PATH=/sbin:/bin:/usr/sbin:/usr/bin \
    TERM=xterm \
    MEDROID_DISPLAY={q(disp_str)} \
    MEDROID_NO_COMPOSITOR={'1' if args.no_compositor else '0'} \
    MEDROID_MINIMAL_UI={'1' if args.minimal_ui else '0'} \
    MEDROID_NO_IM={'1' if args.no_im else '0'} \
    MEDROID_NO_FEEDBACK={'1' if args.no_feedback else '0'} \
    MEDROID_MT_SHM={q('' if args.no_mt else str(mt_shm_path))} \
    TZ={q(tz_str)} \
    {q(chroot_bin)} "$R" /bin/sh -c {q(guest_entry)}
"""
        guest = subprocess.Popen(
            [unshare_bin, "-r", "-m", "-U", "-p", "-f", "--mount-proc", "/bin/sh", "-c", enter_sh],
            stdout=sys.stderr, stderr=sys.stderr, start_new_session=True,
        )
        guest_pid_holder[0] = guest.pid
        procs.append(guest)
        try:
            state_file.write_text("running\n", encoding="ascii")
        except OSError:
            pass

        start_m = time.monotonic()
        while not stop_ev.is_set():
            if resume_ev.is_set():
                resume_ev.clear()
                gpid = guest_pid_holder[0]
                if gpid and is_paused():
                    with pause_lock:
                        to_resume = paused_pids or None
                        paused_pids = []
                    resumed = signal_guest_tree(gpid, signal.SIGCONT, to_resume)
                    if periphd is not None and periphd.poll() is None:
                        try:
                            periphd.send_signal(signal.SIGUSR2)
                        except OSError:
                            pass
                    try:
                        state_file.write_text("running\n", encoding="ascii")
                    except OSError:
                        pass
                    print(f"medroid-native: resumed {len(resumed)} guest PIDs", file=sys.stderr, flush=True)
            if args.auto_exit > 0 and (time.monotonic() - start_m) >= args.auto_exit:
                print("medroid-native: auto-exit reached", file=sys.stderr, flush=True)
                break
            if viewer is not None and viewer.poll() is not None:
                print(f"medroid-native: viewer exited ({viewer.returncode})", file=sys.stderr, flush=True)
                break
            if guest.poll() is not None:
                print(f"medroid-native: guest exited ({guest.returncode})", file=sys.stderr, flush=True)
                break
            if xvfb.poll() is not None:
                print(f"medroid-native: Xvfb exited ({xvfb.returncode})", file=sys.stderr, flush=True)
                break
            time.sleep(0.05)
    finally:
        stop_ev.set()
        if saved_gestures is not None:
            restore_host_gestures(rt_dir, xdg_rt, saved_gestures)
        if guest is not None and guest.poll() is None:
            with pause_lock:
                if paused_pids:
                    signal_guest_tree(guest.pid, signal.SIGCONT, paused_pids)
                    paused_pids = []
            # Terminate container process group + all PID-namespace members cleanly.
            try:
                os.killpg(guest.pid, signal.SIGTERM)
            except OSError:
                pass
            signal_guest_tree(guest.pid, signal.SIGTERM)
            try:
                guest.wait(timeout=2)
            except subprocess.TimeoutExpired:
                signal_guest_tree(guest.pid, signal.SIGKILL)
                try:
                    os.killpg(guest.pid, signal.SIGKILL)
                except OSError:
                    pass
                guest.kill()
        for p in (bridge, viewer, glesd, camd, periphd, xvfb):
            if p is not None and p.poll() is None:
                p.terminate()
        for p in (bridge, viewer, glesd, camd, periphd, xvfb, guest):
            if p is not None:
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=1)
        for p in (notify_sock, qmp_sock, ctl_sock, gles_sock, cam_sock, feedback_sock, ts_fifo, tok_file, pid_file, state_file, shm_path, mt_shm_path):
            try:
                p.unlink()
            except OSError:
                pass
        if fb_srv is not None:
            try:
                fb_srv.close()
            except OSError:
                pass
        if dbus_bridge is not None:
            dbus_bridge.close()
        try:
            lock_f.close()
        except OSError:
            pass
        if log_f is not None:
            try:
                log_f.close()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
