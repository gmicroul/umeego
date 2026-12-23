import QtQuick 2.4
import QtQuick.Layouts 1.1
import Lomiri.Components 1.3
import Lomiri.Components.ListItems 1.3 as ListItem
import Qt.labs.folderlistmodel 2.15

Page {
    id: page

    property string currentPath: app.defaultPickerDir()

    function parentPath(p) {
        var s = String(p || "").replace(/\/+$/, "")
        if (!s || s === "/") return "/"
        var idx = s.lastIndexOf("/")
        if (idx <= 0) return "/"
        return s.substring(0, idx)
    }

    function normalizePath(p) {
        var s = String(p || "").trim()
        if (s.indexOf("file://") === 0) {
            s = decodeURIComponent(s.substring(7))
        }
        return s
    }

    function navigate(p) {
        var s = normalizePath(p)
        if (!s) return
        if (app.isImageFile(s)) {
            selectFile(s)
            return
        }
        page.currentPath = s
        pathField.text = s
    }

    function goUp() {
        navigate(parentPath(currentPath))
    }

    function goHome() {
        navigate("/home/phablet")
    }

    function selectFile(filePath) {
        app.importRootfs(filePath)
        pageStack.pop()
    }

    header: PageHeader {
        id: header
        title: app.tr2("选择 MeeGo 系统镜像", "Select MeeGo image")
        leadingActionBar.actions: [
            Action {
                iconName: "back"
                text: app.tr2("返回", "Back")
                onTriggered: pageStack.pop()
            }
        ]
        trailingActionBar.actions: [
            Action {
                iconName: "go-up"
                text: app.tr2("上级目录", "Up")
                onTriggered: page.goUp()
            },
            Action {
                iconName: "home"
                text: app.tr2("主目录", "Home")
                onTriggered: page.goHome()
            }
        ]
    }

    FolderListModel {
        id: folderModel
        folder: page.currentPath.length > 0 ? "file://" + encodeURI(page.currentPath) : ""
        showDirs: true
        showFiles: true
        showHidden: false
        showDirsFirst: true
        sortField: FolderListModel.Name
    }

    Item {
        id: content

        anchors {
            top: header.bottom
            left: parent.left
            right: parent.right
            bottom: parent.bottom
        }

        RowLayout {
            id: pathRow
            anchors {
                top: parent.top
                topMargin: units.gu(1)
                left: parent.left
                leftMargin: units.gu(2)
                right: parent.right
                rightMargin: units.gu(2)
            }
            spacing: units.gu(1)

            TextField {
                id: pathField
                Layout.fillWidth: true
                text: page.currentPath
                placeholderText: app.tr2("目录或镜像文件路径", "Directory or image file path")
                onAccepted: page.navigate(text)
            }

            Button {
                Layout.preferredWidth: units.gu(9)
                text: app.tr2("转到", "Go")
                onClicked: page.navigate(pathField.text)
            }
        }

        Label {
            id: statusLabel
            anchors {
                top: pathRow.bottom
                topMargin: units.gu(1)
                left: parent.left
                leftMargin: units.gu(2)
                right: parent.right
                rightMargin: units.gu(2)
            }
            visible: folderModel.status === FolderListModel.Loading
                || (folderModel.status === FolderListModel.Ready && folderModel.count === 0)
            text: folderModel.status === FolderListModel.Loading
                ? app.tr2("正在读取目录...", "Loading directory...")
                : app.tr2("目录为空或无法读取。", "Directory is empty or cannot be read.")
            color: Theme.palette.normal.backgroundSecondaryText
            fontSize: "small"
            wrapMode: Text.WordWrap
        }

        ListView {
            id: list
            anchors {
                top: pathRow.bottom
                topMargin: units.gu(1)
                left: parent.left
                right: parent.right
                bottom: parent.bottom
            }
            clip: true
            model: folderModel
            delegate: ListItem.Standard {
                width: ListView.view.width
                visible: model.fileIsDir || app.isImageFile(model.fileName)
                height: visible ? units.gu(7) : 0
                text: model.fileName
                iconName: model.fileIsDir ? "folder" : "document-open"
                progression: model.fileIsDir
                onClicked: {
                    if (model.fileIsDir) {
                        page.navigate(model.filePath)
                    } else {
                        page.selectFile(model.filePath)
                    }
                }
            }
        }
    }
}
