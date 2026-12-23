#!/usr/bin/env python3
"""PyOtherSide bridge from the Lomiri QML UI to org.medroid.Manager."""
from __future__ import annotations

import json
from typing import Any

import dbus

BUS_NAME = "org.medroid.Manager"
OBJ_PATH = "/org/medroid/Manager"
IFACE = "org.medroid.Manager"


def _iface():
    bus = dbus.SessionBus()
    return dbus.Interface(bus.get_object(BUS_NAME, OBJ_PATH), IFACE)


def _err(exc: Exception) -> str:
    return json.dumps({"ok": False, "error": str(exc)}, separators=(",", ":"))


def call(method: str, *args: Any) -> Any:
    try:
        iface = _iface()
        if method == "GetState":
            return str(iface.GetState())
        if method == "SaveConfig":
            return str(iface.SaveConfig(str(args[0] if args else "{}")))
        if method == "Launch":
            return str(iface.Launch())
        if method == "Stop":
            return str(iface.Stop())
        if method == "ImportRootfs":
            return str(iface.ImportRootfs(str(args[0] if args else "")))
        if method == "ExportRootfs":
            return str(iface.ExportRootfs(str(args[0] if args else "")))
        if method == "RemoveRootfs":
            return str(iface.RemoveRootfs(bool(args[0]) if args else False))
        if method == "RefreshChecks":
            return str(iface.RefreshChecks())
        if method == "GetLog":
            return str(iface.GetLog(int(args[0]) if args else 300))
        if method == "CancelTask":
            return bool(iface.CancelTask())
        return _err(ValueError(f"Unknown manager method: {method}"))
    except Exception as exc:
        return _err(exc)
