"""The shared document workspace retains identity across modes and history."""

import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt, QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtTest import QTest
from support import pump
from ui_support import click, item

from forma.localization.catalog import LANGUAGE_METADATA, CatalogTranslator
from forma.presentation import documents_workflow
from forma.presentation.backend import Backend
from forma.settings.config import Settings


@pytest.fixture
def workspace_window(qapp, reviewed, monkeypatch):
    backend, result, segment = reviewed

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Workspace navigation must not call the provider")

    monkeypatch.setattr("forma.providers.client.Provider.complete", forbidden)
    translator = CatalogTranslator(qapp)
    qapp.installTranslator(translator)
    engine = QQmlApplicationEngine()
    backend.languageChanged.connect(engine.retranslate)
    engine.rootContext().setContextProperty("backend", backend)
    warnings = []
    engine.warnings.connect(lambda values: warnings.extend(str(value) for value in values))
    engine.load(QUrl.fromLocalFile(str(Path("src/forma/ui/Main.qml").resolve())))
    assert engine.rootObjects(), warnings
    window = engine.rootObjects()[0]
    window.setWidth(960)
    window.setHeight(680)
    QTest.qWait(20)
    yield backend, result, segment, window, warnings
    backend.cancelReviewEdit()
    pump(qapp, lambda: not backend._threads)
    window.close()
    engine.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.removeTranslator(translator)


def test_uniform_repeats_are_opt_in_for_one_project_and_captured_at_start(
    qapp, workspace_window, monkeypatch, xlsx_file,
):
    backend, _result, _segment, window, warnings = workspace_window
    backend._settings = Settings(base_url="http://localhost/v1", model="draft", review_model="editor")
    click(window, "translationModeTab")
    click(window, "translationOptionsButton")
    repeats = item(window, "uniformRepeatsEnabled")
    glossary = item(window, "autoGlossaryEnabled")
    assert glossary.isVisible() and not repeats.isVisible()
    backend.setUniformRepeats(True)
    assert not backend.uniformRepeats
    assert backend.createMemoryProject("First", "uk", "en")
    first = backend.memoryProject["id"]
    QTest.qWait(30)
    assert not glossary.isVisible() and repeats.isVisible() and not repeats.property("checked")
    click(window, "uniformRepeatsEnabled")
    assert backend.selectMemoryProject(first)
    backend.setUiTheme("dark")
    backend.setUiLanguage("en")
    assert repeats.property("checked") and backend.uniformRepeats
    assert backend.createMemoryProject("Second", "uk", "en")
    assert not repeats.property("checked") and not backend.uniformRepeats
    assert backend.selectMemoryProject(first)
    assert not repeats.property("checked")
    click(window, "uniformRepeatsEnabled")
    click(window, "closeTranslationOptionsButton")
    backend.addFiles([str(xlsx_file)])
    pump(qapp, lambda: not backend._threads)
    captured, release = [], threading.Event()

    def run(queue, folder, options, *_args, **_kw):
        captured.append(options)
        assert release.wait(10)

    monkeypatch.setattr(documents_workflow, "run_documents", run)
    try:
        click(window, "translateButton")
        pump(qapp, lambda: bool(captured))
        assert captured[0].memory_project_id == first and captured[0].uniform_repeats
        assert captured[0].review
        backend.setUniformRepeats(False)
        assert backend.uniformRepeats
        backend._settings = backend._settings.with_overrides(model="next-draft", review_model="next-editor")
        backend.changed.emit()
        assert item(window, "documentTranslationModel").property("text") == "Translation · draft"
        assert item(window, "documentReviewModel").property("text") == "Review · editor"
        assert not warnings, "\n".join(warnings)
    finally:
        release.set()
        pump(qapp, lambda: not backend._threads)


