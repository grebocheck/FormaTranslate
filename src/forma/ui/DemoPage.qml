pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: page
    objectName: "demoPage"
    signal backRequested()
    property bool spreadsheet: false
    property bool translated: true
    property bool useVendor: false
    readonly property string term: useVendor ? "Vendor" : "Supplier"
    readonly property bool roomy: width >= 1030 && height >= 620
    readonly property color navy: "#193763"
    readonly property color blue: "#295ad1"
    readonly property color pale: "#ebf2ff"
    implicitWidth: 900
    implicitHeight: 540
    clip: true
    contentWidth: availableWidth
    contentHeight: body.height
    ScrollBar.vertical: PageControls.ReadingScrollBar { }
    ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
    Keys.onEscapePressed: backRequested()

    // The fixed example text stays Ukrainian/English as the interface changes.
    function sample(uk, en) { return translated ? en : uk }
    function selectTerm(vendor) {
        useVendor = vendor
        translated = true
    }

    component Choice: PageControls.Action {
        implicitHeight: 34
        leftPadding: 11
        rightPadding: 11
        subtle: !checked
    }

    component PaperText: PageControls.LabelText {
        color: page.navy
        font.pixelSize: page.roomy ? 14 : 13
    }

    component Detail: Rectangle {
        id: detail
        required property string label
        required property string value
        property bool termField: false
        Layout.fillWidth: true
        Layout.preferredWidth: 1
        implicitHeight: page.roomy ? 64 : 55
        color: page.pale
        border.color: termField ? page.blue : "transparent"
        radius: 3
        Column {
            anchors.left: parent.left
            anchors.leftMargin: 13
            anchors.verticalCenter: parent.verticalCenter
            spacing: 3
            PaperText {
                objectName: detail.termField ? "demoDocTerm" : "demoDocDate"
                text: detail.label
                color: page.blue
                font.pixelSize: 12
                font.weight: Font.DemiBold
            }
            PaperText { text: detail.value; font.pixelSize: 15; font.weight: Font.DemiBold }
        }
    }

    component TableLine: Rectangle {
        id: line
        required property string label
        required property string amount
        property string quantity: ""
        property string price: ""
        property bool heading: false
        property bool total: false
        width: parent.width
        height: page.roomy ? 37 : 31
        color: heading ? page.navy : total ? page.pale : "white"
        Rectangle {
            visible: line.heading
            anchors.right: parent.right
            height: parent.height
            width: parent.width * 0.22
            color: page.blue
        }
        Row {
            anchors.fill: parent
            Repeater {
                model: page.spreadsheet ? [line.label, line.quantity, line.price, line.amount]
                                        : [line.label, line.quantity, line.amount]
                delegate: PaperText {
                    required property string modelData
                    required property int index
                    text: modelData
                    width: line.width * (index === 0 ? (page.spreadsheet ? 0.38 : 0.56)
                            : page.spreadsheet && index === 1 ? 0.18 : 0.22)
                    height: line.height
                    leftPadding: index === 0 ? 11 : 0
                    rightPadding: index === 0 ? 0 : 10
                    verticalAlignment: Text.AlignVCenter
                    horizontalAlignment: index === 0 ? Text.AlignLeft : Text.AlignRight
                    font.pixelSize: line.heading ? (page.roomy ? 13 : 12) : (page.roomy ? 14 : 13)
                    font.weight: line.heading || line.total || index === (page.spreadsheet ? 3 : 2)
                                 ? Font.DemiBold : Font.Normal
                    color: line.heading ? "white" : line.total && index > 0 ? page.blue : page.navy
                }
            }
        }
        Rectangle {
            visible: line.total
            width: parent.width
            height: 1
            color: page.blue
        }
    }

    ColumnLayout {
        id: body
        width: page.availableWidth - 10
        height: Math.max(implicitHeight, page.availableHeight - 4)
        spacing: page.roomy ? 18 : 12

        RowLayout {
            Layout.fillWidth: true
            spacing: 12
            PageControls.Action {
                objectName: "demoBackButton"
                text: qsTr("Назад")
                iconName: "back"
                implicitHeight: 36
                onClicked: page.backRequested()
            }
            PageControls.Heading {
                Layout.fillWidth: true
                text: qsTr("Готові приклади")
                font.pixelSize: 20
                font.weight: Font.DemiBold
            }
            Icon { name: "monitor"; color: Theme.muted }
            PageControls.Caption { text: qsTr("Без запитів до API"); font.pixelSize: 13 }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: page.roomy ? 18 : 12
            PageControls.Panel {
                Layout.preferredWidth: Math.min(372, Math.max(310, body.width * 0.34))
                Layout.fillHeight: true
                implicitHeight: actions.implicitHeight + 36
                ColumnLayout {
                    id: actions
                    anchors.fill: parent
                    anchors.margins: 18
                    spacing: page.roomy ? 16 : 10
                    PageControls.Heading {
                        Layout.fillWidth: true
                        text: qsTr("Один термін у двох файлах")
                        font.weight: Font.DemiBold
                        font.pixelSize: page.roomy ? 22 : 19
                        wrapMode: Text.WordWrap
                    }
                    PageControls.Caption {
                        Layout.fillWidth: true
                        text: qsTr("Виберіть переклад і порівняйте замовлення з розрахунком.")
                        wrapMode: Text.WordWrap
                        lineHeight: 1.2
                        font.pixelSize: 14
                    }
                    Rectangle {
                        Layout.fillWidth: true
                        Layout.topMargin: 3
                        implicitHeight: 92
                        color: Theme.surfaceMuted
                        border.color: Theme.line
                        radius: Theme.radius
                        ColumnLayout {
                            anchors.fill: parent
                            anchors.margins: 10
                            spacing: 8
                            PageControls.LabelText { text: "Постачальник"; font.weight: Font.DemiBold }
                            RowLayout {
                                spacing: 6
                                uniformCellSizes: true
                                PageControls.Action {
                                    objectName: "demoSupplierButton"
                                    Layout.fillWidth: true
                                    Layout.preferredWidth: 1
                                    text: "Supplier"
                                    implicitHeight: 36
                                    checked: !page.useVendor
                                    iconName: checked ? "check" : ""
                                    onClicked: page.selectTerm(false)
                                }
                                PageControls.Action {
                                    objectName: "demoVendorButton"
                                    Layout.fillWidth: true
                                    Layout.preferredWidth: 1
                                    text: "Vendor"
                                    implicitHeight: 36
                                    checked: page.useVendor
                                    iconName: checked ? "check" : ""
                                    onClicked: page.selectTerm(true)
                                }
                            }
                        }
                    }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 6
                        Repeater {
                            model: ["Order-A17.docx", "Order-A17.xlsx"]
                            delegate: RowLayout {
                                required property string modelData
                                required property int index
                                Layout.fillWidth: true
                                spacing: 7
                                Icon { name: index === 0 ? "document" : "list"; color: Theme.muted }
                                PageControls.Caption { Layout.fillWidth: true; text: modelData; font.pixelSize: 13 }
                                PageControls.LabelText { text: page.term; color: Theme.accent; font.weight: Font.DemiBold }
                            }
                        }
                    }
                    RowLayout {
                        spacing: 10
                        Layout.topMargin: 4
                        Icon { name: "review"; color: Theme.success; width: 22; height: 22 }
                        ColumnLayout {
                            spacing: 3
                            PageControls.LabelText { text: qsTr("Суми збігаються"); font.weight: Font.DemiBold }
                            PageControls.Caption { text: "480 € + 360 € = 840 €"; font.pixelSize: 13 }
                        }
                    }
                    PageControls.Action {
                        objectName: "demoFormulasButton"
                        text: page.spreadsheet ? qsTr("Показати замовлення") : qsTr("Показати формули Excel")
                        iconName: page.spreadsheet ? "document" : "list"
                        implicitHeight: 35
                        leftPadding: 10
                        rightPadding: 10
                        onClicked: page.spreadsheet = !page.spreadsheet
                    }
                    Item { Layout.fillHeight: true }
                    PageControls.Divider { }
                    PageControls.Action {
                        objectName: "demoSaveTranslationButton"
                        Layout.fillWidth: true
                        text: qsTr("Зберегти переклади (ZIP)")
                        iconName: "save"
                        primary: true
                        onClicked: backend.exportDemo(page.useVendor ? "vendor" : "supplier")
                    }
                    PageControls.Action {
                        objectName: "demoSaveSourceButton"
                        Layout.fillWidth: true
                        text: qsTr("Зберегти оригінали (ZIP)")
                        iconName: "save"
                        onClicked: backend.exportDemo("source")
                    }
                }
            }
            PageControls.Panel {
                Layout.fillWidth: true
                Layout.fillHeight: true
                implicitHeight: preview.implicitHeight + 28
                ColumnLayout {
                    id: preview
                    anchors.fill: parent
                    anchors.margins: 14
                    spacing: 12
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 3
                        Choice {
                            objectName: "demoWordButton"
                            text: "Word"
                            iconName: "document"
                            checked: !page.spreadsheet
                            onClicked: page.spreadsheet = false
                        }
                        Choice {
                            objectName: "demoExcelButton"
                            text: "Excel"
                            iconName: "list"
                            checked: page.spreadsheet
                            onClicked: page.spreadsheet = true
                        }
                        Item { Layout.fillWidth: true }
                        Choice {
                            objectName: "demoOriginalButton"
                            text: qsTr("Оригінал")
                            checked: !page.translated
                            onClicked: page.translated = false
                        }
                        Choice {
                            objectName: "demoTranslationButton"
                            text: qsTr("Переклад")
                            checked: page.translated
                            onClicked: page.translated = true
                        }
                    }
                    Rectangle {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        implicitHeight: paper.implicitHeight + 28
                        color: "white"
                        border.color: Theme.line
                        radius: 5
                        ColumnLayout {
                            id: paper
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.top: parent.top
                            anchors.margins: 14
                            spacing: page.roomy ? 16 : 10
                            Rectangle {
                                Layout.fillWidth: true
                                implicitHeight: page.roomy ? 40 : 32
                                color: page.navy
                                PaperText {
                                    anchors.verticalCenter: parent.verticalCenter
                                    x: 12
                                    color: "white"
                                    font.pixelSize: 11
                                    font.weight: Font.Bold
                                    font.letterSpacing: 1.3
                                    text: page.sample("A-17   /   ЗАКУПІВЛІ", "A-17   /   PROCUREMENT")
                                }
                                Rectangle { anchors.bottom: parent.bottom; width: parent.width; height: 3; color: page.blue }
                            }
                            PaperText {
                                objectName: "demoDocTitle"
                                font.pixelSize: page.roomy ? 25 : 21
                                font.weight: Font.Bold
                                text: page.spreadsheet ? page.sample("Розрахунок вартості", "Cost breakdown")
                                                       : page.sample("Замовлення обладнання", "Equipment order")
                            }
                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 10
                                Detail {
                                    termField: true
                                    label: page.sample("Постачальник", page.term)
                                    value: "Delta Tools"
                                }
                                Detail {
                                    label: page.sample("Дата постачання", "Delivery date")
                                    value: "18.05.2027"
                                }
                            }
                            PaperText {
                                Layout.fillWidth: true
                                Layout.maximumWidth: Math.min(560, paper.width * 0.82)
                                wrapMode: Text.WordWrap
                                lineHeight: 1.22
                                text: page.sample("Доставити обладнання на склад №2. Додати сертифікати якості до кожної партії.",
                                                  "Deliver the equipment to warehouse No. 2. Include quality certificates with each shipment.")
                            }
                            Column {
                                Layout.fillWidth: true
                                TableLine {
                                    heading: true
                                    label: page.sample("Обладнання", "Equipment")
                                    quantity: page.sample("Кількість", "Quantity")
                                    price: page.sample("Ціна, €", "Unit price, €")
                                    amount: page.sample("Сума, €", "Amount, €")
                                }
                                TableLine { label: page.sample("Датчик тиску", "Pressure sensor"); quantity: "4"; price: "120"; amount: "480" }
                                TableLine { label: page.sample("Блок живлення", "Power supply"); quantity: "2"; price: "180"; amount: "360"; color: "#f4f8ff" }
                                TableLine { label: page.sample("Разом", "Total"); amount: "840"; total: true }
                            }
                            RowLayout {
                                objectName: "demoFormulaBar"
                                visible: page.spreadsheet
                                Layout.fillWidth: true
                                spacing: 7
                                Repeater {
                                    model: ["D11   =B11*C11", "D12   =B12*C12", "D13   =SUM(D11:D12)"]
                                    delegate: PaperText {
                                        required property string modelData
                                        Layout.fillWidth: true
                                        text: modelData
                                        color: page.navy
                                        font.pixelSize: page.roomy ? 14 : 12
                                        font.weight: Font.Medium
                                        horizontalAlignment: Text.AlignHCenter
                                        padding: 6
                                        Rectangle { z: -1; anchors.fill: parent; radius: 3; color: page.pale }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
