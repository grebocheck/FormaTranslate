"""Exercise the first-run paths with real QML clicks and an offline model catalog."""

from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt, QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtTest import QTest
from support import pump
from ui_support import click, forbid_provider_requests, item

from forma.core.models import Cancelled
from forma.localization.catalog import CatalogTranslator
from forma.presentation import setup_workflow
from forma.presentation.backend import Backend
from forma.providers.local_setup import OLLAMA_MODELS, LocalSetupError, LocalState
from forma.settings.config import Settings


@pytest.fixture
def first_run(qapp, monkeypatch):
    requests = forbid_provider_requests(monkeypatch)
    monkeypatch.setattr(Backend, "_read_settings", lambda _: Settings(
        model="example", provider_preset="openai", api_mode="responses",
    ))
    backend = Backend()
    actions = []

    def inspect(service):
        actions.append(service)
        return LocalState(service, service == "lmstudio", True, ("test-model",) if service == "lmstudio" else (), False)

    monkeypatch.setattr(backend._local_setup.service, "inspect", inspect)
    translator = CatalogTranslator(qapp)
    qapp.installTranslator(translator)
    engine = QQmlApplicationEngine()
    engine.rootContext().setContextProperty("backend", backend)
    backend.languageChanged.connect(engine.retranslate)
    warnings = []
    engine.warnings.connect(lambda values: warnings.extend(str(v) for v in values))
    engine.load(QUrl.fromLocalFile(str(Path("src/forma/ui/Main.qml").resolve())))
    assert engine.rootObjects(), warnings
    window = engine.rootObjects()[0]
    window.resize(960, 680)
    pump(qapp, lambda: not backend.settingsLoading)
    try:
        yield backend, window, actions
    finally:
        backend._local_setup.close()
        pump(qapp, lambda: not backend._threads)
        window.close()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.removeTranslator(translator)
    assert not warnings, warnings
    assert not requests


def test_demo_back_and_official_links_do_not_probe_or_save(first_run, monkeypatch):
    backend, window, actions = first_run
    opened = []
    monkeypatch.setattr(setup_workflow.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    click(window, "demoStartButton")
    assert item(window, "demoPage").isVisible()
    click(window, "demoVendorButton")
    click(window, "demoBackButton")
    click(window, "cloudStartButton")
    click(window, "getKeyButton")
    backend.openSetupLink("https://invalid.example/")
    assert opened == ["https://platform.openai.com/api-keys"]
    item(window, "apiKeyField").setProperty("text", "synthetic")
    click(window, "localSetupButton")
    click(window, "lmStudioTab")
    click(window, "localInstallButton")
    assert opened[-1] == "https://lmstudio.ai/download"
    QTest.keyClick(window, Qt.Key_Escape)
    assert window.property("page") == 2
    assert item(window, "apiKeyField").property("text") == "synthetic"
    assert not backend._settings.api_key and not actions


def test_local_choice_discards_cloud_draft_then_waits_for_save(first_run, qapp):
    backend, window, actions = first_run
    click(window, "cloudStartButton")
    item(window, "apiKeyField").setProperty("text", "synthetic")
    click(window, "localSetupButton")
    click(window, "lmStudioTab")
    assert not actions
    click(window, "localInspectButton")
    pump(qapp, lambda: not backend.localSetup["operation"])
    assert actions == ["lmstudio"]
    backend.setUiTheme("dark")
    backend.setUiLanguage("en")
    click(window, "useLocalModelButton")
    assert window.property("page") == 2
    assert window.property("providerPresetId") == "lmstudio"
    assert item(window, "apiKeyField").property("text") == ""
    assert item(window, "modelField").property("text") == "test-model"
    assert backend._settings.model == "example"
    assert not item(window, "apiKeyField").isVisible()
    click(window, "localKeyButton")
    assert item(window, "apiKeyField").isVisible()
    click(window, "saveSettingsButton")
    pump(qapp, lambda: not backend.settingsSaving and window.property("page") == 0)
    assert backend._settings.model == "test-model"
    assert backend._settings.base_url == "http://localhost:1234/v1"
    assert not backend._settings.api_key
    selector = item(window, "reviewModeSelector")
    assert selector.isVisible()
    selector.activated.emit(0)
    assert not item(window, "reviewEnabled").property("checked")
    selector.activated.emit(1)
    assert item(window, "reviewEnabled").property("checked")
    click(window, "localShortcut")
    assert item(window, "lmStudioTab").property("checked")
    assert actions == ["lmstudio"]


def test_ollama_start_pull_cancel_retry_are_explicit(first_run, qapp, monkeypatch):
    backend, window, actions = first_run
    service = backend._local_setup.service

    def start(cancelled):
        actions.append("start")
        return LocalState("ollama", True, True, ("another",), True)

    def pull(model, report, cancelled):
        actions.append(model)
        report(63, "download")
        if actions.count(model) == 1:
            assert cancelled.wait(4)
            raise Cancelled()
        return LocalState("ollama", True, True, ("another", model), True)

    monkeypatch.setattr(service, "start_ollama", start)
    monkeypatch.setattr(service, "pull_ollama", pull)
    click(window, "localStartButton")
    backend.runLocalSetup("ollama", "start", "")
    backend.runLocalSetup("ollama", "pull", OLLAMA_MODELS[0])
    assert not actions
    click(window, "localInspectButton")
    pump(qapp, lambda: not backend.localSetup["operation"])
    assert actions == ["ollama"]
    click(window, "localLaunchButton")
    pump(qapp, lambda: not backend.localSetup["operation"])
    backend.runLocalSetup("ollama", "pull", "not-allowed")
    assert actions == ["ollama", "start"]
    click(window, "downloadModelButton")
    pump(qapp, lambda: backend.localSetup["progress"] == 63)
    click(window, "localBackButton")
    click(window, "localShortcut")
    assert not item(window, "lmStudioTab").isEnabled()
    click(window, "cancelLocalButton")
    pump(qapp, lambda: not backend.localSetup["operation"])
    assert backend.localSetup["error"] == "cancelled"
    click(window, "downloadModelButton")
    pump(qapp, lambda: not backend.localSetup["operation"])
    assert actions == ["ollama", "start", OLLAMA_MODELS[0], OLLAMA_MODELS[0]]
    assert not item(window, "downloadModelButton").isEnabled()
    click(window, "useLocalModelButton")
    assert item(window, "modelField").property("text") == OLLAMA_MODELS[0]
    assert backend._settings.model == "example"


def test_failed_new_check_does_not_offer_stale_catalog(first_run, qapp, monkeypatch):
    backend, window, _ = first_run
    click(window, "localStartButton")
    click(window, "lmStudioTab")
    click(window, "localInspectButton")
    pump(qapp, lambda: not backend.localSetup["operation"])
    assert item(window, "useLocalModelButton").isVisible()

    def unavailable(service):
        raise LocalSetupError("unavailable")

    monkeypatch.setattr(backend._local_setup.service, "inspect", unavailable)
    click(window, "localInspectButton")
    pump(qapp, lambda: not backend.localSetup["operation"])
    assert not item(window, "useLocalModelButton").isVisible()
    assert "порт" in item(window, "localSetupStatus").property("text")