def test_document_models_distinguish_history_and_next_run_in_all_languages(
    qapp, workspace_window, xlsx_file,
):
    backend, _result, _segment, window, warnings = workspace_window
    backend._settings = Settings(base_url="http://localhost/v1", model="draft", review_model="editor")
    click(window, "translationModeTab")
    draft = item(window, "documentTranslationModel")
    editor = item(window, "documentReviewModel")
    requests = item(window, "documentReviewRequests")
    recorded = item(window, "documentRecordedModels")
    assert recorded.isVisible() and not requests.isVisible()
    assert draft.property("text") == "Переклад · fixture-model"
    assert editor.property("text") == "Редактура · —"  # No review metadata in this legacy record.
    backend._workspace_document()["reviewModel"] = "old-editor"
    backend.changed.emit()
    assert editor.property("text") == "Редактура · old-editor"

    backend.addFiles([str(xlsx_file)])
    pump(qapp, lambda: not backend._threads)
    # A finished selection should not hide the pending queue's settings.
    backend.selectWorkspaceDocument("history:attempt")
    for language in LANGUAGE_METADATA:
        backend.setUiLanguage(language)
        QTest.qWait(25)
        assert not recorded.isVisible()
        assert draft.property("text").endswith(" · draft")
        assert editor.property("text").endswith(" · editor")
        for label in (draft, editor, requests):
            assert label.isVisible() and not label.property("truncated")
            assert label.x() >= 0 and label.x() + label.width() <= label.parentItem().width() + 1
    backend.setUiLanguage("uk")
    click(window, "translationOptionsButton")
    click(window, "reviewEnabled")
    assert editor.property("text") == "Редактура · Вимкнено"
    assert not requests.isVisible()
    backend._settings = backend._settings.with_overrides(review_model="")
    backend.changed.emit()
    click(window, "reviewEnabled")
    click(window, "closeTranslationOptionsButton")
    assert editor.property("text") == "Редактура · draft"
    assert requests.isVisible()
    backend._settings = backend._settings.with_overrides(model="model-" + "x" * 120)
    backend.changed.emit()
    QTest.qWait(25)
    assert draft.property("truncated") and editor.property("truncated")
    assert requests.isVisible() and not requests.property("truncated")
    assert not warnings, "\n".join(warnings)


def test_shared_sidebar_keeps_exact_selection_for_ready_and_reviewed_documents(
    qapp, workspace_window, xlsx_file,
):
    backend, _result, _segment, window, warnings = workspace_window
    backend.addFiles([str(xlsx_file)])
    pump(qapp, lambda: not backend._threads)
    ready_id = next(row["id"] for row in backend.documents if row["path"] == str(xlsx_file))
    history_id = "history:attempt"
    assert {row["id"] for row in backend.workspaceDocuments} == {history_id, ready_id}

    click(window, "translationTab")
    click(window, "workspaceDocumentRow_" + ready_id)
    click(window, "reviewTab")
    assert backend.workspaceDocumentId == backend.reviewDocumentId == ready_id
    assert backend.selectedDocument["id"] == ready_id
    assert not backend.reviewSummary["hasResult"]
    assert not backend.reviewEntries
    assert item(window, "translationTab").property("checked")
    click(window, "translationModeTab")
    assert window.property("page") == 0
    assert backend.workspaceDocumentId == ready_id

    click(window, "workspaceDocumentRow_" + history_id)
    click(window, "reviewTab")
    pump(qapp, lambda: not backend._threads)
    assert backend.workspaceDocumentId == backend.reviewDocumentId == history_id
    assert backend.reviewSummary["hasResult"]
    click(window, "quickTranslationTab")
    assert window.property("page") == 4
    click(window, "translationTab")
    assert window.property("page") == 1
    assert backend.workspaceDocumentId == history_id
    assert {row["id"] for row in backend.documents} == {ready_id}
    assert {row["id"] for row in backend._library.load_queue()} == {ready_id}
    assert not warnings, "\n".join(warnings)


