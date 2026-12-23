import QtQuick 2.4
import Lomiri.Components 1.3
import Lomiri.Components.ListItems 1.3 as ListItem

Page {
    id: page

    property var rotates: [270, 90, 0, 180]
    property var lis3Maps: [
        "x,y,z", "y,-x,z", "-x,-y,z", "-y,x,z",
        "x,-y,-z", "-x,y,-z", "y,x,-z", "-y,-x,-z"
    ]
    property var flips: [
        "none", "clockwise", "rotate-180", "counterclockwise",
        "horizontal-flip", "vertical-flip"
    ]

    property bool _ready: false
    Component.onCompleted: _ready = true

    function _update(key, val) {
        if (!_ready) return
        var cur = app.state.config || {}
        if (cur[key] === val) return
        var next = {}
        for (var k in cur) next[k] = cur[k]
        next[key] = val
        app.saveConfig(next)
    }

    function _idxOf(arr, val) {
        var i = arr.indexOf(val)
        return i >= 0 ? i : 0
    }

    header: PageHeader {
        id: header
        title: app.tr2("高级设置", "Settings")
        subtitle: app.tr2("下次启动 MeeGo 时生效", "Takes effect on next launch")
        flickable: flick
        leadingActionBar.actions: [
            Action {
                iconName: "back"
                text: app.tr2("返回", "Back")
                onTriggered: pageStack.pop()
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
            spacing: units.gu(0.4)

            Item {
                width: 1
                height: units.gu(1)
            }

            OptionSelector {
                x: units.gu(2)
                width: parent.width - units.gu(4)
                text: app.tr2("画面旋转", "Rotation")
                model: page.rotates
                delegate: OptionSelectorDelegate { text: modelData + "°" }
                selectedIndex: page._idxOf(page.rotates, (app.state.config || {}).rotate)
                onSelectedIndexChanged: {
                    if (selectedIndex >= 0) page._update("rotate", page.rotates[selectedIndex])
                }
            }

            ListItem.Standard {
                text: app.tr2("屏蔽系统手势", "Override edge gestures")
                control: Switch {
                    checked: !!(app.state.config || {}).block_gestures
                    onTriggered: page._update("block_gestures", checked)
                }
            }

            ListItem.Standard {
                text: app.tr2("外设与传感器桥接", "Peripheral & sensor bridge")
                control: Switch {
                    checked: !!(app.state.config || {}).peripherals
                    onTriggered: page._update("peripherals", checked)
                }
            }

            ListItem.Standard {
                text: app.tr2("相机桥接", "Camera bridge")
                control: Switch {
                    checked: !!(app.state.config || {}).camera
                    onTriggered: page._update("camera", checked)
                }
            }

            ListItem.Standard {
                text: app.tr2("多点触控与硬件按键", "Multi-touch & keys")
                control: Switch {
                    checked: !!(app.state.config || {}).multitouch
                    onTriggered: page._update("multitouch", checked)
                }
            }

            ListItem.Standard {
                text: app.tr2("硬件 GLES2 加速", "Hardware GLES2")
                control: Switch {
                    checked: !!(app.state.config || {}).compositor
                    onTriggered: page._update("compositor", checked)
                }
            }

            OptionSelector {
                x: units.gu(2)
                width: parent.width - units.gu(4)
                text: app.tr2("重力传感器轴映射", "Accelerometer map")
                model: page.lis3Maps
                delegate: OptionSelectorDelegate { text: modelData }
                selectedIndex: page._idxOf(page.lis3Maps, (app.state.config || {}).lis3_map)
                onSelectedIndexChanged: {
                    if (selectedIndex >= 0) page._update("lis3_map", page.lis3Maps[selectedIndex])
                }
            }

            OptionSelector {
                x: units.gu(2)
                width: parent.width - units.gu(4)
                text: app.tr2("后置相机翻转", "Rear camera flip")
                model: page.flips
                delegate: OptionSelectorDelegate { text: modelData }
                selectedIndex: page._idxOf(page.flips, (app.state.config || {}).cam_flip_rear)
                onSelectedIndexChanged: {
                    if (selectedIndex >= 0) page._update("cam_flip_rear", page.flips[selectedIndex])
                }
            }

            OptionSelector {
                x: units.gu(2)
                width: parent.width - units.gu(4)
                text: app.tr2("前置相机翻转", "Front camera flip")
                model: page.flips
                delegate: OptionSelectorDelegate { text: modelData }
                selectedIndex: page._idxOf(page.flips, (app.state.config || {}).cam_flip_front)
                onSelectedIndexChanged: {
                    if (selectedIndex >= 0) page._update("cam_flip_front", page.flips[selectedIndex])
                }
            }
        }
    }
}
