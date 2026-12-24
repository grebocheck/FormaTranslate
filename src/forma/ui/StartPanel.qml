import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: start
    implicitHeight: 0; implicitWidth: 0
    required property var shell
    readonly property bool needsSetup: !!shell.connectionError && !backend.settingsLoading
    contentWidth: availableWidth; contentHeight: scene.height; clip: true
    ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
    ScrollBar.vertical: PageControls.ReadingScrollBar { }
    Item {
        id: scene; width: start.availableWidth; height: Math.max(start.availableHeight, content.implicitHeight + 24)
        ColumnLayout {
            id: content
            width: Math.min(520, parent.width - 24); anchors.centerIn: parent; spacing: 12
            Image {
                visible: start.availableHeight > 325
                Layout.preferredWidth: 48; Layout.preferredHeight: 48; sourceSize.width: 96; sourceSize.height: 96
                source: "forma.svg"; Layout.alignment: Qt.AlignHCenter
            }
            PageControls.Heading {
                text: qsTr("Перетягніть документи сюди")
                Layout.fillWidth: true; font.pixelSize: 21; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap
            }
            PageControls.Caption {
                Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap
                text: start.needsSetup ? qsTr("Спробуйте готовий приклад Word і Excel без API-ключа.")
                    : qsTr("Додайте документи до сесії, щоб почати переклад.")
            }
            RowLayout {
                Layout.alignment: Qt.AlignHCenter; spacing: 8
                PageControls.Action {
                    objectName: "addSessionDocumentsButton"; text: qsTr("Додати файли"); iconName: "add"
                    primary: !start.needsSetup
                    enabled: backend.canAddDocuments && !start.shell.reviewLocked; onClicked: backend.pickDocuments()
                }
                PageControls.Action {
                    objectName: "demoStartButton"; text: qsTr("Спробувати демо"); iconName: "play"
                    primary: start.needsSetup; enabled: !start.shell.reviewLocked; onClicked: start.shell.openDemo()
                }
            }
            PageControls.Divider { visible: start.needsSetup; Layout.topMargin: 6 }
            PageControls.Caption {
                text: qsTr("Для власних документів виберіть підключення")
                visible: start.needsSetup; Layout.fillWidth: true; wrapMode: Text.WordWrap; horizontalAlignment: Text.AlignHCenter
            }
            RowLayout {
                Layout.alignment: Qt.AlignHCenter; spacing: 8; visible: start.needsSetup
                PageControls.Action {
                    objectName: "cloudStartButton"; text: qsTr("Власний API-ключ"); iconName: "connect"
                    enabled: !backend.busy && !start.shell.reviewLocked; onClicked: start.shell.configureConnection()
                }
                PageControls.Action {
                    objectName: "localStartButton"; text: qsTr("Локальна модель"); iconName: "monitor"
                    enabled: !backend.busy && !start.shell.reviewLocked; onClicked: start.shell.openLocalGuide("ollama")
                }
            }
        }
    }
}
