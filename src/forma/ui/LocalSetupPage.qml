pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ScrollView {
    id: page
    objectName: "localSetupPage"
    signal backRequested()
    signal modelChosen(string service, string model)
    property string service: "ollama"
    readonly property bool ollama: service === "ollama"
    readonly property var snapshot: backend.localSetup
    readonly property bool current: snapshot.service === service
    readonly property bool online: current && snapshot.running
    readonly property bool canStart: current && snapshot.installed && ollama && !online
    readonly property bool idle: !snapshot.operation && !backend.busy && !backend.modelsBusy
    readonly property var models: online ? snapshot.models : []
    readonly property bool pulling: current && snapshot.operation === "pull"
    contentWidth: availableWidth
    contentHeight: body.height
    clip: true
    ScrollBar.vertical: PageControls.ReadingScrollBar { }
    ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

    component Note: PageControls.Caption {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        font.pixelSize: 13
    }

    function statusText() {
        if (!current) return ""
        if (snapshot.operation === "inspect") return qsTr("Шукаємо сервер…")
        if (snapshot.operation === "start") return qsTr("Запускаємо Ollama…")
        if (snapshot.error === "cancelled") return qsTr("Скасовано")
        if (snapshot.error === "start") return qsTr("Не вдалося запустити Ollama. Запустіть її вручну і повторіть перевірку.")
        if (snapshot.error === "timeout") return qsTr("Час очікування вичерпано. Повторіть перевірку.")
        if (snapshot.error === "download") return qsTr("Не вдалося завантажити модель. Перевірте інтернет і місце на диску.")
        if (snapshot.error) return qsTr("Сервер недоступний. Перевірте порт і права доступу.")
        if (online) return snapshot.managed ? qsTr("Forma запустила Ollama без хмарних функцій.") : qsTr("Сервер працює")
        if (canStart) return qsTr("Ollama встановлено. Forma може запустити її до закриття застосунку.")
        if (snapshot.checked) return qsTr("Сервер не знайдено. Встановіть або запустіть його й повторіть перевірку.")
        return ""
    }

    ColumnLayout {
        id: body
        width: Math.min(820, page.availableWidth - 20)
        x: (page.availableWidth - width) / 2
        spacing: 14
        RowLayout {
            PageControls.Action {
                objectName: "localBackButton"; text: qsTr("Назад"); iconName: "back"
                subtle: true; onClicked: page.backRequested()
            }
            PageControls.Heading { text: qsTr("Локальна модель"); font.pixelSize: 22; Layout.fillWidth: true }
            PageControls.Action {
                objectName: "ollamaTab"; text: "Ollama"; checked: page.ollama
                enabled: page.idle; onClicked: page.service = "ollama"
            }
            PageControls.Action {
                objectName: "lmStudioTab"; text: "LM Studio"; checked: !page.ollama
                enabled: page.idle; onClicked: page.service = "lmstudio"
            }
        }
        PageControls.Panel {
            Layout.fillWidth: true; implicitHeight: server.implicitHeight + 36
            ColumnLayout {
                id: server
                anchors.fill: parent; anchors.margins: 18; spacing: 10
                RowLayout {
                    PageControls.Heading { text: qsTr("1. Підключіть сервер"); Layout.fillWidth: true }
                    PageControls.Caption { text: page.ollama ? "127.0.0.1:11434" : "127.0.0.1:1234" }
                }
                Note {
                    text: page.ollama
                        ? qsTr("Вже маєте Ollama? Перевірте підключення. Інакше встановіть її з офіційного сайту.")
                        : qsTr("Виберіть модель у LM Studio та запустіть сервер на вкладці Developer.")
                }
                RowLayout {
                    PageControls.Action {
                        objectName: "localInspectButton"; text: qsTr("Перевірити підключення"); iconName: "refresh"
                        enabled: page.idle; primary: !page.online && !page.canStart
                        onClicked: backend.runLocalSetup(page.service, "inspect", "")
                    }
                    PageControls.Action {
                        objectName: "localLaunchButton"; text: qsTr("Запустити Ollama"); iconName: "play"
                        visible: page.canStart; enabled: page.idle; primary: true
                        onClicked: backend.runLocalSetup("ollama", "start", "")
                    }
                    PageControls.Action {
                        objectName: "localInstallButton"; text: qsTr("Сайт %1").arg(page.ollama ? "Ollama" : "LM Studio")
                        subtle: true; iconName: "external"; onClicked: backend.openSetupLink(page.service)
                    }
                    PageControls.Action {
                        visible: !page.ollama; text: qsTr("Як запустити сервер"); subtle: true; iconName: "external"
                        onClicked: backend.openSetupLink("lmstudio-server")
                    }
                }
                Note {
                    objectName: "localSetupStatus"; text: page.statusText(); visible: !!text
                    color: page.snapshot.error && page.snapshot.error !== "cancelled" ? Theme.warning : page.online ? Theme.success : Theme.muted
                }
            }
        }
        PageControls.Panel {
            Layout.fillWidth: true; implicitHeight: chooser.implicitHeight + 36
            ColumnLayout {
                id: chooser
                anchors.fill: parent; anchors.margins: 18; spacing: 10
                PageControls.Heading { text: qsTr("2. Виберіть модель для перекладу") }
                Note {
                    visible: page.models.length === 0
                    text: page.online ? qsTr("Доступних моделей немає. Додайте модель і повторіть перевірку.")
                        : qsTr("Після перевірки тут з’являться доступні моделі.")
                }
                RowLayout {
                    visible: page.models.length > 0; Layout.fillWidth: true
                    PageControls.Select {
                        id: available; objectName: "localModelSelector"; Layout.fillWidth: true
                        model: page.models; enabled: page.idle
                        Accessible.name: qsTr("Модель перекладу")
                        onModelChanged: currentIndex = Math.max(0, page.models.indexOf(page.snapshot.selected))
                    }
                    PageControls.Action {
                        objectName: "useLocalModelButton"; text: qsTr("Вибрати модель"); primary: true; iconName: "check"
                        enabled: page.idle && !!available.currentText
                        onClicked: page.modelChosen(page.service, available.currentText)
                    }
                }
                Note {
                    visible: page.models.length > 0
                    text: qsTr("Підтвердьте вибір кнопкою «Зберегти» в налаштуваннях.")
                }
                ColumnLayout {
                    visible: page.ollama && page.online
                    Layout.fillWidth: true; spacing: 10
                    PageControls.Divider { visible: page.models.length > 0 }
                    Note { text: qsTr("Завантаження з каталогу Ollama потребує інтернету та вільного місця на диску.") }
                    RowLayout {
                        Layout.fillWidth: true
                        PageControls.Select {
                            id: download; objectName: "downloadSelector"; Layout.fillWidth: true; enabled: page.idle
                            model: page.snapshot.downloads
                            optionLabels: ["Qwen3 4B Instruct   ·   ≈ 2.5 GB", "Qwen2.5 7B   ·   ≈ 4.7 GB"]
                            Accessible.name: qsTr("Завантажити модель")
                        }
                        PageControls.Action {
                            objectName: "downloadModelButton"
                            readonly property bool present: page.models.indexOf(download.currentText) >= 0
                            visible: !page.pulling; enabled: page.idle && !present && !!download.currentText
                            text: present ? qsTr("Вже встановлено") : qsTr("Завантажити модель")
                            iconName: present ? "check" : "import"; primary: enabled && !page.models.length
                            onClicked: backend.runLocalSetup("ollama", "pull", download.currentText)
                        }
                        PageControls.Action {
                            objectName: "cancelLocalButton"; visible: page.pulling; text: qsTr("Скасувати")
                            iconName: "stop"; onClicked: backend.cancelLocalSetup()
                        }
                    }
                    RowLayout {
                        visible: page.pulling; Layout.fillWidth: true
                        ProgressBar {
                            Layout.fillWidth: true; indeterminate: page.snapshot.progress < 0
                            from: 0; to: 100; value: page.snapshot.progress
                        }
                        PageControls.Caption {
                            text: page.snapshot.phase === "verify" ? qsTr("Перевіряємо модель…")
                                : page.snapshot.progress < 0 ? qsTr("Завантаження…") : page.snapshot.progress + "%"
                        }
                    }
                }
            }
        }
        Note {
            visible: !page.online || !page.snapshot.managed
            text: qsTr("Перед перекладом конфіденційних даних перевірте, чи сервер не пересилає запити на інші пристрої або в хмару.")
        }
    }
}
