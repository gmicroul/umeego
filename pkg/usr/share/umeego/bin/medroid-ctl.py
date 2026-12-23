#!/usr/bin/env python3
"""Session D-Bus backend daemon for the umeego Lomiri UI.

Exposes org.medroid.Manager at /org/medroid/Manager on the user session bus.
Passes compact JSON payloads to the PyOtherSide QML bridge.
"""
from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import signal
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

BUS_NAME = "org.medroid.Manager"
OBJ_PATH = "/org/medroid/Manager"
IFACE = "org.medroid.Manager"
APP_VERSION = "0.4.2"


def _load_rootfs_mod():
    here = Path(__file__).resolve().parent
    path = here / "medroid-rootfs.py"
    spec = importlib.util.spec_from_file_location("medroid_rootfs", str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rf_mod = _load_rootfs_mod()


def _pid_is_launcher(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return b"medroid-native-launcher" in raw
    except OSError:
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _normalize_picked_path(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        s = urllib.parse.unquote(parsed.path)
    return s


def build_launcher_cmd(install_root: Path, cfg: dict[str, Any], extra: list[str] | None = None) -> list[str]:
    return rf_mod.build_launcher_cmd(install_root, cfg, extra)


class ManagerService(dbus.service.Object):
    def __init__(self, bus: dbus.SessionBus, loop: GLib.MainLoop, parent_pid: int) -> None:
        self.bus = bus
        self.loop = loop
        self.parent_pid = parent_pid
        self.install_root = rf_mod.find_install_root()
        self.rt_dir = rf_mod.runtime_dir()
        self.rt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cfg = rf_mod.load_config()
        self.lock = threading.Lock()
        self.busy = False
        self.busy_op = ""
        self.busy_pct = 0
        self.busy_msg = ""
        self.last_error = ""
        self.last_notice = ""
        self.cancel_ev: threading.Event | None = None
        self.checks: dict[str, Any] = {}
        self._size_cache_key: tuple[str, int] | None = None
        self._size_cache_val = 0
        self._size_computing = False
        self._last_run_state = ("stopped", 0)

        self.bus_name = dbus.service.BusName(BUS_NAME, bus=bus, do_not_queue=True)
        super().__init__(bus, OBJ_PATH)
        self._schedule_size_refresh()
        self._start_checks_async()
        GLib.timeout_add(1000, self._tick)

    @dbus.service.signal(IFACE, signature="s")
    def StateChanged(self, state_json: str) -> None:
        pass

    @dbus.service.signal(IFACE, signature="bsis")
    def TaskProgress(self, busy: bool, op: str, pct: int, msg: str) -> None:
        pass

    @dbus.service.signal(IFACE, signature="bs")
    def LaunchFinished(self, ok: bool, error: str) -> None:
        pass

    def _emit_state_idle(self) -> None:
        def _do():
            try:
                self.StateChanged(dbus.String(self._build_state_json()))
            except Exception:
                pass
            return False
        GLib.idle_add(_do)

    def _emit_progress_idle(self, busy: bool, op: str, pct: int, msg: str) -> None:
        def _do():
            try:
                self.TaskProgress(dbus.Boolean(busy), dbus.String(op), dbus.Int32(pct), dbus.String(msg))
            except Exception:
                pass
            return False
        GLib.idle_add(_do)

    def _emit_launch_idle(self, ok: bool, err: str) -> None:
        def _do():
            try:
                self.LaunchFinished(dbus.Boolean(ok), dbus.String(err))
                self.StateChanged(dbus.String(self._build_state_json()))
            except Exception:
                pass
            return False
        GLib.idle_add(_do)

    def _running_status(self) -> tuple[str, int]:
        pid_file = self.rt_dir / "launcher.pid"
        state_file = self.rt_dir / "launcher.state"
        try:
            pid = int(pid_file.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            pid = 0
        if not _pid_is_launcher(pid):
            # Fallback for older launcher instances that hold launcher.lock without launcher.pid.
            lf = self.rt_dir / "launcher.lock"
            if lf.exists():
                try:
                    with lf.open("a+") as f:
                        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    for name in os.listdir("/proc"):
                        if name.isdigit() and _pid_is_launcher(int(name)):
                            return ("running", int(name))
                    return ("running", 0)
                except OSError:
                    pass
            return ("stopped", 0)
        try:
            st = state_file.read_text(encoding="ascii").strip()
            if st in ("starting", "running", "paused"):
                return (st, pid)
        except OSError:
            pass
        return ("running", pid)

    def _is_managed_rootfs(self, path: Path) -> bool:
        try:
            rp = path.resolve()
        except OSError:
            return False
        home = Path.home().resolve()
        xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local/share")).resolve()
        managed = (
            xdg_data / "umeego/rootfs",
            xdg_data / "medroid/rootfs",
            xdg_data / "harbour-medroid/rootfs",
            home / ".local/share/medroid/rootfs",
        )
        return rp in tuple(p.resolve() for p in managed)

    def _schedule_size_refresh(self, force: bool = False) -> None:
        rf = rf_mod.resolve_rootfs(self.cfg)
        if not rf_mod.is_valid_rootfs(rf):
            self._size_cache_key = None
            self._size_cache_val = 0
            return
        try:
            mtime = int(rf.stat().st_mtime)
        except OSError:
            mtime = 0
        key = (str(rf), mtime)
        with self.lock:
            if not force and self._size_cache_key == key:
                return
            if self._size_computing:
                return
            self._size_computing = True

        def _worker():
            sz = rf_mod.dir_size_bytes(rf)
            with self.lock:
                self._size_cache_key = key
                self._size_cache_val = sz
                self._size_computing = False
            self._emit_state_idle()

        threading.Thread(target=_worker, daemon=True).start()

    def _start_checks_async(self) -> None:
        def _worker():
            res = rf_mod.run_checks()
            with self.lock:
                self.checks = res
            self._emit_state_idle()
        threading.Thread(target=_worker, daemon=True).start()

    def _read_meta(self, rf: Path) -> dict[str, Any]:
        mp = rf / ".medroid-meta.json"
        if not mp.is_file():
            return {}
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _build_state_json(self) -> str:
        st, pid = self._running_status()
        with self.lock:
            cfg = dict(self.cfg)
            busy = self.busy
            busy_op = self.busy_op
            busy_pct = self.busy_pct
            busy_msg = self.busy_msg
            last_error = self.last_error
            last_notice = self.last_notice
            checks = dict(self.checks)
            sz = self._size_cache_val
        rf = rf_mod.resolve_rootfs(cfg)
        valid = rf_mod.is_valid_rootfs(rf)
        try:
            dp = rf.parent
            while not dp.exists() and dp != dp.parent:
                dp = dp.parent
            free_b = shutil.disk_usage(dp).free
        except OSError:
            free_b = checks.get("free_bytes", 0)
        payload = {
            "version": APP_VERSION,
            "status": st,
            "pid": pid,
            "rootfs": str(rf),
            "rootfs_valid": valid,
            "rootfs_size_bytes": sz if valid else 0,
            "rootfs_is_managed": self._is_managed_rootfs(rf),
            "rootfs_meta": self._read_meta(rf) if valid else {},
            "free_bytes": free_b,
            "downloads_dir": str(Path.home() / "Downloads"),
            "config": cfg,
            "busy": busy,
            "busy_op": busy_op,
            "busy_pct": busy_pct,
            "busy_msg": busy_msg,
            "last_error": last_error,
            "last_notice": last_notice,
            "checks": checks,
            "pinned_fw_name": rf_mod.PINNED_FW_NAME,
        }
        return json.dumps(payload, separators=(",", ":"))

    def _tick(self) -> bool:
        cur = self._running_status()
        if cur != self._last_run_state:
            self._last_run_state = cur
            self._emit_state_idle()
        if self.parent_pid > 1 and not _pid_alive(self.parent_pid):
            with self.lock:
                is_busy = self.busy
            if not is_busy:
                self.loop.quit()
                return False
        return True

    @dbus.service.method(IFACE, in_signature="", out_signature="s")
    def GetState(self):
        return dbus.String(self._build_state_json())

    @dbus.service.method(IFACE, in_signature="s", out_signature="s")
    def SaveConfig(self, cfg_json: str):
        try:
            raw = json.loads(str(cfg_json))
        except ValueError:
            return dbus.String(self._build_state_json())
        new_cfg = rf_mod.save_config(raw)
        with self.lock:
            self.cfg = new_cfg
        self._schedule_size_refresh()
        self._emit_state_idle()
        return dbus.String(self._build_state_json())

    @dbus.service.method(IFACE, in_signature="", out_signature="s")
    def Launch(self):
        st, pid = self._running_status()
        if st == "paused":
            if not pid:
                return dbus.String(json.dumps({"ok": False, "error": "Launcher PID unavailable"}))
            try:
                os.kill(pid, signal.SIGUSR1)
            except OSError as exc:
                return dbus.String(json.dumps({"ok": False, "error": str(exc)}))
            return dbus.String(json.dumps({"ok": True}))
        if st != "stopped":
            return dbus.String(json.dumps({"ok": True, "already_running": True}))
        with self.lock:
            if self.busy:
                return dbus.String(json.dumps({"ok": False, "error": "Firmware operation in progress"}))
            cfg = dict(self.cfg)
            self.last_error = ""
            self.last_notice = ""
        rf = rf_mod.resolve_rootfs(cfg)
        if not rf_mod.is_valid_rootfs(rf):
            return dbus.String(json.dumps({"ok": False, "error": "No valid MeeGo PR1.3 rootfs imported"}))
        cmd = build_launcher_cmd(self.install_root, cfg)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.setdefault("XDG_RUNTIME_DIR", str(self.rt_dir.parent))
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={self.rt_dir.parent}/dbus/user_bus_socket")
        if "WAYLAND_DISPLAY" not in env:
            env["WAYLAND_DISPLAY"] = "wayland-0" if (self.rt_dir.parent / "wayland-0").exists() else "../../display/wayland-0"
        ctl_sock = self.rt_dir / "ctl.sock"
        try:
            ctl_sock.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            proc = subprocess.Popen(
                cmd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True,
            )
        except OSError as exc:
            with self.lock:
                self.last_error = str(exc)
            self._emit_state_idle()
            return dbus.String(json.dumps({"ok": False, "error": str(exc)}))

        def _wait_ready():
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl:
                rc = proc.poll()
                if rc is not None:
                    msg = f"Launcher exited with code {rc}"
                    with self.lock:
                        self.last_error = msg
                    self._emit_launch_idle(False, msg)
                    return
                if ctl_sock.exists():
                    time.sleep(0.25)
                    self._emit_launch_idle(True, "")
                    return
                time.sleep(0.05)
            self._emit_launch_idle(True, "")

        threading.Thread(target=_wait_ready, daemon=True).start()
        return dbus.String(json.dumps({"ok": True}))

    @dbus.service.method(IFACE, in_signature="", out_signature="s")
    def Stop(self):
        st, pid = self._running_status()
        if st == "stopped" or not pid:
            self._emit_state_idle()
            return dbus.String(json.dumps({"ok": True}))
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            return dbus.String(json.dumps({"ok": False, "error": str(exc)}))
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl and _pid_is_launcher(pid):
            time.sleep(0.1)
        if _pid_is_launcher(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        self._emit_state_idle()
        return dbus.String(json.dumps({"ok": True}))

    @dbus.service.method(IFACE, in_signature="s", out_signature="s")
    def ImportRootfs(self, raw_src: str):
        st, _ = self._running_status()
        if st != "stopped":
            return dbus.String(json.dumps({"ok": False, "error": "Stop MeeGo before importing firmware"}))
        src = _normalize_picked_path(str(raw_src))
        if not src:
            return dbus.String(json.dumps({"ok": False, "error": "Empty path"}))
        with self.lock:
            if self.busy:
                return dbus.String(json.dumps({"ok": False, "error": "Another task is already running"}))
            checks = dict(self.checks)
        if not checks:
            checks = rf_mod.run_checks()
            with self.lock:
                self.checks = checks
        if not checks.get("ready_to_run", False):
            return dbus.String(json.dumps({"ok": False, "error": "Device environment is not supported"}))
        with self.lock:
            if self.busy:
                return dbus.String(json.dumps({"ok": False, "error": "Another task is already running"}))
            self.busy = True
            self.busy_op = "import"
            self.busy_pct = 0
            self.busy_msg = "Starting import..."
            self.last_error = ""
            self.last_notice = ""
            cancel_ev = threading.Event()
            self.cancel_ev = cancel_ev
        self._emit_progress_idle(True, "import", 0, "Starting import...")
        self._emit_state_idle()

        def _worker():
            def cb(pct: int, msg: str) -> None:
                with self.lock:
                    self.busy_pct = pct
                    self.busy_msg = msg
                self._emit_progress_idle(True, "import", pct, msg)

            try:
                res = rf_mod.import_rootfs(src, progress_cb=cb, cancel_ev=cancel_ev)
                with self.lock:
                    new_cfg = dict(self.cfg)
                if res.get("mode") == "link":
                    new_cfg["rootfs_path"] = res["rootfs"]
                else:
                    new_cfg["rootfs_path"] = ""
                saved = rf_mod.save_config(new_cfg)
                with self.lock:
                    self.cfg = saved
                    self.last_notice = "Firmware imported (SHA-256 verified)" if res.get("verified") else "Firmware ready"
            except rf_mod.ImportCancelled:
                with self.lock:
                    self.last_notice = "Import cancelled"
            except Exception as exc:
                with self.lock:
                    self.last_error = str(exc)
            finally:
                with self.lock:
                    self.busy = False
                    self.busy_op = ""
                    self.busy_pct = 0
                    self.busy_msg = ""
                    self.cancel_ev = None
                self._emit_progress_idle(False, "", 0, "")
                self._schedule_size_refresh(force=True)
                self._emit_state_idle()

        threading.Thread(target=_worker, daemon=True).start()
        return dbus.String(json.dumps({"ok": True}))

    @dbus.service.method(IFACE, in_signature="s", out_signature="s")
    def ExportRootfs(self, raw_out: str):
        st, _ = self._running_status()
        if st != "stopped":
            return dbus.String(json.dumps({"ok": False, "error": "Stop MeeGo before exporting backup"}))
        out = _normalize_picked_path(str(raw_out)) or str(Path.home() / "Downloads/umeego-rootfs-backup.tar.gz")
        with self.lock:
            if self.busy:
                return dbus.String(json.dumps({"ok": False, "error": "Another task is already running"}))
            cfg = dict(self.cfg)
            self.busy = True
            self.busy_op = "export"
            self.busy_pct = 0
            self.busy_msg = "Starting backup..."
            self.last_error = ""
            self.last_notice = ""
            cancel_ev = threading.Event()
            self.cancel_ev = cancel_ev
        rf = rf_mod.resolve_rootfs(cfg)
        self._emit_progress_idle(True, "export", 0, "Starting backup...")
        self._emit_state_idle()

        def _worker():
            def cb(pct: int, msg: str) -> None:
                with self.lock:
                    self.busy_pct = pct
                    self.busy_msg = msg
                self._emit_progress_idle(True, "export", pct, msg)

            try:
                saved = rf_mod.export_rootfs(rf, out, progress_cb=cb, cancel_ev=cancel_ev)
                with self.lock:
                    self.last_notice = f"Saved: {saved}"
            except rf_mod.ImportCancelled:
                with self.lock:
                    self.last_notice = "Backup cancelled"
            except Exception as exc:
                with self.lock:
                    self.last_error = str(exc)
            finally:
                with self.lock:
                    self.busy = False
                    self.busy_op = ""
                    self.busy_pct = 0
                    self.busy_msg = ""
                    self.cancel_ev = None
                self._emit_progress_idle(False, "", 0, "")
                self._emit_state_idle()

        threading.Thread(target=_worker, daemon=True).start()
        return dbus.String(json.dumps({"ok": True}))

    @dbus.service.method(IFACE, in_signature="", out_signature="b")
    def CancelTask(self):
        with self.lock:
            ev = self.cancel_ev
        if ev is not None:
            ev.set()
            return dbus.Boolean(True)
        return dbus.Boolean(False)

    @dbus.service.method(IFACE, in_signature="b", out_signature="s")
    def RemoveRootfs(self, delete_files: bool):
        st, _ = self._running_status()
        if st != "stopped":
            return dbus.String(json.dumps({"ok": False, "error": "Stop MeeGo first"}))
        with self.lock:
            if self.busy:
                return dbus.String(json.dumps({"ok": False, "error": "Busy"}))
            cfg = dict(self.cfg)
        rf = rf_mod.resolve_rootfs(cfg)
        try:
            if cfg.get("rootfs_path"):
                cfg["rootfs_path"] = ""
                saved = rf_mod.save_config(cfg)
                with self.lock:
                    self.cfg = saved
            if bool(delete_files) and self._is_managed_rootfs(rf) and rf_mod.is_valid_rootfs(rf):
                rf_mod.remove_rootfs(rf)
            with self.lock:
                self.last_error = ""
                self.last_notice = "Rootfs removed" if (bool(delete_files) and self._is_managed_rootfs(rf)) else "Rootfs unlinked"
            self._schedule_size_refresh(force=True)
            self._emit_state_idle()
            return dbus.String(json.dumps({"ok": True}))
        except Exception as exc:
            with self.lock:
                self.last_error = str(exc)
            self._emit_state_idle()
            return dbus.String(json.dumps({"ok": False, "error": str(exc)}))

    @dbus.service.method(IFACE, in_signature="", out_signature="s")
    def RefreshChecks(self):
        with self.lock:
            self.checks = {}
        self._emit_state_idle()
        self._start_checks_async()
        self._schedule_size_refresh(force=True)
        return dbus.String(json.dumps({"ok": True}))

    @dbus.service.method(IFACE, in_signature="i", out_signature="s")
    def GetLog(self, max_lines: int):
        n = max(10, min(1000, int(max_lines)))
        lp = self.rt_dir / "launcher.log"
        if not lp.is_file():
            return dbus.String("")
        try:
            data = lp.read_bytes()
            if len(data) > 256 * 1024:
                data = data[-256 * 1024 :]
            lines = data.decode("utf-8", errors="replace").splitlines()
            return dbus.String("\n".join(lines[-n:]))
        except OSError as exc:
            return dbus.String(f"(log read error: {exc})")


def main() -> int:
    ap = argparse.ArgumentParser(description="umeego session D-Bus manager daemon")
    ap.add_argument("--parent-pid", type=int, default=0)
    ap.add_argument("--ready-file", default="")
    args = ap.parse_args()

    xdg_rt = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    os.environ.setdefault("XDG_RUNTIME_DIR", xdg_rt)
    os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={xdg_rt}/dbus/user_bus_socket")

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    loop = GLib.MainLoop()
    bus = dbus.SessionBus()
    try:
        ManagerService(bus, loop, args.parent_pid)
    except dbus.exceptions.NameExistsException:
        if args.ready_file:
            try:
                Path(args.ready_file).write_text("existing\n", encoding="ascii")
            except OSError:
                pass
        return 0

    if args.ready_file:
        try:
            Path(args.ready_file).write_text(f"{os.getpid()}\n", encoding="ascii")
        except OSError:
            pass

    def _on_sig(_s, _f):
        GLib.idle_add(loop.quit)

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)
    loop.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