def test_initial_inspections_block_start_but_files_added_during_a_run_keep_pause_available(
    qapp, workspace_window, monkeypatch, tmp_path,
):
    backend, _result, _segment, window, warnings = workspace_window
    backend._settings = Settings(base_url="http://localhost/v1", model="offline")
    first, slow, extra = [tmp_path / f"{name}.txt" for name in ("first", "slow", "extra")]
    for path in (first, slow, extra):
        path.write_text("Sample text", encoding="utf-8")
    release_read, release_run = threading.Event(), threading.Event()
    open_document = documents_workflow.open_document

    def inspect(path, *, check_cancel):
        if path != first:
            assert release_read.wait(10)
        return open_document(path, check_cancel=check_cancel)

    def run(*_args, **_kwargs):
        assert release_run.wait(10)

    monkeypatch.setattr(documents_workflow, "open_document", inspect)
    monkeypatch.setattr(documents_workflow, "run_documents", run)
    try:
        click(window, "translationModeTab")
        backend.addFiles([first.as_uri(), slow.as_uri()])
        pump(qapp, lambda: backend.pendingDocumentCount == 1)
        button = item(window, "translateButton")
        assert not button.isEnabled()
        # The open historical result is not part of this batch.
        assert button.property("text") == "Завантажуємо… 1/2"
        backend.setUiLanguage("en")
        assert button.property("text") == "Loading… 1/2"
        backend.setUiLanguage("uk")

        click(window, "workspaceDocumentRow_" + backend.documents[1]["id"])
        click(window, "workspaceFileActionsButton")
        click(window, "removeDocumentButton")
        assert button.isEnabled() and button.property("text") == "Перекласти (1)"
        click(window, "translateButton")
        assert backend.translating
        backend.addFiles([extra.as_uri()])
        assert backend.loadingDocumentCount == 1
        click(window, "translateButton")
        assert backend.paused
        release_read.set()
        pump(qapp, lambda: backend.loadingDocumentCount == 0)
        assert [row["path"] for row in backend._queue.snapshot()] == [str(first), str(extra)]
        click(window, "translateButton")
        assert not backend.paused
        assert not warnings, "\n".join(warnings)
    finally:
        release_read.set()
        release_run.set()
        pump(qapp, lambda: not backend._threads)


def test_opened_history_documents_remain_available_and_keep_independent_review_views(
    qapp, workspace_window, tmp_path,
):
    backend, result, segment, window, warnings = workspace_window
    second_report = tmp_path / "second.report.json"
    second_report.write_bytes(result.report.read_bytes())
    original = backend._history_entry("attempt")
    backend._library.add_history({
        **original, "id": "second", "name": "Second historical document.docx",
        "report": str(second_report),
    })
    backend._history = backend._library.list_history()
    backend.reviewHistory("second")
    pump(qapp, lambda: not backend._threads)
    backend.reviewHistory("attempt")
    pump(qapp, lambda: not backend._threads)
    click(window, "translationTab")
    click(window, "reviewTab")
    backend.setReviewFilter("all")
    backend.setReviewSearch("Heat meter commissioning")
    backend.selectReviewEntry(segment.id)
    first_entries = [row["id"] for row in backend.reviewEntries]
    assert first_entries

    click(window, "workspaceDocumentRow_history:second")
    pump(qapp, lambda: not backend._threads)
    assert backend.reviewSearch == ""
    backend.setReviewFilter("issues")
    click(window, "workspaceDocumentRow_history:attempt")
    pump(qapp, lambda: not backend._threads)
    assert backend.reviewFilter == "all"
    assert backend.reviewSearch == "Heat meter commissioning"
    assert backend.selectedReviewId == segment.id
    assert [row["id"] for row in backend.reviewEntries] == first_entries
    assert {row["id"] for row in backend.workspaceDocuments} == {"history:attempt", "history:second"}
    assert backend.documents == backend._library.load_queue() == []
    # An open menu keeps its original document even if selection changes before
    # the action. Closing a historical tab never removes its report or history.
    click(window, "workspaceFileActionsButton")
    backend.selectWorkspaceDocument("history:second")
    pump(qapp, lambda: not backend._threads)
    click(window, "removeDocumentButton")
    assert backend.workspaceDocumentId == "history:second"
    assert [row["id"] for row in backend.workspaceDocuments] == ["history:second"]
    assert {row["id"] for row in backend.historyEntries} == {"attempt", "second"}
    assert result.report.is_file() and second_report.is_file()
    assert not warnings, "\n".join(warnings)


