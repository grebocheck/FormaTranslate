import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ColumnLayout {
    id: page
    required property var shell
    spacing: 14
    ScrollView {
        id: settingsScroll
        objectName: "settingsScroll"
        Layout.fillWidth: true; Layout.fillHeight: true; clip: true; contentWidth: availableWidth
        ColumnLayout {
            width: Math.min(880, settingsScroll.availableWidth); x: (settingsScroll.availableWidth - width) / 2; spacing: 16
            PageControls.Panel {
                Layout.fillWidth: true; implicitHeight: connectionBody.implicitHeight + 40
                ColumnLayout {
                    id: connectionBody
                    anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 20; spacing: 10
                    RowLayout {
                        PageControls.Heading { text: qsTr("Підключення до AI"); Layout.fillWidth: true }
                        PageControls.Action {
                            objectName: "localSetupButton"; text: qsTr("Локальна модель"); iconName: "monitor"
                            enabled: !backend.busy && !backend.modelsBusy
                            onClicked: shell.openLocalGuide(page.providerPresetId === "lmstudio" ? "lmstudio" : "ollama")
                        }
                    }
                    PageControls.Caption { text: qsTr("Оберіть готове підключення або задайте власне. Збережіть налаштування перед перекладом."); wrapMode: Text.WordWrap; Layout.fillWidth: true; Layout.bottomMargin: 4 }
                    PageControls.Caption { text: qsTr("Провайдер і пресет") }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 8
                        PageControls.Select {
                            id: providerPreset; objectName: "providerPresetSelector"
                            Layout.fillWidth: true
                            model: backend.providerPresets.map(function(item) { return item.id })
                            optionLabels: backend.providerPresets.map(function(item) { return item.label })
                            currentIndex: Math.max(0, model.indexOf(page.providerPresetId))
                            enabled: !backend.busy && !backend.modelsBusy
                            onActivated: function(index) { page.applyProviderPreset(model[index]) }
                            Accessible.name: qsTr("Провайдер і пресет")
                        }
                        PageControls.Action {
                            objectName: "restoreProviderPresetButton"
                            text: qsTr("Відновити рекомендовані"); iconName: "undo"
                            visible: !!page.activeProviderPreset.baseUrl
                            enabled: providerPreset.enabled
                            onClicked: page.applyProviderPreset(page.providerPresetId)
                        }
                    }
                    PageControls.Caption {
                        objectName: "providerPresetDescription"
                        text: page.localConnectionPreset && backend.localSetup.service === page.providerPresetId
                              && backend.localSetup.running && backend.localSetup.models.indexOf(modelField.text) >= 0
                            ? (page.savedEndpointSelected && backend.settings.model === modelField.text ? "" : qsTr("Підтвердьте вибір кнопкою «Зберегти» в налаштуваннях."))
                            : page.activeProviderPreset.description || ""
                        visible: text.length > 0; wrapMode: Text.WordWrap; Layout.fillWidth: true; Layout.bottomMargin: 6
                    }
                    PageControls.Action {
                        id: localKeyButton; objectName: "localKeyButton"; visible: page.localConnectionPreset && !(page.savedEndpointSelected && backend.settings.keyPresent)
                        text: qsTr("API-ключ"); subtle: true; implicitHeight: 30; leftPadding: 0
                        iconName: page.keyFieldsVisible ? "chevron-down" : "chevron-right"
                        enabled: !apiKey.text.length; onClicked: page.localKeyExpanded = !page.localKeyExpanded
                    }
                    RowLayout {
                        visible: page.keyFieldsVisible && !localKeyButton.visible
                        PageControls.Caption { text: qsTr("API-ключ"); Layout.fillWidth: true }
                        PageControls.Action {
                            objectName: "getKeyButton"; text: qsTr("Де отримати ключ?"); iconName: "external"
                            subtle: true; implicitHeight: 30
                            visible: ["openai", "anthropic", "gemini", "gemini-free"].indexOf(page.providerPresetId) >= 0
                            onClicked: backend.openSetupLink(page.providerPresetId)
                        }
                    }
                    RowLayout {
                        visible: page.keyFieldsVisible
                        Layout.fillWidth: true; spacing: 8
                        PageControls.Field {
                            id: apiKey; objectName: "apiKeyField"; Layout.fillWidth: true
                            echoMode: page.keyVisible ? TextInput.Normal : TextInput.Password
                            placeholderText: page.removeSavedKey ? qsTr("Ключ буде видалено після збереження") : page.savedEndpointSelected && backend.settings.keyPresent ? qsTr("Ключ задано. Введіть новий, щоб замінити") : qsTr("Вставте API-ключ")
                            enabled: !backend.busy; Accessible.name: qsTr("API-ключ")
                            onTextEdited: { if (text.length > 0) page.removeSavedKey = false; backend.clearModels() }
                        }
                        PageControls.Action { text: page.keyVisible ? qsTr("Приховати") : qsTr("Показати"); iconName: page.keyVisible ? "eye-off" : "eye"; enabled: apiKey.text.length > 0; onClicked: page.keyVisible = !page.keyVisible }
                    }
                    RowLayout {
                        visible: page.keyFieldsVisible
                        Layout.fillWidth: true; spacing: 8
                        PageControls.Toggle {
                            id: rememberKey; objectName: "rememberKey"
                            text: qsTr("Запам’ятати ключ на цьому комп’ютері"); enabled: !backend.busy
                        }
                        Item { Layout.fillWidth: true }
                        PageControls.Action {
                            text: page.removeSavedKey ? qsTr("Скасувати видалення") : qsTr("Видалити ключ"); iconName: page.removeSavedKey ? "undo" : "trash"; subtle: true; danger: !page.removeSavedKey; implicitHeight: 30
                            visible: page.savedEndpointSelected && !!backend.settings.keyPresent; enabled: !backend.busy
                            onClicked: { page.removeSavedKey = !page.removeSavedKey; apiKey.text = ""; page.keyVisible = false }
                        }
                    }
                    PageControls.Caption {
                        objectName: "credentialStatusCaption"
                        visible: page.keyFieldsVisible
                        text: {
                            if (page.removeSavedKey) return qsTr("Ключ буде видалено після натискання «Зберегти».")
                            if (page.localConnectionPreset && !apiKey.text.trim().length && !(page.savedEndpointSelected && backend.settings.keyPresent))
                                return qsTr("Залиште поле порожнім, якщо локальний сервер не вимагає ключа.")
                            if (!page.savedEndpointSelected) return qsTr("Ключ іншого сервісу не переноситься.")
                            return backend.settings.credentialStatus || qsTr("Ключ не відображається після збереження.")
                        }
                        wrapMode: Text.WordWrap; Layout.fillWidth: true
                        color: page.removeSavedKey ? Theme.warning : shell.muted
                    }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 16; Layout.topMargin: 6
                        ColumnLayout {
                            Layout.fillWidth: true; Layout.preferredWidth: 3; spacing: 7
                            PageControls.Caption { text: qsTr("Адреса API") }
                            PageControls.Field {
                                id: baseUrl; objectName: "baseUrlField"; Layout.fillWidth: true
                                enabled: !backend.busy; Accessible.name: qsTr("Адреса API")
                                onTextChanged: backend.clearModels()
                                onTextEdited: { page.providerPresetId = "custom"; page.updateCredentialScope() }
                            }
                        }
                        ColumnLayout {
                            Layout.fillWidth: true; Layout.preferredWidth: 2; spacing: 7
                            PageControls.Caption { text: qsTr("Модель перекладу") }
                            PageControls.ModelPicker { id: modelField; objectName: "modelField"; Layout.fillWidth: true; placeholderText: qsTr("Виберіть або введіть назву"); enabled: !backend.busy; Accessible.name: qsTr("Модель перекладу") }
                        }
                    }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 12; Layout.topMargin: 4
                        PageControls.Caption { text: backend.modelsBusy ? qsTr("Отримуємо доступні моделі…") : backend.modelsMessage || qsTr("Оновіть список моделей із сервісу або введіть назву вручну."); objectName: "modelsMessage"; Layout.fillWidth: true; wrapMode: Text.WordWrap }
                        PageControls.Action { text: backend.modelsBusy ? qsTr("Оновлюємо…") : qsTr("Оновити моделі"); iconName: "refresh"; objectName: "refreshModelsButton"; implicitHeight: 36; enabled: !backend.busy && !backend.modelsBusy && !page.removeSavedKey && baseUrl.text.trim().length > 0; onClicked: backend.refreshModels({baseUrl: baseUrl.text, apiKey: apiKey.text, apiMode: apiMode.currentText}) }
                    }
                    PageControls.Divider { Layout.topMargin: 9 }
                    PageControls.Action { text: qsTr("Додаткові параметри підключення"); iconName: page.connectionOptionsOpen ? "chevron-down" : "chevron-right"; subtle: true; implicitHeight: 32; Layout.leftMargin: -10; onClicked: page.connectionOptionsOpen = !page.connectionOptionsOpen }
                    ColumnLayout {
                        visible: page.connectionOptionsOpen; Layout.fillWidth: true; spacing: 10
                        PageControls.Caption { text: qsTr("Окрема модель редактора") }
                        PageControls.ModelPicker { id: reviewModel; objectName: "reviewModelField"; Layout.fillWidth: true; placeholderText: qsTr("Порожньо — та сама модель"); enabled: !backend.busy; Accessible.name: qsTr("Окрема модель редактора") }
                        RowLayout {
                            Layout.fillWidth: true; spacing: 16
                            ColumnLayout {
                                Layout.fillWidth: true; Layout.preferredWidth: 1
                                PageControls.Caption { text: qsTr("Протокол API") }
                                PageControls.Select {
                                    id: apiMode; objectName: "apiModeSelector"
                                    Accessible.name: qsTr("Протокол API")
                                    model: ["chat", "responses", "gemini", "anthropic"]
                                    Layout.fillWidth: true; enabled: !backend.busy
                                    onActivated: {
                                        if (page.previousMode === currentText) return
                                        page.providerPresetId = "custom"
                                        page.updateCredentialScope()
                                        backend.clearModels()
                                        if (page.nativeProvider) reasoning.currentIndex = 0
                                    }
                                }
                            }
                            ColumnLayout { Layout.fillWidth: true; Layout.preferredWidth: 1; PageControls.Caption { text: qsTr("Формат відповіді") } PageControls.Select { id: responseFormat; objectName: "responseFormatSelector"; Accessible.name: qsTr("Формат відповіді"); model: ["auto", "strict", "json", "plain"]; Layout.fillWidth: true; enabled: !backend.busy } }
                        }

                    }
                }
            }
            PageControls.Panel {
                Layout.fillWidth: true; implicitHeight: appearanceBody.implicitHeight + 40
                ColumnLayout {
                    id: appearanceBody
                    anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 20; spacing: 16
                    PageControls.Heading { text: qsTr("Вигляд") }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 20
                        PageControls.LabelText { text: qsTr("Мова інтерфейсу"); Layout.fillWidth: true }
                        PageControls.Select {
                            id: interfaceLanguage; objectName: "interfaceLanguageSelector"
                            Layout.preferredWidth: 250
                            model: shell.uiLanguageCodes
                            optionLabels: shell.uiLanguageCodes.map(function(code) { var language = backend.uiLanguages.find(function(item) { return item.code === code }); return language ? language.label : code })
                            currentIndex: shell.uiLanguageCodes.indexOf(backend.uiLanguage)
                            enabled: !backend.busy
                            onActivated: function(index) { backend.setUiLanguage(shell.uiLanguageCodes[index]) }
                            Accessible.name: qsTr("Мова інтерфейсу")
                        }
                    }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 20
                        PageControls.LabelText { text: qsTr("Тема"); Layout.fillWidth: true }
                        PageControls.Select {
                            objectName: "interfaceThemeSelector"; Layout.preferredWidth: 250
                            model: shell.themeCodes; optionLabels: shell.themeLabels
                            currentIndex: shell.themeCodes.indexOf(Theme.preference)
                            onActivated: function(index) { backend.setUiTheme(shell.themeCodes[index]) }
                            Accessible.name: qsTr("Тема")
                        }
                    }
                    PageControls.Caption { text: qsTr("Використовує оформлення операційної системи та змінюється разом із ним."); visible: Theme.preference === "system"; Layout.fillWidth: true; wrapMode: Text.WordWrap }
                }
            }
            PageControls.Panel {
                Layout.fillWidth: true; implicitHeight: performanceBody.implicitHeight + 36
                ColumnLayout {
                    id: performanceBody
                    anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 18; spacing: 10
                    RowLayout {
                        PageControls.Heading { text: qsTr("Швидкість і ліміти") }
                        Item { Layout.fillWidth: true }
                        PageControls.Caption { text: qsTr("%1 документи · %2 запити").arg(parallelDocuments.text || "—").arg(parallelRequests.text || "—") }
                        PageControls.Action { text: page.performanceOptionsOpen ? qsTr("Згорнути") : qsTr("Змінити"); iconName: page.performanceOptionsOpen ? "chevron-down" : "settings"; objectName: "performanceOptionsButton"; subtle: true; implicitHeight: 32; onClicked: page.performanceOptionsOpen = !page.performanceOptionsOpen }
                    }
                    PageControls.Caption { text: Number(requestsPerMinute.text) > 0 ? qsTr("Не більше %1 запитів за хвилину. Ліміти провайдера можуть бути нижчими.").arg(requestsPerMinute.text) : qsTr("Кількість паралельних запитів впливає на швидкість і навантаження на API."); wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    ColumnLayout {
                        visible: page.performanceOptionsOpen; Layout.fillWidth: true; spacing: 12
                        RowLayout {
                            Layout.fillWidth: true; spacing: 16
                            ColumnLayout { visible: !page.nativeProvider; Layout.fillWidth: true; Layout.preferredWidth: 1; PageControls.Caption { text: qsTr("Рівень міркування") } PageControls.Select { id: reasoning; Accessible.name: qsTr("Рівень міркування"); objectName: "reasoningSelect"; model: shell.reasoningCodes; optionLabels: shell.reasoningLabels; Layout.fillWidth: true; enabled: !backend.busy } }
                            ColumnLayout { Layout.fillWidth: true; Layout.preferredWidth: 1; PageControls.Caption { text: qsTr("Очікування відповіді, с") } PageControls.Field { id: timeoutField; objectName: "timeoutField"; Accessible.name: qsTr("Очікування відповіді, с"); Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly; enabled: !backend.busy } }
                            ColumnLayout { Layout.fillWidth: true; Layout.preferredWidth: 1; PageControls.Caption { text: qsTr("Ліміт вихідних токенів") } PageControls.Field { id: maxTokens; objectName: "maxTokensField"; Accessible.name: qsTr("Ліміт вихідних токенів"); Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly; enabled: !backend.busy } }
                        }
                        PageControls.Caption { text: qsTr("0 — автоматично. Підтримка цих параметрів залежить від моделі."); wrapMode: Text.WordWrap; Layout.fillWidth: true }
                        RowLayout {
                            Layout.fillWidth: true; spacing: 16
                            ColumnLayout { Layout.fillWidth: true; Layout.preferredWidth: 1; PageControls.Caption { text: qsTr("Документів одночасно, 1–4") } PageControls.Field { id: parallelDocuments; Accessible.name: qsTr("Документів одночасно, 1–4"); objectName: "parallelDocumentsField"; Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly; validator: IntValidator { bottom: 1; top: 4 } enabled: !backend.busy } }
                            ColumnLayout { Layout.fillWidth: true; Layout.preferredWidth: 1; PageControls.Caption { text: qsTr("Запитів до API загалом, 1–16") } PageControls.Field { id: parallelRequests; Accessible.name: qsTr("Запитів до API загалом, 1–16"); objectName: "parallelRequestsField"; Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly; validator: IntValidator { bottom: 1; top: 16 } enabled: !backend.busy } }
                        }
                        PageControls.Caption { text: qsTr("Запитів за хвилину, 0 — без обмеження") }
                        PageControls.Field { id: requestsPerMinute; Accessible.name: qsTr("Запитів за хвилину, 0 — без обмеження"); objectName: "requestsPerMinuteField"; Layout.fillWidth: true; inputMethodHints: Qt.ImhDigitsOnly; validator: IntValidator { bottom: 0; top: 6000 } enabled: !backend.busy }
                        PageControls.Caption { text: qsTr("Ліміт запитів спільний для всіх документів. Більше паралельних запитів допомагає, доки сервіс не обмежує їхню частоту."); wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    }
                }
            }
            PageControls.Panel {
                Layout.fillWidth: true; implicitHeight: pdfBody.implicitHeight + 36
                ColumnLayout {
                    id: pdfBody
                    anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 18; spacing: 10
                    RowLayout {
                        PageControls.Heading { text: qsTr("Переклад PDF") }
                        Item { Layout.fillWidth: true }
                        PageControls.Caption { text: backend.settings.pdfReady ? qsTr("Рушій знайдено") : qsTr("Рушій не знайдено"); color: backend.settings.pdfReady ? Theme.success : shell.muted }
                        PageControls.Action { text: page.pdfOptionsOpen ? qsTr("Згорнути") : qsTr("Налаштувати"); iconName: page.pdfOptionsOpen ? "chevron-down" : "settings"; subtle: true; implicitHeight: 30; onClicked: page.pdfOptionsOpen = !page.pdfOptionsOpen }
                    }
                    PageControls.Caption { text: qsTr("PDF із текстом перекладається зі збереженням макета. Скановані сторінки програма підготує через OCR під час перекладу."); wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    ColumnLayout {
                        visible: page.pdfOptionsOpen; Layout.fillWidth: true; spacing: 8
                        PageControls.Caption { text: qsTr("Шлях до BabelDOC") }
                        PageControls.Field { id: babeldocPath; objectName: "babeldocPathField"; Accessible.name: qsTr("Шлях до BabelDOC"); Layout.fillWidth: true; placeholderText: qsTr("Порожньо — знайти автоматично"); enabled: !backend.busy }
                        AppButton { text: qsTr("Як налаштувати PDF та OCR"); iconName: "external"; subtle: true; leftAligned: true; leftPadding: 0; onClicked: Qt.openUrlExternally("https://github.com/grebocheck/FormaTranslate/blob/main/docs/PDF.md") }
                            PageControls.Divider { Layout.topMargin: 8; Layout.bottomMargin: 4 }
                        PageControls.Caption { text: qsTr("Розпізнавання сканів") }
                        PageControls.Select {
                            id: scanProvider; objectName: "scanProviderSelector"
                            model: shell.scanProviderCodes; optionLabels: shell.scanProviderLabels
                            Layout.fillWidth: true; enabled: !backend.busy
                            Accessible.name: qsTr("Розпізнавання сканів")
                        }
                        PageControls.Caption { text: qsTr("Автоматично: спочатку локальний OCR, інакше встановлений ABBYY. Звичайний FineReader потребує ручного експорту DOCX."); Layout.fillWidth: true; wrapMode: Text.WordWrap }
                        PageControls.Caption { text: qsTr("Шлях до ABBYY FineReader"); visible: scanProvider.currentIndex !== 1 }
                        PageControls.Field { id: abbyyPath; Accessible.name: qsTr("Шлях до ABBYY FineReader"); objectName: "abbyyPathField"; visible: scanProvider.currentIndex !== 1; Layout.fillWidth: true; placeholderText: qsTr("Порожньо — знайти автоматично"); enabled: !backend.busy }
                        PageControls.Caption { objectName: "abbyyDetectionStatus"; text: backend.settings.abbyyReady ? qsTr("ABBYY FineReader знайдено") + (backend.settings.abbyyDetectedPath ? "\n" + backend.settings.abbyyDetectedPath : "") : qsTr("ABBYY FineReader не знайдено"); visible: scanProvider.currentIndex !== 1; color: backend.settings.abbyyReady ? Theme.success : Theme.muted; Layout.fillWidth: true; wrapMode: Text.WordWrap }
                        PageControls.Toggle { id: abbyyExtendedCliConfirmed; objectName: "abbyyExtendedCliConfirmed"; visible: scanProvider.currentIndex === 3; text: qsTr("Моя ліцензія ABBYY дозволяє Extended CLI"); enabled: !backend.busy }
                        PageControls.Caption { text: qsTr("Автоматичний експорт доступний лише з відповідною ліцензією Extended CLI. Звичайна або Corporate-ліцензія сама по собі цього не підтверджує."); visible: scanProvider.currentIndex === 3; color: Theme.warning; Layout.fillWidth: true; wrapMode: Text.WordWrap }
                        PageControls.Caption { text: qsTr("Шлях до OCR-конвертера"); visible: page.showLocalOcrSettings }
                            PageControls.Field { id: scanConverterPath; Accessible.name: qsTr("Шлях до OCR-конвертера"); objectName: "scanConverterPathField"; visible: page.showLocalOcrSettings; Layout.fillWidth: true; placeholderText: qsTr("Порожньо — знайти автоматично"); enabled: !backend.busy }
                            PageControls.Caption { objectName: "scanConverterStatus"; visible: page.showLocalOcrSettings; text: backend.settings.scanConverterReady ? qsTr("OCR-конвертер знайдено") : qsTr("OCR-конвертер не знайдено"); color: backend.settings.scanConverterReady ? Theme.success : Theme.warning; Layout.fillWidth: true; wrapMode: Text.WordWrap }
                            PageControls.Caption { text: qsTr("Потрібен окремий локальний OCR-конвертер. API-модель для розпізнавання не використовується."); visible: page.showLocalOcrSettings; wrapMode: Text.WordWrap; Layout.fillWidth: true }
                    }
                }
            }
        }
    }
    RowLayout {
        Layout.fillWidth: true; spacing: 10
        PageControls.Caption { text: qsTr("Версія %1").arg(backend.appVersion) + "\nQt/PySide6 · LGPLv3"; font.pixelSize: 10 }
        PageControls.Caption { text: backend.apiStatus; Layout.fillWidth: true; elide: Text.ElideRight }
        PageControls.Action {
            text: qsTr("Зберегти й перевірити"); iconName: "connect"; objectName: "testConnectionButton"
            enabled: !backend.busy; onClicked: page.saveConfig(true)
            hint: qsTr("Зберігає налаштування й надсилає короткий запит до моделі")
                + (page.localConnectionPreset ? "" : ". " + qsTr("Провайдер може стягнути плату за запит."))
        }
        PageControls.Action { text: qsTr("Зберегти"); iconName: "save"; objectName: "saveSettingsButton"; primary: true; enabled: !backend.busy; onClicked: page.saveConfig() }
    }

    property bool connectionOptionsOpen: false
    property bool localKeyExpanded: false
    readonly property bool keyFieldsVisible: !page.localConnectionPreset || page.localKeyExpanded
        || (page.savedEndpointSelected && !!backend.settings.keyPresent)
    property bool pdfOptionsOpen: false
    property bool performanceOptionsOpen: false
    property bool removeSavedKey: false
    property bool keyVisible: false
    property bool savedRememberKey: false
    property string previousBaseUrl: ""
    property string previousMode: ""
    property string providerPresetId: "custom"
    readonly property var activeProviderPreset: backend.providerPresets.find(function(item) { return item.id === page.providerPresetId }) || ({})
    readonly property bool localConnectionPreset: page.providerPresetId === "lmstudio" || page.providerPresetId === "ollama"
    readonly property bool nativeProvider: apiMode.currentText === "gemini" || apiMode.currentText === "anthropic"
    readonly property bool savedEndpointSelected: page.matchesSavedConnection(baseUrl.text, apiMode.currentText)
    readonly property bool showLocalOcrSettings: scanProvider.currentIndex === 1 || (scanProvider.currentIndex === 0 && (scanConverterPath.text.trim().length > 0 || backend.settings.scanConverterReady || !backend.settings.abbyyReady))
    Timer {
        id: scanSettingsScrollTimer
        interval: 1
        onTriggered: {
            (page.showLocalOcrSettings ? scanConverterPath : scanProvider).forceActiveFocus()
            page.scrollToScanConverter()
        }
    }
    Connections {
        target: backend
        function onSettingsSaved() {
            page.loadConfig()
            if (shell.connectionReturnPage >= 0 && !backend.settings.connectionError)
                shell.page = shell.connectionReturnPage
        }
    }
    Connections {
        target: settingsScroll.contentItem
        function onContentHeightChanged() {
            if (scanConverterPath.activeFocus || scanProvider.activeFocus)
                Qt.callLater(page.scrollToScanConverter)
        }
    }

    Connections {
        target: page.shell
        function onActiveFocusItemChanged() {
            if (page.visible) Qt.callLater(page.revealFocus)
        }
    }
    function revealFocus() {
        if (!page.visible || !page.shell) return
        var field = page.shell.activeFocusItem
        var view = settingsScroll.contentItem
        if (!field || !view) return
        var ancestor = field
        while (ancestor && ancestor !== view.contentItem) ancestor = ancestor.parent
        if (!ancestor) return
        var top = field.mapToItem(view.contentItem, 0, 0).y
        var bottom = top + field.height
        var y = view.contentY
        if (top < y + 12) y = top - 32
        else if (bottom > y + view.height - 12) y = bottom - view.height + 12
        view.contentY = Math.max(0, Math.min(view.contentHeight - view.height, y))
    }

    function focusConnection() {
        if (page.visible)
            (modelField.text.trim().length ? apiKey : modelField).forceActiveFocus()
    }

    function saveConfig(testAfterSave) {
        if (testAfterSave) shell.connectionReturnPage = -1
        var saved = backend.saveSettings({baseUrl: baseUrl.text, model: modelField.text, reviewModel: reviewModel.text,
            providerPreset: page.providerPresetId, requestsPerMinute: requestsPerMinute.text,
            apiMode: apiMode.currentText, responseFormat: responseFormat.currentText, babeldocPath: babeldocPath.text, scanConverterPath: scanConverterPath.text,
            scanProvider: shell.scanProviderCodes[scanProvider.currentIndex], abbyyPath: abbyyPath.text, abbyyExtendedCliConfirmed: abbyyExtendedCliConfirmed.checked,
            reasoningEffort: page.nativeProvider ? "" : shell.reasoningCodes[reasoning.currentIndex],
            maxOutputTokens: maxTokens.text, timeout: timeoutField.text,
            parallelDocuments: parallelDocuments.text, maxParallelRequests: parallelRequests.text,
            apiKey: apiKey.text, rememberKey: rememberKey.checked, removeKey: page.removeSavedKey}, !!testAfterSave)
        return saved
    }

    function scrollToScanConverter() {
        if (shell.page !== 2 || (!scanConverterPath.activeFocus && !scanProvider.activeFocus))
            return
        var flickable = settingsScroll.contentItem
        var target = scanConverterPath.activeFocus ? scanConverterPath : scanProvider
        var position = target.mapToItem(flickable.contentItem, 0, 0)
        flickable.contentY = Math.max(0, Math.min(flickable.contentHeight - flickable.height, position.y - 48))
    }

    function loadConfig() {
        var saved = backend.settings
        page.clearDraftKey()
        page.providerPresetId = saved.providerPreset
        page.fillConnection(saved)
        page.previousBaseUrl = baseUrl.text
        page.previousMode = apiMode.currentText
        page.savedRememberKey = saved.rememberKey
        rememberKey.checked = saved.rememberKey
        babeldocPath.text = saved.babeldocPath
        scanConverterPath.text = saved.scanConverterPath
        scanProvider.currentIndex = Math.max(0, shell.scanProviderCodes.indexOf(saved.scanProvider))
        abbyyPath.text = saved.abbyyPath
        abbyyExtendedCliConfirmed.checked = saved.abbyyExtendedCliConfirmed
    }

    function fillConnection(values) {
        baseUrl.text = values.baseUrl
        apiMode.currentIndex = Math.max(0, apiMode.model.indexOf(values.apiMode))
        modelField.text = values.model
        reviewModel.text = values.reviewModel
        responseFormat.currentIndex = Math.max(0, responseFormat.model.indexOf(values.responseFormat))
        reasoning.currentIndex = Math.max(0, shell.reasoningCodes.indexOf(values.reasoningEffort))
        timeoutField.text = String(values.timeout)
        maxTokens.text = String(values.maxOutputTokens)
        parallelDocuments.text = String(values.parallelDocuments)
        parallelRequests.text = String(values.maxParallelRequests)
        requestsPerMinute.text = String(values.requestsPerMinute)
    }

    function clearDraftKey() {
        apiKey.text = ""
        page.localKeyExpanded = false
        page.keyVisible = false
        page.removeSavedKey = false
    }

    function matchesSavedConnection(url, mode) {
        var saved = backend.settings
        return backend.sameConnection(url, mode, saved.baseUrl, saved.apiMode)
    }

    function updateCredentialScope() {
        // A session-only choice on one endpoint must never delete a different
        // endpoint's stored key. textEdited can precede the binding update.
        if (!backend.sameConnection(page.previousBaseUrl, page.previousMode, baseUrl.text, apiMode.currentText)) {
            if (page.matchesSavedConnection(page.previousBaseUrl, page.previousMode))
                page.savedRememberKey = rememberKey.checked
            page.clearDraftKey()
            rememberKey.checked = page.matchesSavedConnection(baseUrl.text, apiMode.currentText)
                ? page.savedRememberKey : backend.settings.defaultRememberKey
        }
        page.previousBaseUrl = baseUrl.text
        page.previousMode = apiMode.currentText
    }

    function applyLocalModel(service, model) {
        var setup = backend.localSetup
        if (backend.busy || backend.modelsBusy || setup.operation || setup.service !== service
                || !setup.running || setup.models.indexOf(model) < 0) return false
        page.applyProviderPreset(service)
        modelField.text = model
        Qt.callLater(function() {
            settingsScroll.contentItem.contentY = 0
            modelField.forceActiveFocus()
        })
        return true
    }

    function applyProviderPreset(identifier) {
        var preset = backend.providerPresets.find(function(item) { return item.id === identifier })
        if (!preset || backend.busy) return
        if (identifier === "custom" && page.providerPresetId === identifier) return
        page.keyVisible = false
        page.providerPresetId = identifier
        backend.clearModels()
        if (identifier === "custom") {
            page.clearDraftKey()
            return
        }
        page.fillConnection(preset)
        page.updateCredentialScope()
    }

    function openScanSettings() {
        page.pdfOptionsOpen = true
        scanSettingsScrollTimer.restart()
    }
}
