import QtQuick 2.4
import Lomiri.Components 1.3
import Lomiri.Components.ListItems 1.3 as ListItem
import Lomiri.Components.Popups 1.3

Page {
    id: page

    function checksDone() {
        return app.backendReady && app.state.checks && app.state.checks.ready_to_run !== undefined
    }

    function envSupported() {
        return checksDone() && app.state.checks.ready_to_run === true
    }

    function requiredChecks() {
        var c = app.state.checks || {}
        return [
            { name: app.tr2("AArch32 内核支持", "AArch32 EL0 support"), item: c.compat_aarch32 },
            { name: app.tr2("用户命名空间 (unshare)", "User namespaces (unshare)"), item: c.userns },
            { name: app.tr2("Wayland 与手势扩展", "Wayland & gesture ext"), item: c.wayland },
            { name: app.tr2("内置 Xvfb 显示服务", "Bundled Xvfb server"), item: c.xvfb }
        ]
    }

    function optionalSummary() {
        var c = app.state.checks || {}
        function mark(x) { return (x && x.ok) ? "✓" : "–" }
        var parts = [
            "EGL " + mark(c.egl),
            app.tr2("外设 ", "Periph ") + mark(c.dbus_gi),
            app.tr2("相机 ", "Cam ") + mark(c.camera),
            app.tr2("传感器 ", "Sensors ") + mark(c.sensorfw),
            app.tr2("可用 ", "Free ") + app.fmtBytes(app.state.free_bytes)
        ]
        return parts.join("  ·  ")
    }

    function overallTitle() {
        if (!app.backendReady) return app.tr2("正在连接后端服务...", "Connecting to backend...")
        if (!checksDone()) return app.tr2("正在检测环境...", "Checking environment...")
        if (!envSupported()) return app.tr2("当前设备不支持", "Device not supported")
        if (app.busy) return app.tr2("正在加载镜像...", "Loading image...")
        if (!app.state.rootfs_valid) return app.tr2("环境支持，请加载镜像", "Supported — load image")
        if (app.launching || app.state.status === "starting") return app.tr2("正在启动...", "Starting...")
        if (app.state.status === "running") return app.tr2("MeeGo 运行中", "MeeGo running")
        if (app.state.status === "paused") return app.tr2("MeeGo 已暂停", "MeeGo paused")
        return app.tr2("准备就绪", "Ready to launch")
    }

    function overallColor() {
        if (!app.backendReady || !checksDone()) return Theme.palette.normal.backgroundSecondaryText
        if (!envSupported()) return LomiriColors.red
        if (app.state.status === "running") return LomiriColors.green
        if (app.state.status === "paused") return LomiriColors.orange
        return Theme.palette.normal.backgroundText
    }

    function confirmRemove() {
        PopupUtils.open(removeDialog)
    }

    Component {
        id: removeDialog
        Dialog {
            id: dlg
            title: app.state.rootfs_is_managed
                ? app.tr2("移除当前镜像？", "Remove image?")
                : app.tr2("取消镜像关联？", "Unlink image?")
            text: app.state.rootfs_is_managed
                ? app.tr2("将删除已导入的镜像文件。", "The imported image files will be deleted.")
                : app.tr2("仅取消关联，不删除原文件。", "The image file will be left in place.")
            Button {
                text: app.tr2("取消", "Cancel")
                onClicked: PopupUtils.close(dlg)
            }
            Button {
                text: app.tr2("确定", "Confirm")
                color: LomiriColors.red
                onClicked: {
                    PopupUtils.close(dlg)
                    app.removeRootfs(!!app.state.rootfs_is_managed)
                }
            }
        }
    }

    header: PageHeader {
        id: header
        title: "umeego"
        subtitle: "MeeGo 1.2 Harmattan PR1.3"
        flickable: flick
        trailingActionBar.actions: [
            Action {
                iconName: "settings"
                text: app.tr2("高级设置", "Settings")
                onTriggered: pageStack.push(Qt.resolvedUrl("SettingsPage.qml"))
            },
            Action {
                iconName: "info"
                text: app.tr2("查看日志", "View Log")
                onTriggered: {
                    app.fetchLog()
                    pageStack.push(Qt.resolvedUrl("LogPage.qml"))
                }
            },
            Action {
                iconName: "reload"
                text: app.tr2("重新检测环境", "Re-check environment")
                enabled: !app.busy
                onTriggered: app.refreshChecks()
            },
            Action {
                iconName: "delete"
                text: app.state.rootfs_is_managed
                    ? app.tr2("移除当前镜像", "Remove image")
                    : app.tr2("取消镜像关联", "Unlink image")
                enabled: app.state.rootfs_valid && app.state.status === "stopped" && !app.busy
                onTriggered: page.confirmRemove()
            }
        ]
    }

    Flickable {
        id: flick
        anchors.fill: parent
        contentWidth: width
        contentHeight: col.height + units.gu(4)
        boundsBehavior: Flickable.DragAndOvershootBounds

        Column {
            id: col
            width: flick.width
            spacing: units.gu(1.2)

            Item {
                width: 1
                height: units.gu(1)
            }

            Row {
                x: units.gu(2)
                width: parent.width - units.gu(4)
                spacing: units.gu(1.5)

                Image {
                    source: Qt.resolvedUrl("../umeego.png")
                    width: units.gu(8)
                    height: units.gu(8)
                    smooth: true
                    anchors.verticalCenter: parent.verticalCenter
                }

                Column {
                    width: parent.width - units.gu(8) - units.gu(1.5)
                    anchors.verticalCenter: parent.verticalCenter
                    spacing: units.gu(0.3)

                    Label {
                        width: parent.width
                        text: page.overallTitle()
                        color: page.overallColor()
                        fontSize: "large"
                        wrapMode: Text.WordWrap
                    }

                    Label {
                        width: parent.width
                        text: {
                            var c = app.state.checks || {}
                            var dev = c.device_name || "Ubuntu Touch"
                            var scr = c.screen ? (" · " + c.screen) : ""
                            return dev + scr
                        }
                        color: Theme.palette.normal.backgroundSecondaryText
                        fontSize: "small"
                        elide: Text.ElideRight
                    }
                }
            }

            Rectangle {
                visible: !!app.state.last_error || (!!app.bridgeError && !app.backendReady)
                x: units.gu(2)
                width: parent.width - units.gu(4)
                height: errLbl.height + units.gu(2)
                radius: units.gu(0.5)
                color: Qt.rgba(0.85, 0.2, 0.2, 0.18)
                border.color: Qt.rgba(1.0, 0.4, 0.4, 0.6)
                border.width: 1

                Label {
                    id: errLbl
                    anchors.centerIn: parent
                    width: parent.width - units.gu(2)
                    text: app.state.last_error || app.bridgeError || ""
                    color: Theme.palette.normal.backgroundText
                    fontSize: "small"
                    wrapMode: Text.WordWrap
                }
            }

            Rectangle {
                visible: !!app.state.last_notice
                x: units.gu(2)
                width: parent.width - units.gu(4)
                height: noticeLbl.height + units.gu(2)
                radius: units.gu(0.5)
                color: Qt.rgba(0.2, 0.55, 0.85, 0.16)
                border.color: Qt.rgba(0.4, 0.7, 1.0, 0.5)
                border.width: 1

                Label {
                    id: noticeLbl
                    anchors.centerIn: parent
                    width: parent.width - units.gu(2)
                    text: app.state.last_notice || ""
                    color: Theme.palette.normal.backgroundText
                    fontSize: "small"
                    wrapMode: Text.WordWrap
                }
            }

            ListItem.Header {
                text: app.tr2("1. 环境检测", "1. Environment Check")
            }

            ActivityIndicator {
                visible: !page.checksDone() && app.backendReady
                running: visible
                anchors.horizontalCenter: parent.horizontalCenter
            }

            Repeater {
                model: page.checksDone() ? page.requiredChecks() : []

                delegate: Item {
                    x: units.gu(2)
                    width: col.width - units.gu(4)
                    height: checkLabel.height + units.gu(0.4)

                    Label {
                        id: checkMark
                        width: units.gu(2)
                        text: (modelData.item && modelData.item.ok) ? "✓" : "✗"
                        color: (modelData.item && modelData.item.ok) ? LomiriColors.green : LomiriColors.red
                        font.bold: true
                        fontSize: "small"
                    }

                    Label {
                        id: checkLabel
                        anchors.left: checkMark.right
                        anchors.leftMargin: units.gu(0.5)
                        width: parent.width - units.gu(2.5)
                        text: modelData.name + (modelData.item && !modelData.item.ok && modelData.item.detail
                                                 ? (" — " + modelData.item.detail) : "")
                        color: (modelData.item && modelData.item.ok)
                            ? Theme.palette.normal.backgroundText
                            : LomiriColors.red
                        fontSize: "small"
                        wrapMode: Text.WordWrap
                    }
                }
            }

            Label {
                visible: page.checksDone()
                x: units.gu(2)
                width: parent.width - units.gu(4)
                text: page.optionalSummary()
                color: Theme.palette.normal.backgroundSecondaryText
                fontSize: "x-small"
                wrapMode: Text.WordWrap
            }

            Label {
                visible: page.checksDone() && !page.envSupported()
                x: units.gu(2)
                width: parent.width - units.gu(4)
                text: app.tr2(
                    "必选项未全部通过，无法在此设备上运行 MeeGo。请点击右上角刷新按钮重新检测环境。",
                    "Required checks failed; this device cannot run MeeGo. Tap refresh to re-check."
                )
                color: LomiriColors.red
                fontSize: "small"
                wrapMode: Text.WordWrap
            }

            ListItem.Header {
                visible: page.envSupported()
                text: app.tr2("2. 系统镜像", "2. System Image")
            }

            Column {
                visible: page.envSupported() && app.busy
                width: parent.width
                spacing: units.gu(0.8)

                ProgressBar {
                    x: units.gu(2)
                    width: parent.width - units.gu(4)
                    minimumValue: 0
                    maximumValue: 100
                    value: app.busyPct
                }

                Label {
                    x: units.gu(2)
                    width: parent.width - units.gu(4)
                    text: app.busyMsg || (app.busyPct + "%")
                    color: Theme.palette.normal.backgroundSecondaryText
                    fontSize: "small"
                    wrapMode: Text.WordWrap
                }

                Button {
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: app.tr2("取消", "Cancel")
                    onClicked: app.cancelTask()
                }
            }

            Label {
                visible: page.envSupported() && !app.busy && !app.state.rootfs_valid
                x: units.gu(2)
                width: parent.width - units.gu(4)
                wrapMode: Text.WordWrap
                fontSize: "small"
                color: Theme.palette.normal.backgroundSecondaryText
                text: app.tr2(
                    "请从文件系统选择已准备好的 MeeGo PR1.3 镜像（如 meego-n9-pr13-rootfs.tar.gz），或官方 Nokia N9 PR1.3 固件（.bin）。",
                    "Pick a prepared MeeGo PR1.3 image (e.g. meego-n9-pr13-rootfs.tar.gz) or official Nokia N9 PR1.3 firmware (.bin)."
                )
            }

            Column {
                visible: page.envSupported() && !app.busy && app.state.rootfs_valid
                x: units.gu(2)
                width: parent.width - units.gu(4)
                spacing: units.gu(0.3)

                Label {
                    width: parent.width
                    text: app.tr2("已加载镜像", "Loaded image") + ": " + (app.state.rootfs_size_bytes > 0
                        ? app.fmtBytes(app.state.rootfs_size_bytes)
                        : app.tr2("就绪", "Ready"))
                    color: Theme.palette.normal.backgroundText
                    fontSize: "small"
                    wrapMode: Text.WordWrap
                }

                Label {
                    visible: !!app.state.rootfs
                    width: parent.width
                    text: app.state.rootfs || ""
                    color: Theme.palette.normal.backgroundSecondaryText
                    fontSize: "x-small"
                    wrapMode: Text.WrapAnywhere
                }
            }

            Button {
                visible: page.envSupported() && !app.busy && !app.state.rootfs_valid
                anchors.horizontalCenter: parent.horizontalCenter
                width: Math.min(parent.width - units.gu(4), units.gu(32))
                text: app.tr2("从文件系统加载镜像", "Load image from files")
                onClicked: pageStack.push(Qt.resolvedUrl("FilePickerPage.qml"))
            }

            Item {
                visible: page.envSupported() && app.state.rootfs_valid && !app.busy
                width: 1
                height: units.gu(0.5)
            }

            ActivityIndicator {
                visible: page.envSupported() && app.state.rootfs_valid && (app.launching || app.state.status === "starting")
                running: visible
                anchors.horizontalCenter: parent.horizontalCenter
            }

            Button {
                visible: page.envSupported() && app.state.rootfs_valid && !app.busy
                    && app.state.status === "stopped" && !app.launching
                anchors.horizontalCenter: parent.horizontalCenter
                width: Math.min(parent.width - units.gu(4), units.gu(32))
                text: app.tr2("启动 MeeGo", "Start MeeGo")
                onClicked: app.launch()
            }

            Button {
                visible: page.envSupported() && app.state.rootfs_valid && !app.busy
                    && app.state.status === "paused" && !app.launching
                anchors.horizontalCenter: parent.horizontalCenter
                width: Math.min(parent.width - units.gu(4), units.gu(32))
                text: app.tr2("继续 MeeGo", "Resume MeeGo")
                onClicked: app.launch()
            }

            Button {
                visible: page.envSupported() && app.state.rootfs_valid && !app.busy
                    && (app.state.status === "running" || app.state.status === "paused")
                anchors.horizontalCenter: parent.horizontalCenter
                width: Math.min(parent.width - units.gu(4), units.gu(32))
                text: app.tr2("停止 MeeGo", "Stop MeeGo")
                onClicked: app.stop()
            }

            Button {
                visible: page.envSupported() && app.state.rootfs_valid && !app.busy
                    && app.state.status === "stopped" && !app.launching
                anchors.horizontalCenter: parent.horizontalCenter
                width: Math.min(parent.width - units.gu(4), units.gu(24))
                text: app.tr2("更换镜像", "Change image")
                onClicked: pageStack.push(Qt.resolvedUrl("FilePickerPage.qml"))
            }

            Label {
                visible: page.envSupported() && app.state.rootfs_valid && !app.busy
                x: units.gu(2)
                width: parent.width - units.gu(4)
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
                fontSize: "x-small"
                color: Theme.palette.normal.backgroundSecondaryText
                text: (app.state.status === "running" || app.state.status === "paused")
                    ? app.tr2("MeeGo 运行中：请从多任务卡片切回 MeeGo 窗口，勿关闭本应用。", "MeeGo is running: switch back from multitasking; keep this app open.")
                    : app.tr2("在 MeeGo 内点击「返回 Ubuntu Touch」将停止 MeeGo 并返回宿主机。",
                              "Tap Ubuntu Touch inside MeeGo to stop MeeGo and return to the host.")
            }
        }
    }
}