def test_continuous_review_pairs_and_file_actions_are_available_in_all_locales(
    qapp, workspace_window, monkeypatch,
):
    backend, result, segment, window, warnings = workspace_window
    opened = []
    monkeypatch.setattr(backend, "openPath", opened.append)
    click(window, "translationTab")
    click(window, "reviewTab")
    pump(qapp, lambda: not backend._threads)
    backend.selectReviewEntry(segment.id)
    source = item(window, "reviewSourceText")
    translation = item(window, "reviewTranslationText")
    assert item(window, "reviewEntryList").isVisible()
    assert source.isVisible() and translation.isVisible()
    assert source.property("readOnly") and source.property("selectByMouse")
    assert translation.property("readOnly") and translation.property("selectByMouse")
    for language, theme in (("uk", "light"), ("en", "dark"), ("pl", "light"),
                            ("de", "dark"), ("fr", "light"), ("es", "dark")):
        backend.setUiLanguage(language)
        backend.setUiTheme(theme)
        QTest.qWait(20)
        assert backend.workspaceDocumentId == "history:attempt"
        assert backend.selectedReviewId == segment.id
        from forma.localization.catalog import translate

        assert item(window, "reviewLocation_" + segment.id).property("text").startswith(translate("Документ") + " · ")
        assert backend.selectedReviewEntry["location"].startswith("document · ")
        assert source.height() >= source.property("contentHeight")
        assert translation.height() >= translation.property("contentHeight")
        assert source.mapToScene(QPointF()).x() < translation.mapToScene(QPointF()).x()
        assert abs(source.mapToScene(QPointF()).y() - translation.mapToScene(QPointF()).y()) < 1
        assert item(window, "reviewEntryList").isVisible()
        assert backend.selectedReviewId == segment.id
        click(window, "workspaceFileActionsButton")
        assert item(window, "reviewOriginalButton").isVisible()
        assert item(window, "reviewOutputButton").isEnabled()
        assert item(window, "reviewReportButton").isEnabled()
        QTest.keyClick(window, Qt.Key_Escape)
        QTest.qWait(20)
    click(window, "workspaceFileActionsButton")
    click(window, "reviewOriginalButton")
    assert opened == [str(result.source)]
    click(window, "workspaceFileActionsButton")
    click(window, "reviewReportButton")
    assert opened == [str(result.source), str(result.report.with_suffix(".html"))]
    assert not warnings, "\n".join(warnings)


def test_translation_choices_restore_with_the_document_session_after_restart(
    qapp, monkeypatch, docx_file,
):
    monkeypatch.setattr(Backend, "_read_settings", lambda _: Settings(model="offline"))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Restoring a workspace must not start translation")

    monkeypatch.setattr("forma.providers.client.Provider.complete", forbidden)
    translator = CatalogTranslator(qapp)
    qapp.installTranslator(translator)
    windows = []
    warnings = []

    def load(backend):
        engine = QQmlApplicationEngine()
        backend.languageChanged.connect(engine.retranslate)
        engine.rootContext().setContextProperty("backend", backend)
        engine.warnings.connect(lambda values: warnings.extend(str(value) for value in values))
        engine.load(QUrl.fromLocalFile(str(Path("src/forma/ui/Main.qml").resolve())))
        assert engine.rootObjects(), warnings
        window = engine.rootObjects()[0]
        window.setWidth(960)
        window.setHeight(680)
        windows.append((backend, engine, window))
        QTest.qWait(20)
        return window

    def select(window, name, index):
        control = click(window, name)
        QTest.keyClick(window, Qt.Key_Home)
        for _ in range(index):
            QTest.keyClick(window, Qt.Key_Down)
        QTest.keyClick(window, Qt.Key_Return)
        QTest.qWait(20)
        assert control.property("currentIndex") == index

    try:
        original = Backend()
        original.addFiles([str(docx_file)])
        pump(qapp, lambda: not original._threads)
        window = load(original)
        select(window, "sourceLanguage", 1)
        select(window, "targetLanguage", 1)
        click(window, "translationOptionsButton")
        select(window, "documentDomainSelector", 1)
        click(window, "reviewEnabled")
        click(window, "autoGlossaryEnabled")
        expected = {"sourceLanguage": "en", "targetLanguage": "uk",
                    "domain": "Технічна документація", "review": False, "autoGlossary": False}
        assert original.workspaceOptions == expected
        click(window, "closeTranslationOptionsButton")
        click(window, "reviewTab")
        selected = original.workspaceDocumentId
        window.close()
        QTest.qWait(20)

        restarted = Backend()
        pump(qapp, lambda: not restarted._threads)
        assert restarted.workspaceOptions == expected
        window = load(restarted)
        assert window.property("page") == 1
        assert restarted.workspaceDocumentId == selected
        assert restarted.workspaceMode == "review"
        assert restarted.workspaceOptions == expected
        assert not restarted.busy
        click(window, "translationModeTab")
        assert item(window, "sourceLanguage").property("currentIndex") == 1
        assert item(window, "targetLanguage").property("currentIndex") == 1
        click(window, "translationOptionsButton")
        assert item(window, "documentDomainSelector").property("currentIndex") == 1
        assert not item(window, "reviewEnabled").property("checked")
        assert not item(window, "autoGlossaryEnabled").property("checked")
        assert not warnings, "\n".join(warnings)
    finally:
        for backend, engine, window in windows:
            pump(qapp, lambda current=backend: not current._threads)
            window.close()
            engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.removeTranslator(translator)


