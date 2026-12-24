from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Property, QObject, QThread, QTimer, Signal, Slot

from forma import __version__
from forma.core.formats import DOCUMENT_FILTER, MEMORY_SUFFIXES, format_capabilities
from forma.core.models import (
    MAX_TRANSLATION_INSTRUCTIONS,
    FormaError,
)
from forma.localization.catalog import available_languages, match_language, set_language
from forma.localization.catalog import translate_ui_message as tr
from forma.memory.store import TranslationMemory
from forma.persistence.library import TranslationLibrary
from forma.presentation.demo import export_demo
from forma.presentation.document_model import DocumentListModel
from forma.presentation.documents_workflow import DocumentInspection, DocumentWorkflow
from forma.presentation.file_availability import FileAvailability
from forma.presentation.file_dialogs import FilePickers
from forma.presentation.glossary_controller import GlossaryController
from forma.presentation.history_workflow import HistoryWorkflow
from forma.presentation.memory_workflow import MemoryWorkflow
from forma.presentation.ocr_workflow import OcrWorkflow
from forma.presentation.preview_controller import PreviewController
from forma.presentation.quick_controller import QuickTranslator
from forma.presentation.recovery_workflow import RecoveryWorkflow
from forma.presentation.review_workflow import ReviewWorkflow
from forma.presentation.session_workflow import SessionWorkflow
from forma.presentation.settings_workflow import SettingsWorkflow
from forma.presentation.setup_workflow import SetupWorkflow, open_setup_link
from forma.presentation.usage_controller import UsageController
from forma.providers.presets import provider_presets
from forma.settings.config import Settings, load_preferences
from forma.settings.connection import same_connection


class TaskThread(QThread):
    event = Signal(str, object)

    def __init__(self, task, parent=None):
        super().__init__(parent)
        self.task = task

    def run(self):
        try:
            self.task(self.event.emit)
        except FormaError as exc:
            self.event.emit("error", str(exc))
        except Exception as exc:
            self.event.emit(
                "error",
                f"Не вдалося завершити дію ({type(exc).__name__}). Перевірте документ і налаштування.",
            )


