import QtQuick 2.4
import Lomiri.Components 1.3
import io.thp.pyotherside 1.5

MainView {
    id: app
    applicationName: "umeego"
    automaticOrientation: true
    backgroundColor: theme.palette.normal.background

    property bool isZh: Qt.locale().name.indexOf("zh") === 0
    property bool backendReady: false
    property bool refreshing: false
    property bool launching: false
    property string logText: ""
    property bool busy: false
    property string busyOp: ""
    property int busyPct: 0
    property string busyMsg: ""
    property string bridgeError: ""
    property string pythonPath: decodeURIComponent(Qt.resolvedUrl("../bin").toString().replace(/^file:\/\//, ""))
    property var state: ({
        version: "0.4.2",
        status: "stopped",
        pid: 0,
        rootfs: "",
        rootfs_valid: false,
        rootfs_size_bytes: 0,
        rootfs_is_managed: false,
        rootfs_meta: {},
        free_bytes: 0,
        downloads_dir: "",
        config: {
            rootfs_path: "",
            rotate: 270,
            block_gestures: true,
            multitouch: true,
            compositor: true,
            peripherals: true,
            camera: true,
            feedback: true,
            auto_rotate: true,
            im: true,
            lis3_map: "x,y,z",
            cam_flip_rear: "none",
            cam_flip_front: "none"
        },
        busy: false,
        busy_op: "",
        busy_pct: 0,
        busy_msg: "",
        last_error: "",
        last_notice: "",
        checks: {},
        pinned_fw_name: "DFL61_HARMATTAN_40.2012.21-3_PR_LEGACY_001-OEM1-958_ARM.bin"
    })

    function tr2(zh, en) {
        return isZh ? zh : en
    }

    function fmtBytes(b) {
        var n = Number(b || 0)
        if (n <= 0) return "0 B"
        var units = ["B", "KB", "MB", "GB", "TB"]
        var idx = 0
        while (n >= 1024 && idx < units.length - 1) {
            n = n / 1024.0
            idx += 1
        }
        return (idx >= 2 ? n.toFixed(2) : Math.round(n)) + " " + units[idx]
    }

    function isImageFile(name) {
        var n = String(name || "").toLowerCase()
        return /\.(gz|tgz|tar|xz|txz|bz2|tbz2|bin|ext4|img|raw)$/.test(n)
    }

    function defaultPickerDir() {
        if (state && state.downloads_dir) return state.downloads_dir
        return "/home/phablet"
    }

    function _parse(raw) {
        if (!raw) return null
        if (typeof raw === "string") {
            try {
                return JSON.parse(raw)
            } catch (e) {
                console.log("umeego state parse error:", e)
                return null
            }
        }
        return raw
    }

    function _applyState(raw) {
        var parsed = _parse(raw)
        if (!parsed) return
        if (parsed.ok === false && parsed.status === undefined) {
            app.backendReady = false
            app.bridgeError = parsed.error || "D-Bus backend unavailable"
            return
        }
        app.bridgeError = ""
        app.state = parsed
        app.busy = !!parsed.busy
        app.busyOp = parsed.busy_op || ""
        app.busyPct = parsed.busy_pct || 0
        app.busyMsg = parsed.busy_msg || ""
        app.backendReady = true
        if (app.launching) {
            if (parsed.status !== "stopped" && parsed.status !== "starting") {
                app.launching = false
            } else if (!parsed.busy && parsed.last_error && parsed.status === "stopped") {
                app.launching = false
            }
        }
    }

    function _call(method, args, cb) {
        bridge.call("umeego_bridge.call", [method].concat(args || []), function(res) {
            if (cb) cb(res)
        })
    }

    function refresh() {
        if (app.refreshing) return
        app.refreshing = true
        _call("GetState", [], function(res) {
            app.refreshing = false
            app._applyState(res)
        })
    }

    function saveConfig(cfg) {
        _call("SaveConfig", [JSON.stringify(cfg)], function(res) {
            app._applyState(res)
        })
    }

    function launch() {
        if (app.launching || app.busy) return
        app.launching = true
        _call("Launch", [], function(res) {
            var r = app._parse(res)
            if (!r || !r.ok || r.already_running) {
                app.launching = false
                app.refresh()
            }
        })
    }

    function stop() {
        _call("Stop", [], function() {
            app.launching = false
            app.refresh()
        })
    }

    function importRootfs(path) {
        if (!path) return
        _call("ImportRootfs", [String(path)], function(res) {
            var r = app._parse(res)
            if (r && r.ok === false && r.error) {
                console.log("umeego import rejected:", r.error)
            }
            app.refresh()
        })
    }

    function exportRootfs(path) {
        _call("ExportRootfs", [String(path || "")], function() {
            app.refresh()
        })
    }

    function cancelTask() {
        _call("CancelTask", [], function() {
            app.refresh()
        })
    }

    function removeRootfs(deleteFiles) {
        _call("RemoveRootfs", [!!deleteFiles], function() {
            app.refresh()
        })
    }

    function refreshChecks() {
        _call("RefreshChecks", [], function() {
            app.refresh()
        })
    }

    function fetchLog() {
        _call("GetLog", [300], function(res) {
            app.logText = res || ""
        })
    }

    Python {
        id: bridge
        Component.onCompleted: {
            addImportPath(app.pythonPath)
            importModule("umeego_bridge", function() {
                app.refresh()
                pollTimer.start()
            })
        }
        onError: {
            app.bridgeError = traceback || "Python bridge error"
            console.log("umeego python error: " + traceback)
        }
    }

    Timer {
        id: pollTimer
        interval: 600
        repeat: true
        running: false
        onTriggered: app.refresh()
    }

    PageStack {
        id: pageStack
        anchors.fill: parent
        Component.onCompleted: push(Qt.resolvedUrl("pages/MainPage.qml"))
    }
}
