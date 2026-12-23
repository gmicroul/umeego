import QtQuick 2.4
import Lomiri.Components 1.3

Page {
    id: page

    Component.onCompleted: app.fetchLog()

    header: PageHeader {
        id: header
        title: app.tr2("运行日志", "Launcher Log")
        flickable: flick
        leadingActionBar.actions: [
            Action {
                iconName: "back"
                text: app.tr2("返回", "Back")
                onTriggered: pageStack.pop()
            }
        ]
        trailingActionBar.actions: [
            Action {
                iconName: "reload"
                text: app.tr2("刷新", "Refresh")
                onTriggered: app.fetchLog()
            },
            Action {
                iconName: "edit-copy"
                text: app.tr2("复制日志", "Copy log")
                enabled: app.logText.length > 0
                onTriggered: Clipboard.push(app.logText)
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
            spacing: units.gu(1)

            Item {
                width: 1
                height: units.gu(1)
            }

            Label {
                x: units.gu(2)
                width: parent.width - units.gu(4)
                visible: app.logText.length === 0
                text: app.tr2("暂无日志。", "No log output yet.")
                color: Theme.palette.normal.backgroundSecondaryText
                fontSize: "small"
                wrapMode: Text.WordWrap
            }

            Label {
                x: units.gu(2)
                width: parent.width - units.gu(4)
                visible: app.logText.length > 0
                text: app.logText
                color: Theme.palette.normal.backgroundText
                fontSize: "x-small"
                font.family: "monospace"
                wrapMode: Text.WrapAnywhere
            }
        }
    }
}