def test_sidebar_drag_keyboard_and_responsive_width_preserve_the_saved_preference(
    qapp, workspace_window,
):
    backend, _result, _segment, window, warnings = workspace_window
    window.setWidth(1920)
    window.setHeight(1000)
    QTest.qWait(30)
    sidebar = item(window, "workspaceSidebar")
    divider = item(window, "workspaceSidebarDivider")
    assert sidebar.width() == 320
    selected = backend.workspaceDocumentId
    options = dict(backend.workspaceOptions)
    filename = "Technical specification — heat meter commissioning and calibration requirements — revision 2026.docx"
    backend._workspace_document()["name"] = filename
    backend.changed.emit()
    QTest.qWait(20)
    label = item(window, "workspaceDocumentName_" + selected)
    assert label.property("text") == filename
    assert label.property("lineCount") == 2
    assert label.property("maximumLineCount") == 2

    start = divider.mapToScene(QPointF(divider.width() / 2, divider.height() / 2)).toPoint()
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(window, start + QPoint(100, 0), 20)
    QTest.qWait(20)
    assert sidebar.width() == 420
    assert backend.workspaceView["sidebarWidth"] == 320  # Save once the drag ends.
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, start + QPoint(100, 0))
    QTest.qWait(20)
    assert backend.workspaceView["sidebarWidth"] == 420
    assert divider.hasActiveFocus()
    QTest.keyClick(window, Qt.Key_Left)
    QTest.qWait(20)
    assert sidebar.width() == backend.workspaceView["sidebarWidth"] == 410
    QTest.keyClick(window, Qt.Key_End)
    QTest.qWait(20)
    assert sidebar.width() == 440
    QTest.keyClick(window, Qt.Key_Home)
    QTest.qWait(20)
    assert sidebar.width() == 240
    QTest.keyClick(window, Qt.Key_Right)
    QTest.qWait(20)
    assert sidebar.width() == 250
    assert backend.setWorkspaceView({"sidebarWidth": 410, "previewMode": "paired"})

    window.setWidth(960)
    window.setHeight(680)
    QTest.qWait(30)
    assert 240 <= sidebar.width() <= 280
    assert item(window, "workspaceContent").width() >= 600
    assert backend.workspaceView["sidebarWidth"] == 410
    assert backend.workspaceDocumentId == selected and backend.workspaceOptions == options
    window.setWidth(1920)
    QTest.qWait(30)
    assert sidebar.width() == 410
    assert label.property("text") == filename
    window.close()
    QTest.qWait(20)
    restarted = Backend()
    pump(qapp, lambda: not restarted._threads)
    assert restarted.workspaceView == {"sidebarWidth": 410, "previewMode": "paired"}
    assert restarted.workspaceOptions == options
    assert restarted.workspaceDocumentId == selected
    assert not warnings, "\n".join(warnings)
