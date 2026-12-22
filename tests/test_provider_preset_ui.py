"""Offline tests of the connection form and its explicit preset actions."""

from contextlib import contextmanager
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt, QUrl
from PySide6.QtGui import QAccessible
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtTest import QTest
from support import settle
from ui_support import click, forbid_provider_requests, item

from forma.localization.catalog import LANGUAGE_METADATA, CatalogTranslator, translate
from forma.presentation.backend import Backend
from forma.settings import credentials
from forma.settings.config import ENV_FIELDS, load_preferences, update_preferences


class _Vault:
    def __init__(self):
        self.values = {}

    def get_password(self, service, account):
        return self.values.get((service, account))

    def set_password(self, service, account, value):
        self.values[service, account] = value

    def delete_password(self, service, account):
        del self.values[service, account]


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in (*ENV_FIELDS.values(), "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    vault = _Vault()
    monkeypatch.setattr(credentials, "_native_backend", lambda: vault)
    calls = forbid_provider_requests(monkeypatch)
    yield
    assert not calls


@contextmanager
def settings_window(qapp):
    backend = Backend()
    translator = CatalogTranslator(qapp)
    qapp.installTranslator(translator)
    engine = QQmlApplicationEngine()
    backend.languageChanged.connect(engine.retranslate)
    warnings = []
    engine.warnings.connect(lambda values: warnings.extend(map(str, values)))
    engine.rootContext().setContextProperty("backend", backend)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).parents[1] / "src/forma/ui/Main.qml")))
    window = engine.rootObjects()[0]
    window.setWidth(960)
    window.setHeight(680)
    window.setProperty("page", 2)
    try:
        settle(qapp, backend)
        QTest.qWait(30)
        yield backend, window
        assert not warnings, "\n".join(warnings)
    finally:
        settle(qapp, backend)
        window.close()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.removeTranslator(translator)


def choose(window, name, value):
    selector = item(window, name)
    index = selector.property("model").index(value)
    selector.setProperty("currentIndex", index)
    selector.activated.emit(index)


def assert_preset(window, preset):
    assert item(window, "providerPresetSelector").property("currentText") == preset["id"]
    for name in ("baseUrl", "model", "reviewModel"):
        assert item(window, name + "Field").property("text") == preset[name]
    for name in ("apiMode", "responseFormat"):
        assert item(window, name + "Selector").property("currentText") == preset[name]
    assert item(window, "reasoningSelect").property("currentText") == preset["reasoningEffort"]
    for field, name in (
        ("timeoutField", "timeout"), ("maxTokensField", "maxOutputTokens"),
        ("parallelDocumentsField", "parallelDocuments"), ("parallelRequestsField", "maxParallelRequests"),
        ("requestsPerMinuteField", "requestsPerMinute"),
    ):
        assert float(item(window, field).property("text")) == preset[name]


def test_first_launch_and_every_preset_use_the_backend_defaults(qapp):
    with settings_window(qapp) as (backend, window):
        presets = {preset["id"]: preset for preset in backend.providerPresets}
        assert_preset(window, presets["openai"])
        saved = load_preferences()
        for identifier, preset in presets.items():
            if identifier == "custom":
                continue
            choose(window, "providerPresetSelector", identifier)
            assert_preset(window, preset)
            assert item(window, "restoreProviderPresetButton").isVisible()
        choose(window, "providerPresetSelector", "custom")
        assert not item(window, "restoreProviderPresetButton").isVisible()
        assert load_preferences() == saved


def test_explicit_restore_updates_only_the_draft_and_keeps_an_equivalent_key(qapp):
    update_preferences({
        "provider_preset": "openai", "api_mode": "chat", "model": "manually-chosen",
        "review_model": "", "timeout": 95, "max_output_tokens": 12345,
    })
    with settings_window(qapp) as (backend, window):
        preset = next(row for row in backend.providerPresets if row["id"] == "openai")
        key = item(window, "apiKeyField")
        key.setProperty("text", "synthetic-draft")
        window.setProperty("keyVisible", True)
        remember = item(window, "rememberKey")
        remember.setProperty("checked", False)
        model = item(window, "modelField")
        assert model.property("text") == "manually-chosen"
        assert item(window, "reviewModelField").property("text") == ""
        button = item(window, "restoreProviderPresetButton")
        for index, code in enumerate(LANGUAGE_METADATA):
            backend.setUiLanguage(code)
            backend.setUiTheme("dark" if index % 2 else "light")
            QTest.qWait(20)
            assert model.property("text") == "manually-chosen"
            assert item(window, "maxTokensField").property("text") == "12345"
            assert QAccessible.queryAccessibleInterface(button).text(QAccessible.Text.Name) == translate(
                "Відновити рекомендовані"
            )
            selector = item(window, "providerPresetSelector")
            assert selector.mapToScene(QPointF(selector.width(), 0)).x() < button.mapToScene(QPointF()).x()
            assert button.mapToScene(QPointF(button.width(), 0)).x() <= window.width()
        before = load_preferences()
        click(window, "restoreProviderPresetButton")
        assert_preset(window, preset)
        assert not window.property("keyVisible") and window.property("savedEndpointSelected")
        assert key.property("text") == "synthetic-draft" and not remember.property("checked")
        model.setProperty("text", "edited-again")
        click(window, "providerPresetSelector")
        QTest.keyClick(window, Qt.Key_Return)
        QTest.qWait(20)
        assert_preset(window, preset)
        assert key.property("text") == "synthetic-draft"
        assert backend.settings["model"] == "manually-chosen" and load_preferences() == before