class Backend(
    QObject, SessionWorkflow, ReviewWorkflow, RecoveryWorkflow, HistoryWorkflow, SettingsWorkflow, MemoryWorkflow, OcrWorkflow, DocumentWorkflow
):
    changed = Signal()
    languageChanged = Signal()
    uiThemeChanged = Signal()
    reviewEditChanged = Signal()
    previewChanged = Signal()
    segmentsChanged = Signal()
    recoveryStarted = Signal()
    memoryProjectDeleted = Signal(str)
    closedReady = Signal()
    workerAvailabilityReady = Signal(int, object)
    settingsSaved = Signal()
    localSetupChanged = Signal()

    def __init__(self):
        super().__init__()
        preference = os.environ.get("FORMA_UI_LANGUAGE") or load_preferences().get(
            "ui_language", "system"
        )
        self._ui_language = (
            "system" if preference == "system" else match_language(preference) or "system"
        )
        set_language(self._ui_language)
        theme = load_preferences().get("ui_theme", "system")
        self._ui_theme = theme if theme in {"system", "light", "dark"} else "system"
        self._file_status = FileAvailability(self)
        self._file_status.changed.connect(self.changed.emit)
        self._segments_cache = None
        self._segments_snapshot = None
        self._history_cache = None
        self._documents = []
        self._document_model = DocumentListModel(self)
        self._workspace_document_model = DocumentListModel(self)
        self._review_entry_model = DocumentListModel(self)
        self._skip_document_sync = False
        self._progress_rows = set()
        self._progress_timer = QTimer(self, singleShot=True, interval=100)
        self._progress_timer.timeout.connect(self._flush_progress)
        self._selected = ""
        self._threads: list[TaskThread] = []
        self._inspection_pending: dict[str, str] = {}
        self._inspection_active: dict[str, DocumentInspection] = {}
        self._busy = False
        self._translation_active = False
        self._scan_active = False
        self._scan_progress = 0
        self._scan_message = ""
        self._abbyy_handoff = {}
        self._pdf_continuation = None
        self._paused = False
        self._control = None
        self._message = ""
        self._message_details = []
        self._message_kind = "info"
        self._instructions_error = ""
        self._api_status = "Очікує налаштування"
        self._settings = self._read_settings()
        self._settings_saving = False
        self._settings_loading = self._settings.key_source == "pending_keyring"
        self._worker_availability = {"pdfReady": False, "scanConverterReady": False, "abbyyReady": False, "abbyyDetectedPath": ""}
        self._worker_probe_key = None
        self._worker_probe_generation = 0
        self._worker_probe_running = False
        self.workerAvailabilityReady.connect(self._receive_worker_availability)
        self._usage = UsageController(
            self, settings=lambda: self._settings, launch=self._launch, closing=lambda: self._closing,
            available=lambda: not self._settings_loading and self._settings.key_source != "unavailable_keyring",
            loading=lambda: self._settings_loading,
        )
        self.languageChanged.connect(self._usage.changed.emit)
        self._folder = load_preferences().get("output_folder") or str(
            Path.home() / "Documents" / "Forma"
        )
        self._glossary = {}
        self._glossary_name = ""
        self._standalone_glossary = {}
        self._standalone_glossary_name = ""
        self._memory = None
        self._memory_projects = []
        self._memory_project = None
        self._uniform_repeats = False
        self._memory_working = False
        self._memory_message = ""
        self._memory_message_error = False
        self._memory_reference = {"source": "", "output": "", "report": ""}
        self._memory_conflict = {}
        self._memory_conflict_request = None
        requested_memory_project = self._settings.memory_project_id
        try:
            self._memory = TranslationMemory()
            self._memory_projects = self._memory.list_projects()
            if self._settings.memory_project_id:
                self._memory_project = next(
                    (project for project in self._memory_projects if project.id == self._settings.memory_project_id),
                    None,
                )
                if self._memory_project:
                    self._glossary = dict(self._memory_project.glossary)
                else:
                    self._settings = self._settings.with_overrides(memory_project_id="")
                    self._memory_message = "Вибраний проєкт пам’яті недоступний. Пам’ять вимкнено; виберіть інший проєкт."
                    self._memory_message_error = True
        except FormaError as exc:
            self._memory_message, self._memory_message_error = str(exc), True
        self._closing = False
        self._local_setup = SetupWorkflow(self)
        self._pickers = FilePickers(self)
        self._queue = None
        self._run_options = None
        self._run_context = None
        self._history = []
        self._history_loading = False
        self._model_choices = []
        self._models_busy = False
        self._models_message = ""
        self._models_generation = 0
        self._review_document_id = ""
        self._history_review = None
        self._review_generation = 0
        self._review_enabled = False
        self._review_running = False
        self._review_pending = False
        self._review_all_entries = []
        self._review_entries = []
        self._review_positions = {}
        self._review_selected = ""
        self._review_filter = "all"
        self._review_search = ""
        self._review_summary = self._empty_review_summary()
        self._review_context = None
        self._review_accepted = {}
        self._review_edits = {}
        self._review_editing = False
        self._review_refilter = False
        self._close_after_review = False
        self._review_model_snapshot = None
        self._review_draft_text = ""
        self._review_edit_error = ""
        self._review_action_error = ""
        self._review_saving = False
        self._quick = QuickTranslator(
            self,
            settings=lambda: self._settings,
            launch=self._launch,
            available=lambda: not self.busy and not self._closing and not self._review_saving,
            pickers=self._pickers,
            output_folder=lambda: self._folder,
        )
        self._quick.activityChanged.connect(self.changed.emit)
        self.changed.connect(self._quick.changed.emit)
        self._glossary_editor = GlossaryController(
            self,
            snapshot=lambda: self._glossary_context(refresh=True),
            apply=self._apply_glossary_draft,
            documents=lambda: [
                d["path"]
                for d in self._documents
                if Path(d["path"]).suffix.lower() in MEMORY_SUFFIXES and d.get("status") != "loading"
            ],
            settings=lambda: self._settings,
            available=lambda: (
                not self.busy
                and not self._closing
                and not self._review_editing
                and not self._review_saving
            ),
            launch=self._launch,
            pickers=self._pickers,
        )
        self._glossary_editor.activityChanged.connect(self.changed.emit)
        self.changed.connect(self._glossary_editor.changed.emit)
        self.languageChanged.connect(self._glossary_editor.changed.emit)
        self._library = None
        self._restored_ids = set()
        try:
            self._library = TranslationLibrary()
            self._documents = self._library.load_queue()
            self._history = self._library.list_history()
            for document in self._documents:
                document["segments"] = []
                if document["status"] in ("queued", "translating", "paused"):
                    recorded = next(
                        (entry for entry in self._history if entry["id"] == document.get("runId")),
                        None,
                    )
                    if recorded:
                        document.update(
                            status=recorded["status"],
                            statusText="Відновлено з історії",
                            runId="",
                            output=recorded.get("output", ""),
                            report=recorded.get("report", ""),
                            elapsedSeconds=recorded.get("elapsedSeconds", 0),
                            warningCount=recorded.get("warningCount", 0),
                            error=recorded.get("error", ""),
                        )
                    else:
                        document.update(
                            status="interrupted", statusText="Перервано закриттям застосунку"
                        )
                        self._record_history(document)
                if document["status"] in ("ready", "loading", "interrupted"):
                    document.update(status="loading", statusText="Перевіряємо документ", runId="")
            self._selected = self._documents[0]["id"] if self._documents else ""
            self._restored_ids = {d["id"] for d in self._documents if d["status"] == "loading"}
            QTimer.singleShot(0, self._restore_queue)
        except FormaError as exc:
            self._library = None
            self._notice(str(exc), "error")
        self._initialize_workspace()
        self._preview = PreviewController(self, selected=self._workspace_document, launch=self._launch)
        self._preview.changed.connect(self.previewChanged.emit)
        self.languageChanged.connect(self._preview.retranslate)
        if requested_memory_project and self._memory_message_error and not self._message:
            self._notice(self._memory_message, "warning")
        self._refresh_worker_availability()
        self.changed.connect(self._sync_document_model)
        self.languageChanged.connect(self._sync_document_model)
        self._sync_document_model()
        self._restore_selected_preview()
        if self._settings_loading:
            self._load_saved_credentials()

    def _sync_document_model(self):
        if self._skip_document_sync:
            self._skip_document_sync = False
            return
        # A full refresh includes any pending progress, including terminal results.
        self._progress_timer.stop()
        self._progress_rows.clear()
        self._document_model.sync(DocumentWorkflow.documents(self))
        self._workspace_document_model.sync(SessionWorkflow.workspaceDocuments(self))
        # Even a cached Python list is copied into a QVariantList by QML.
        # Progress and results for unrelated files must not replace the preview.
        source = self._segment_source()
        if not self._same_segment_source(self._segments_snapshot, source):
            self._segments_snapshot = source
            self.segmentsChanged.emit()
        snapshot = self._review_model_snapshot
        if snapshot is None or snapshot[0] is not self._review_entries or snapshot[1] != self._ui_language:
            self._review_model_snapshot = (self._review_entries, self._ui_language)
            self._review_entry_model.sync(ReviewWorkflow.reviewEntries(self))

    def _read_settings(self):
        return Settings.load(load_credentials=False)

    @Property(QObject, constant=True)
    def usage(self):
        return self._usage

    @Property(QObject, constant=True)
    def quickTranslator(self):
        return self._quick

    @Property(str, notify=languageChanged)
    def uiLanguage(self):
        return self._ui_language

    @Property("QVariantList", notify=languageChanged)
    def uiLanguages(self):
        return available_languages()

    @Property(str, constant=True)
    def appVersion(self):
        return __version__

    @Slot(str)
    def setUiLanguage(self, code):
        return SettingsWorkflow.setUiLanguage(self, code)

    @Property(str, notify=uiThemeChanged)
    def uiTheme(self):
        return self._ui_theme

    @Slot(str)
    def setUiTheme(self, code):
        return SettingsWorkflow.setUiTheme(self, code)

    @staticmethod
    def _display_document(document):
        # Localize only UI metadata. Never translate document text, paths, IDs,
        # persisted review fingerprints, or the canonical worker messages.
        return {
            k: tr(v) if k in {"statusText", "error", "size", "workflowText"} and isinstance(v, str) else v
            for k, v in document.items()
            if k not in {"segments", "result", "scopeNotes"}
        }

    @staticmethod
    def _display_entry(entry):
        return {
            **entry,
            "location": tr(entry.get("location", "")),
            "messages": [tr(message) for message in entry.get("messages", [])],
        }

    @staticmethod
    def _empty_review_summary():
        return {
            "segments": 0,
            "attention": 0,
            "notes": 0,
            "loading": False,
            "error": "",
            "hasResult": False,
            "accepted": 0,
            "edited": 0,
        }

    @Property("QVariantList", notify=changed)
    def reviewDocuments(self):
        return ReviewWorkflow.reviewDocuments(self)

    @Property("QVariantMap", notify=changed)
    def reviewDocument(self):
        return ReviewWorkflow.reviewDocument(self)

    @Property(str, notify=changed)
    def reviewDocumentId(self):
        return self._review_document_id

    @Property("QVariantList", notify=changed)
    def reviewEntries(self):
        return ReviewWorkflow.reviewEntries(self)

    @Property(int, notify=changed)
    def reviewEntryIndex(self):
        return self._review_positions.get(self._review_selected, -1)

    @Property(int, notify=changed)
    def reviewEntryCount(self):
        return len(self._review_entries)

    @Property(QObject, constant=True)
    def reviewEntryModel(self):
        return self._review_entry_model

    @Property("QVariantMap", notify=changed)
    def reviewSummary(self):
        return ReviewWorkflow.reviewSummary(self)

    @Property(str, notify=changed)
    def reviewFilter(self):
        return self._review_filter

    @Property(str, notify=changed)
    def reviewSearch(self):
        return self._review_search

    @Property(str, notify=changed)
    def selectedReviewId(self):
        return self._review_selected

    @Property("QVariantMap", notify=changed)
    def selectedReviewEntry(self):
        return ReviewWorkflow.selectedReviewEntry(self)

    @Property(bool, notify=reviewEditChanged)
    def reviewEditing(self):
        return self._review_editing

    @Property(str, notify=reviewEditChanged)
    def reviewDraftText(self):
        return self._review_draft_text

    @Property(str, notify=reviewEditChanged)
    def reviewEditError(self):
        return tr(self._review_edit_error)

    @Property(str, notify=reviewEditChanged)
    def reviewActionError(self):
        return tr(self._review_action_error)

    @Property(bool, notify=reviewEditChanged)
    def reviewSaving(self):
        return self._review_saving

    @Property(bool, notify=changed)
    def reviewHasEdits(self):
        return bool(self._review_edits)

    @Slot()
    def beginReviewEdit(self):
        return ReviewWorkflow.beginReviewEdit(self)

    @Slot(str)
    def updateReviewDraft(self, text):
        return ReviewWorkflow.updateReviewDraft(self, text)

    @Slot()
    def cancelReviewEdit(self):
        return ReviewWorkflow.cancelReviewEdit(self)

    @Slot(result=bool)
    def applyReviewEdit(self):
        return ReviewWorkflow.applyReviewEdit(self)

    @Slot()
    def discardReviewEdit(self):
        return ReviewWorkflow.discardReviewEdit(self)

    @Slot(result=bool)
    def alignReviewReferences(self):
        return ReviewWorkflow.alignReviewReferences(self)

    @Slot()
    def confirmReviewEntry(self):
        return ReviewWorkflow.confirmReviewEntry(self)

    @Slot()
    def reopenReviewEntry(self):
        return ReviewWorkflow.reopenReviewEntry(self)

    @Slot()
    def exportReviewEdits(self):
        return ReviewWorkflow.exportReviewEdits(self)

    @Slot(str)
    def setReviewFilter(self, value):
        return ReviewWorkflow.setReviewFilter(self, value)

    @Slot(str)
    def setReviewSearch(self, value):
        return ReviewWorkflow.setReviewSearch(self, value)

    @Slot(str)
    def selectReviewEntry(self, entry_id):
        return ReviewWorkflow.selectReviewEntry(self, entry_id)

    @Slot(int)
    def stepReviewEntry(self, delta):
        return ReviewWorkflow.stepReviewEntry(self, delta)

    @Slot(str)
    def selectReviewDocument(self, document_id):
        return ReviewWorkflow.selectReviewDocument(self, document_id)

    @Slot()
    def activateReview(self):
        return ReviewWorkflow.activateReview(self)

    @Slot(str)
    def reviewHistory(self, entry_id):
        return ReviewWorkflow.reviewHistory(self, entry_id)

    @Slot()
    def openReviewReport(self):
        return ReviewWorkflow.openReviewReport(self)

    @Property(bool, notify=changed)
    def canAddDocuments(self):
        return not self._closing and (
            not self._busy
            or (self._translation_active and self._queue is not None and self._queue.allow_additions)
        )

    @Property("QVariantList", notify=changed)
    def historyEntries(self):
        return HistoryWorkflow.historyEntries(self)

    @Slot()
    def refreshFileAvailability(self):
        self._file_status.refresh()

    @Property(bool, notify=changed)
    def historyLoading(self):
        return self._history_loading

    @Property("QStringList", notify=changed)
    def modelChoices(self):
        return self._model_choices

    @Property(bool, notify=changed)
    def modelsBusy(self):
        return self._models_busy

    @Property(str, notify=changed)
    def modelsMessage(self):
        return tr(self._models_message)

    @Slot()
    def clearModels(self):
        return SettingsWorkflow.clearModels(self)

    @Slot("QVariantMap")
    def refreshModels(self, values):
        return SettingsWorkflow.refreshModels(self, values)

    @Slot()
    def openOutputFolder(self):
        return HistoryWorkflow.openOutputFolder(self)

    @Slot(str)
    def openHistoryOutput(self, entry_id):
        return HistoryWorkflow.openHistoryOutput(self, entry_id)

    @Slot(str)
    def openHistoryFolder(self, entry_id):
        return HistoryWorkflow.openHistoryFolder(self, entry_id)

    @Slot(str)
    def openHistoryReport(self, entry_id):
        return HistoryWorkflow.openHistoryReport(self, entry_id)

    @Slot(str)
    def requeueHistory(self, entry_id):
        return HistoryWorkflow.requeueHistory(self, entry_id)

    @Slot(str)
    def forgetHistory(self, entry_id):
        return HistoryWorkflow.forgetHistory(self, entry_id)

    @Slot()
    def importHistory(self):
        return HistoryWorkflow.importHistory(self)

    def setWindow(self, window):
        self._pickers.window = window

    @Slot(str, result="QVariantMap")
    def documentCapabilities(self, file_format):
        return format_capabilities(file_format)

    @Slot()
    def pickDocuments(self):
        if self.canAddDocuments:
            self._pickers.choose(
                "Додати документи",
                self.addFiles,
                multiple=True,
                name_filter=DOCUMENT_FILTER,
            )

    @Slot()
    def pickOutputFolder(self):
        if not self._busy:
            self._pickers.choose(
                "Папка перекладів",
                lambda paths: self.setOutputFolder(paths[0]),
                directory=self._folder,
                folder=True,
            )

    @Slot()
    def pickGlossary(self):
        if not self._busy:
            self._pickers.choose(
                "Глосарій CSV",
                lambda paths: self.loadGlossary(paths[0]),
                name_filter="Глосарій (*.csv)",
            )

    def _notice(self, message, kind="info", *, details=()):
        self._message, self._message_kind = message, kind
        self._message_details = list(details)
        self.changed.emit()

    def _launch(self, task, handler=None, done=None):
        thread = TaskThread(task, self)
        thread.event.connect(handler or self._handle_event)

        def cleanup():
            self._threads.remove(thread)
            if done:
                done()
            thread.deleteLater()
            if self._closing and not self._threads:
                self.closedReady.emit()

        thread.finished.connect(cleanup)
        self._threads.append(thread)
        thread.start()

    @Property("QVariantList", notify=changed)
    def documents(self):
        return DocumentWorkflow.documents(self)

    @Property(QObject, constant=True)
    def documentModel(self):
        return self._document_model

    @Property(int, notify=changed)
    def documentCount(self):
        return len(self._documents)

    @Property(int, notify=changed)
    def loadingDocumentCount(self):
        return sum(document["status"] == "loading" for document in self._documents)

    @Property("QVariantMap", notify=changed)
    def documentModelPlan(self):
        return DocumentWorkflow.documentModelPlan(self)

    @Property(bool, notify=changed)
    def hasCompletedDocuments(self):
        return any(document["status"] == "done" for document in self._documents)

    @Property(bool, notify=changed)
    def pendingHasPdf(self):
        return bool(DocumentWorkflow.pendingPdf(self))

    @Property("QVariantMap", notify=changed)
    def pendingPdf(self):
        return DocumentWorkflow.pendingPdf(self)

    @Slot(int, int, result=bool)
    def canMoveQueue(self, index, delta):
        return DocumentWorkflow.canMoveQueue(self, index, delta)

    @Slot(str, str)
    def setDocumentPdfMode(self, document_id, mode):
        return DocumentWorkflow.setDocumentPdfMode(self, document_id, mode)

    @Property(QObject, constant=True)
    def workspaceDocumentModel(self):
        return self._workspace_document_model

    @Property("QVariantList", notify=changed)
    def workspaceDocuments(self):
        return SessionWorkflow.workspaceDocuments(self)

    @Property(str, notify=changed)
    def workspaceDocumentId(self):
        return self._selected

    @Property(str, notify=changed)
    def workspaceMode(self):
        return self._workspace_mode

    @Property("QVariantMap", notify=changed)
    def workspaceOptions(self):
        return dict(self._workspace_options)

    @Property("QVariantMap", notify=changed)
    def workspaceView(self):
        return dict(self._workspace_view)

    @Slot("QVariantMap", result=bool)
    def setWorkspaceView(self, view):
        return SessionWorkflow.setWorkspaceView(self, view)

    @Property("QVariantMap", notify=previewChanged)
    def previewState(self):
        return self._preview.state()

    @Property(QObject, constant=True)
    def previewPageModel(self):
        return self._preview._pages.model

    @Slot(str, int)
    def openDocumentPreview(self, mode, width):
        self._preview.open(mode, width)

    @Slot(str, int, int, int)
    def requestDocumentPreviewRange(self, mode, first, last, width):
        self._preview.request_range(mode, first, last, width)

    @Slot(str, int, int)
    def requestDocumentPreview(self, mode, page, width):
        self._preview.request(mode, page, width)

    @Slot("QVariantMap", result=bool)
    def setWorkspaceOptions(self, options):
        return SessionWorkflow.setWorkspaceOptions(self, options)

    @Slot(str)
    def openWorkspaceReport(self, document_id):
        return SessionWorkflow.openWorkspaceReport(self, document_id)

    @Property(int, notify=changed)
    def pendingDocumentCount(self):
        return SessionWorkflow.pendingDocumentCount(self)

    @Slot(str)
    def selectWorkspaceDocument(self, document_id):
        return SessionWorkflow.selectWorkspaceDocument(self, document_id)

    @Slot(str)
    def closeWorkspaceDocument(self, document_id):
        return SessionWorkflow.closeWorkspaceDocument(self, document_id)

    @Slot(str)
    def setWorkspaceMode(self, mode):
        return SessionWorkflow.setWorkspaceMode(self, mode)

    @Property(str, notify=changed)
    def selectedId(self):
        return self._selected

    @Property("QVariantMap", notify=changed)
    def selectedDocument(self):
        return DocumentWorkflow.selectedDocument(self)

    @Property("QVariantList", notify=segmentsChanged)
    def segments(self):
        return DocumentWorkflow.segments(self)

    @Property("QVariantList", notify=changed)
    def issues(self):
        return DocumentWorkflow.issues(self)

    @Property("QVariantMap", notify=changed)
    def settings(self):
        return SettingsWorkflow.settings(self)

    @Slot(int, object)
    def _receive_worker_availability(self, generation, available):
        return SettingsWorkflow._receive_worker_availability(self, generation, available)

    @Slot()
    def refreshWorkerAvailability(self):
        return SettingsWorkflow.refreshWorkerAvailability(self)

    @Property(str, notify=changed)
    def translationInstructions(self):
        return self._settings.translation_instructions

    @Property(int, constant=True)
    def maximumInstructionsLength(self):
        return MAX_TRANSLATION_INSTRUCTIONS

    @Property(str, notify=changed)
    def instructionsError(self):
        return tr(self._instructions_error)

    @Slot(str, result=bool)
    def saveTranslationInstructions(self, value):
        return SettingsWorkflow.saveTranslationInstructions(self, value)

    @Property("QVariantList", notify=languageChanged)
    def providerPresets(self):
        return provider_presets()

    @Slot(str, str, str, str, result=bool)
    def sameConnection(self, base, mode, other_base, other_mode):
        return same_connection(base, mode, other_base, other_mode)

    @Property(bool, notify=changed)
    def busy(self):
        return self._busy or self._settings_saving or self._settings_loading or self._quick.busy or self._glossary_editor.working

    @Property(bool, notify=changed)
    def settingsSaving(self):
        return self._settings_saving

    @Property(bool, notify=changed)
    def settingsLoading(self):
        return self._settings_loading

    @Property(bool, notify=changed)
    def paused(self):
        return self._paused

    @Property(bool, notify=changed)
    def translating(self):
        return self._translation_active

    @Property(bool, notify=changed)
    def translationPreparing(self):
        return DocumentWorkflow.translationPreparing(self)

    @Property(bool, notify=changed)
    def recognizingScan(self):
        return self._scan_active

    @Property(int, notify=changed)
    def scanProgress(self):
        return self._scan_progress

    @Property(str, notify=changed)
    def scanMessage(self):
        return tr(self._scan_message)

    @Property(str, notify=changed)
    def queueSummary(self):
        active = sum(d["status"] == "translating" for d in self._documents)
        queued = sum(d["status"] == "queued" for d in self._documents)
        return tr(f"Перекладаємо: {active} · у черзі: {queued}")

    @Property(str, notify=changed)
    def message(self):
        if not self._message:
            return ""
        return " ".join(tr(message) for message in (self._message, *self._message_details))

    @Property(str, notify=changed)
    def messageKind(self):
        return self._message_kind

    @Property(str, notify=changed)
    def apiStatus(self):
        return tr(self._api_status)

    @Property(str, notify=changed)
    def outputFolder(self):
        return self._folder

    @Property(str, notify=changed)
    def glossaryName(self):
        return self._glossary_name

    @Property(int, notify=changed)
    def glossaryCount(self):
        return len(self._glossary)

    @Property(QObject, constant=True)
    def glossaryEditor(self):
        return self._glossary_editor

    @staticmethod
    def _memory_project_data(project):
        if project is None:
            return {}
        return {
            "id": project.id,
            "name": project.name,
            "sourceLanguage": project.source_language,
            "targetLanguage": project.target_language,
            "glossaryRevision": project.glossary_revision,
            "glossaryCount": len(project.glossary),
        }

    @Property("QVariantList", notify=changed)
    def memoryProjects(self):
        return MemoryWorkflow.memoryProjects(self)

    @Property("QVariantMap", notify=changed)
    def memoryProject(self):
        return self._memory_project_data(self._memory_project)

    @Property(bool, notify=changed)
    def uniformRepeats(self):
        return bool(self._memory_project and self._uniform_repeats)

    @Slot(bool)
    def setUniformRepeats(self, enabled):
        if not self._memory_project or self.busy or self._review_editing or self._review_saving:
            return
        if self._uniform_repeats != enabled:
            self._uniform_repeats = enabled
            self.changed.emit()

    @Property(bool, notify=changed)
    def memoryWorking(self):
        return self._memory_working

    @Property(str, notify=changed)
    def memoryMessage(self):
        return tr(self._memory_message)

    @Property(bool, notify=changed)
    def memoryMessageError(self):
        return self._memory_message_error

    @Property("QVariantMap", notify=changed)
    def memoryReference(self):
        return dict(self._memory_reference)

    @Property("QVariantMap", notify=changed)
    def memoryConflict(self):
        return dict(self._memory_conflict)

    @Slot(str, result=bool)
    def selectMemoryProject(self, project_id):
        return MemoryWorkflow.selectMemoryProject(self, project_id)

    @Slot(str, str, str, result=bool)
    def createMemoryProject(self, name, source_language, target_language):
        return MemoryWorkflow.createMemoryProject(self, name, source_language, target_language)

    @Slot(str)
    def deleteMemoryProject(self, project_id):
        return MemoryWorkflow.deleteMemoryProject(self, project_id)

    @Slot()
    def prepareMemoryReference(self):
        return MemoryWorkflow.prepareMemoryReference(self)

    @Slot(str, str)
    def setMemoryReferencePath(self, kind, value):
        return MemoryWorkflow.setMemoryReferencePath(self, kind, value)

    @Slot(str)
    def pickMemoryReference(self, kind):
        return MemoryWorkflow.pickMemoryReference(self, kind)

    @Slot(bool)
    def importMemoryReference(self, preferred=False):
        return MemoryWorkflow.importMemoryReference(self, preferred)

    @Property(bool, notify=changed)
    def canRememberReviewWording(self):
        return MemoryWorkflow.canRememberReviewWording(self)

    @Slot()
    def rememberReviewWording(self):
        return MemoryWorkflow.rememberReviewWording(self)

    @Slot()
    def clearMemoryConflict(self):
        return MemoryWorkflow.clearMemoryConflict(self)

    @Slot()
    def replaceReviewWording(self):
        return MemoryWorkflow.replaceReviewWording(self)

    @Slot(str)
    def selectDocument(self, document_id):
        return DocumentWorkflow.selectDocument(self, document_id)

    @Slot()
    def dismissMessage(self):
        self._message = ""
        self.changed.emit()

    @Slot("QVariantList")
    def addFiles(self, urls):
        return DocumentWorkflow.addFiles(self, urls)

    @Slot(str)
    def recognizeSelectedPdf(self, source_language):
        return OcrWorkflow.recognizeSelectedPdf(self, source_language)

    @Property("QVariantMap", notify=changed)
    def abbyyHandoff(self):
        return dict(self._abbyy_handoff)

    @Slot(str)
    def openSelectedInAbbyy(self, source_language):
        return OcrWorkflow.openSelectedInAbbyy(self, source_language)

    @Slot(bool)
    def importAbbyyResult(self, reviewed):
        return OcrWorkflow.importAbbyyResult(self, reviewed)

    @Slot()
    def copyAbbyySourcePath(self):
        return OcrWorkflow.copyAbbyySourcePath(self)

    @Slot()
    def dismissAbbyyHandoff(self):
        return OcrWorkflow.dismissAbbyyHandoff(self)

    @Slot(str)
    def removeDocument(self, document_id):
        return DocumentWorkflow.removeDocument(self, document_id)

    @Slot(str, int)
    def moveDocument(self, document_id, delta):
        return DocumentWorkflow.moveDocument(self, document_id, delta)

    @Slot()
    def clearCompleted(self):
        return DocumentWorkflow.clearCompleted(self)

    @Slot(str)
    def setOutputFolder(self, url):
        return DocumentWorkflow.setOutputFolder(self, url)

    @Slot(str)
    def loadGlossary(self, url):
        return MemoryWorkflow.loadGlossary(self, url)

    @Slot()
    def clearGlossary(self):
        return MemoryWorkflow.clearGlossary(self)

    @Slot("QVariantMap", result=bool)
    @Slot("QVariantMap", bool, result=bool)
    def saveSettings(self, values, test_after_save=False):
        return SettingsWorkflow.saveSettings(self, values, test_after_save=test_after_save)

    @Slot()
    def reloadEnv(self):
        return SettingsWorkflow.reloadEnv(self)

    @Slot()
    def testConnection(self):
        return SettingsWorkflow.testConnection(self)

    @Slot(str, str, str, bool, bool)
    def start(self, source_language, target_language, domain, review, auto_glossary):
        return DocumentWorkflow.start(
            self, source_language, target_language, domain, review, auto_glossary
        )

    @Slot()
    def togglePause(self):
        return DocumentWorkflow.togglePause(self)

    @Slot()
    def cancel(self):
        return DocumentWorkflow.cancel(self)

    @Slot(str)
    def openPath(self, path):
        return DocumentWorkflow.openPath(self, path)

    @Slot()
    def openSelectedReport(self):
        return DocumentWorkflow.openSelectedReport(self)

    @Slot()
    def openFailureReport(self):
        return DocumentWorkflow.openFailureReport(self)

    @Slot(str)
    def exportDemo(self, variant):
        export_demo(self, variant)

    @Slot(str)
    def openSetupLink(self, name):
        open_setup_link(self, name)

    @Property("QVariantMap", notify=localSetupChanged)
    def localSetup(self):
        return dict(self._local_setup.state)

    @Slot(str, str, str)
    def runLocalSetup(self, service, operation, model):
        self._local_setup.run(service, operation, model)

    @Slot()
    def cancelLocalSetup(self):
        self._local_setup.cancel.set()

    @Slot(result=bool)
    def requestClose(self):
        return DocumentWorkflow.requestClose(self)

    @Slot(str, object)
    def _handle_event(self, kind, payload):
        return DocumentWorkflow._handle_event(self, kind, payload)