def test_session_choice_survives_restart_without_deleting_another_providers_key(qapp):
    with settings_window(qapp) as (backend, window):
        other = next(row for row in backend.providerPresets if row["id"] == "anthropic")
        credentials.save_api_key(other["baseUrl"], "synthetic-other", other["apiMode"])
        item(window, "modelField").setProperty("text", "my-selection")
        item(window, "reviewModelField").setProperty("text", "")
        item(window, "timeoutField").setProperty("text", "97")
        item(window, "rememberKey").setProperty("checked", False)
        item(window, "apiKeyField").setProperty("text", "synthetic-session")
        click(window, "saveSettingsButton")
        settle(qapp, backend)
        assert backend.settings["keyPresent"] and not backend.settings["keyStored"]
        assert not item(window, "apiKeyField").property("text")

    with settings_window(qapp) as (backend, window):
        assert not backend.settings["keyPresent"]
        assert item(window, "modelField").property("text") == "my-selection"
        assert item(window, "reviewModelField").property("text") == ""
        assert item(window, "timeoutField").property("text") == "97"
        remember = item(window, "rememberKey")
        assert not remember.property("checked")
        choose(window, "providerPresetSelector", "anthropic")
        assert remember.property("checked")
        choose(window, "providerPresetSelector", "openai")
        assert not remember.property("checked")
        choose(window, "providerPresetSelector", "anthropic")
        click(window, "saveSettingsButton")
        settle(qapp, backend)
        assert backend.settings["keyStored"]
        assert credentials.load_api_key(other["baseUrl"], other["apiMode"]) == "synthetic-other"


def test_protocol_change_clears_key_and_removal_only_across_credential_scopes(qapp):
    update_preferences({"provider_preset": "openai", "api_mode": "chat"})
    with settings_window(qapp) as (backend, window):
        key = item(window, "apiKeyField")
        key.setProperty("text", "synthetic-original")
        click(window, "saveSettingsButton")
        settle(qapp, backend)
        assert backend.settings["keyStored"]
        saved_hint = key.property("placeholderText")
        key.setProperty("text", "synthetic-replacement")
        choose(window, "apiModeSelector", "responses")
        assert window.property("savedEndpointSelected")
        assert key.property("text") == "synthetic-replacement"
        choose(window, "apiModeSelector", "gemini")
        assert not window.property("savedEndpointSelected")
        assert not key.property("text") and key.property("placeholderText") != saved_hint
        choose(window, "apiModeSelector", "chat")
        window.setProperty("removeSavedKey", True)
        choose(window, "apiModeSelector", "anthropic")
        assert not window.property("removeSavedKey")
        assert backend.settings["keyStored"]


def test_editing_the_endpoint_keeps_only_equivalent_credentials(qapp):
    with settings_window(qapp) as (_, window):
        key = item(window, "apiKeyField")
        remember = item(window, "rememberKey")
        key.setProperty("text", "synthetic-draft")
        remember.setProperty("checked", False)
        field = item(window, "baseUrlField")
        field.forceActiveFocus()
        QTest.keyClick(window, Qt.Key_End)
        QTest.keyClick(window, Qt.Key_Slash)
        assert window.property("savedEndpointSelected")
        assert key.property("text") == "synthetic-draft" and not remember.property("checked")
        QTest.keyClick(window, Qt.Key_A)
        assert not window.property("savedEndpointSelected")
        assert not key.property("text") and remember.property("checked")
        QTest.keyClick(window, Qt.Key_Backspace)
        assert window.property("savedEndpointSelected") and not remember.property("checked")
        assert not key.property("text")
