from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPersistentModelIndex, QTimer
from PySide6.QtTest import QSignalSpy
from support import pump

from forma.core.models import Cancelled, FormaError, Options, Segment, TranslationResult
from forma.documents.ooxml import OfficeDocument
from forma.persistence.files import available_output
from forma.persistence.review_store import ReviewStore
from forma.presentation.backend import Backend
from forma.presentation.documents_workflow import DocumentWorkflow
from forma.settings.config import ENV_FIELDS, Settings
from forma.settings.credentials import CredentialError
from forma.translation.engine import file_digest
from forma.translation.reports import write_translation_report


class FakeEngine:
    calls = []
    outcomes = {}

    def __init__(self, settings, control):
        self.settings = settings
        self.control = control

    def translate(self, source, folder, options, progress):
        self.calls.append(source)
        progress(25, "Test translation")
        outcome = self.outcomes.get(source.name)
        if outcome == "error":
            raise FormaError("Fixture translation failed")
        if outcome == "cancelled":
            raise Cancelled("Fixture translation cancelled")
        folder.mkdir(parents=True, exist_ok=True)
        output = available_output(source, options.target_language, folder)
        shutil.copyfile(source, output)
        report = output.with_name(output.name + ".forma.json")
        report.write_text(
            json.dumps(
                {
                    "source": str(source),
                    "output": str(output),
                    "options": {
                        "source_language": options.source_language,
                        "target_language": options.target_language,
                    },
                    "model": self.settings.model,
                }
            )
        )
        report.with_suffix(".html").write_text("Fixture bilingual report")
        return TranslationResult(
            source,
            output,
            [],
            {},
            [],
            input_tokens=11,
            output_tokens=7,
            elapsed_seconds=0.25,
            report=report,
        )


@pytest.fixture
def factory(qapp, monkeypatch, tmp_path):
    for name in [*ENV_FIELDS.values(), "OPENAI_API_KEY"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("forma.presentation.documents_workflow.TranslationEngine", FakeEngine)
    monkeypatch.setattr("forma.presentation.settings_workflow.load_api_key", lambda *args, **kwargs: "")
    FakeEngine.calls, FakeEngine.outcomes = [], {}
    instances = []

    def create():
        backend = Backend()
        backend._settings = Settings(base_url="http://localhost/v1", model="fixture-model")
        instances.append(backend)
        return backend

    yield create
    for backend in instances:
        backend.cancel()
    pump(qapp, lambda: all(not backend._threads for backend in instances))


@pytest.fixture
def inspection_batch(factory, qapp, monkeypatch, tmp_path):
    release = threading.Event()
    lock = threading.Lock()
    state = {"active": 0, "peak": 0, "calls": [], "cancelled": []}

    def inspect(path, *, check_cancel):
        with lock:
            state["calls"].append(path)
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            assert release.wait(10), "Inspection must be released by its test"
            check_cancel()
            return SimpleNamespace(segments=[Segment("test", "Paragraph", "Text")])
        except Cancelled:
            with lock:
                state["cancelled"].append(path)
            raise
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr("forma.presentation.documents_workflow.open_document", inspect)
    paths = [tmp_path / f"inspection-{index}.docx" for index in range(12)]
    for path in paths:
        path.write_bytes(b"Offline fixture parsed by the blocked stand-in")
    backend = factory()
    try:
        yield backend, paths, state, release
    finally:
        release.set()
        pump(qapp, lambda: not backend._threads)
        assert state["active"] == 0


def test_inspection_honors_single_document_limit_and_removal_skips_waiting_files(
    inspection_batch, qapp,
):
    backend, paths, state, release = inspection_batch
    backend._settings = backend._settings.with_overrides(parallel_documents=1)
    backend.addFiles([str(path) for path in paths])
    pump(qapp, lambda: state["active"] == 1)
    assert len(backend._threads) == 1 and len(backend._inspection_pending) == 11
    backend._inspect_document(backend._documents[0])
    assert len(backend._inspection_pending) == 11  # Repeated restore/inspection is coalesced.
    for document_id in list(backend._inspection_pending):
        backend.removeDocument(document_id)
    assert len(backend.documents) == 1 and not backend._inspection_pending
    release.set()
    pump(qapp, lambda: not backend._threads)
    assert state["calls"] == [paths[0]] and state["peak"] == 1
    assert backend.documents[0]["status"] == "ready"


def test_closing_drops_waiting_inspections_and_drains_only_two_active_parsers(
    inspection_batch, qapp,
):
    backend, paths, state, release = inspection_batch
    backend._settings = backend._settings.with_overrides(parallel_documents=8)
    backend.addFiles([str(path) for path in paths])
    pump(qapp, lambda: state["active"] == 2)
    assert len(backend._threads) == 2 and len(backend._inspection_pending) == 10
    closed = []
    backend.closedReady.connect(lambda: closed.append(True))
    assert not backend.requestClose()
    assert not backend._inspection_pending and not closed
    release.set()
    pump(qapp, lambda: not backend._threads)
    assert set(state["calls"]) == set(paths[:2]) and state["peak"] == 2
    assert set(state["cancelled"]) == set(paths[:2])
    assert all(row["status"] == "loading" for row in backend._library.load_queue())
    assert not backend.historyEntries
    assert not backend._inspection_active and closed == [True]


def test_removing_an_active_inspection_only_cancels_that_file(inspection_batch, qapp):
    backend, paths, state, release = inspection_batch
    backend._settings = backend._settings.with_overrides(parallel_documents=2)
    backend.addFiles([str(path) for path in paths[:3]])
    pump(qapp, lambda: state["active"] == 2)
    backend.removeDocument(backend.documents[0]["id"])
    release.set()
    pump(qapp, lambda: not backend._threads)
    assert state["cancelled"] == [paths[0]]
    assert [row["path"] for row in backend.documents] == [str(path) for path in paths[1:3]]
    assert backend.pendingDocumentCount == 2 and not backend.historyEntries


def test_progress_changes_only_its_document_row_without_resetting_delegates(
    factory, qapp, docx_file, tmp_path, monkeypatch,
):
    other = tmp_path / "second.docx"
    shutil.copyfile(docx_file, other)
    backend = factory()
    backend.addFiles([str(docx_file), str(other)])
    pump(qapp, lambda: not backend._threads)
    model = backend.documentModel
    retained = QPersistentModelIndex(model.index(0))
    resets, changes = QSignalSpy(model.modelReset), QSignalSpy(model.dataChanged)
    first_id = backend._documents[0]["id"]
    with monkeypatch.context() as patch:
        patch.setattr(DocumentWorkflow, "documents", lambda *_: pytest.fail("Progress rebuilt the queue"))
        backend._handle_event("progress", {"id": first_id, "percent": 20, "text": "Working"})
    assert resets.count() == 0 and changes.count() == 1
    assert retained.isValid() and model.data(retained, model.ROW_ROLE)["progress"] == 20
    backend._documents.reverse()
    backend.changed.emit()
    assert retained.row() == 1 and model.data(retained, model.ROW_ROLE)["id"] == first_id
    backend.removeDocument(backend._documents[0]["id"])
    assert retained.isValid() and retained.row() == 0 and resets.count() == 0


def test_progress_bursts_share_a_refresh_without_delaying_phase_changes(
    factory, qapp, docx_file, tmp_path, monkeypatch,
):
    other = tmp_path / "second.docx"
    shutil.copyfile(docx_file, other)
    backend = factory()
    backend.addFiles([str(docx_file), str(other)])
    pump(qapp, lambda: not backend._threads)
    first, second = backend._documents
    for doc in (first, second):
        doc.update(status="queued", statusText="У черзі", phase="")
    backend.changed.emit()
    saved = []
    monkeypatch.setattr(backend, "_persist_queue", lambda: saved.append(True))
    changed = QSignalSpy(backend.changed)
    entries = backend.workspaceDocumentModel
    rows = QSignalSpy(entries.dataChanged)

    def progress(doc, percent, phase="translating"):
        backend._handle_event("progress", {
            "id": doc["id"], "percent": percent, "text": f"Step {percent}", "phase": phase,
        })

    for doc in (first, second):
        backend._handle_event("queued", {"id": doc["id"]})
    assert not saved and not changed.count()
    progress(first, 0, "preparing")
    assert entries.data(entries.index(0), entries.ROW_ROLE)["phase"] == "preparing"
    progress(first, 1)
    progress(second, 1)
    assert entries.data(entries.index(0), entries.ROW_ROLE)["phase"] == "translating"
    assert changed.count() == rows.count() == 3
    for i in range(2500):
        progress(first, i % 100)
        progress(second, i % 75)
    assert changed.count() == 3 and rows.count() == 3
    assert first["progress"] == 99 and second["progress"] == 24
    pump(qapp, lambda: rows.count() == 5)
    assert len(saved) == 2
    for model in (backend.documentModel, entries):
        assert model.data(model.index(0), model.ROW_ROLE)["progress"] == 99
        assert model.data(model.index(1), model.ROW_ROLE)["progress"] == 24

    progress(first, 100)
    backend._handle_event("cancelled", {"id": first["id"], "error": "Stopped"})
    assert entries.data(entries.index(0), entries.ROW_ROLE)["status"] == "cancelled"
    assert not backend._progress_timer.isActive()
    assert len(saved) == 3


def test_queue_survives_restart_without_starting_api_and_missing_files_are_safe(
    factory, qapp, docx_file, tmp_path
):
    second = tmp_path / "second.docx"
    shutil.copyfile(docx_file, second)
    backend = factory()
    backend.addFiles([str(docx_file), str(second)])
    pump(qapp, lambda: not backend._threads)
    assert all(d["status"] == "ready" for d in backend.documents)
    backend.moveDocument(backend.documents[1]["id"], -1)
    original_ids = [d["id"] for d in backend.documents]
    second.unlink()
    restarted = factory()
    pump(
        qapp,
        lambda: (
            len(restarted.documents) == 2
            and all(d["status"] != "loading" for d in restarted.documents)
        ),
    )
    assert [d["id"] for d in restarted.documents] == original_ids
    assert restarted.documents[0]["status"] == "error"
    assert restarted.documents[1]["status"] == "ready"
    assert not FakeEngine.calls
    assert not restarted.busy


def test_restoration_does_not_inspect_newly_added_files_twice(
    factory, qapp, monkeypatch, docx_file
):
    calls = []

    def inspect(path, *, check_cancel):
        calls.append(path)
        return OfficeDocument(path, check_cancel=check_cancel)

    monkeypatch.setattr("forma.presentation.documents_workflow.open_document", inspect)
    backend = factory()
    backend.addFiles([str(docx_file)])
    pump(qapp, lambda: not backend._threads)
    assert calls == [docx_file]


def test_restored_queue_requires_a_fresh_start_after_all_inspections(
    factory, qapp, monkeypatch, docx_file, tmp_path,
):
    second = tmp_path / "second.docx"
    shutil.copyfile(docx_file, second)
    original = factory()
    original.addFiles([str(docx_file), str(second)])
    pump(qapp, lambda: not original._threads)
    release = threading.Event()

    def inspect(path, *, check_cancel):
        if path == second:
            assert release.wait(10)
        return OfficeDocument(path, check_cancel=check_cancel)

    monkeypatch.setattr("forma.presentation.documents_workflow.open_document", inspect)
    restored = factory()
    try:
        pump(qapp, lambda: restored.pendingDocumentCount == 1)
        assert restored.loadingDocumentCount == 1
        restored.start("uk", "en", "General", False, False)
        assert not restored.busy
    finally:
        release.set()
        pump(qapp, lambda: not restored._threads)
    assert not FakeEngine.calls and restored.pendingDocumentCount == 2
    restored.setOutputFolder(str(tmp_path / "output"))
    restored.start("uk", "en", "General", False, False)
    pump(qapp, lambda: not restored.busy)
    assert FakeEngine.calls == [docx_file, second]


def test_interrupted_attempt_becomes_history_once_and_needs_manual_restart(
    factory, qapp, docx_file
):
    backend = factory()
    backend._library.save_queue(
        [
            {
                "id": "job",
                "path": str(docx_file),
                "name": docx_file.name,
                "format": "DOCX",
                "status": "translating",
                "runId": "interrupted-attempt",
                "startedAt": 1,
                "sourceLanguage": "uk",
                "targetLanguage": "en",
                "model": "old-model",
            }
        ]
    )
    restarted = factory()
    pump(qapp, lambda: restarted.documents[0]["status"] == "ready")
    assert not FakeEngine.calls
    assert len(restarted.historyEntries) == 1
    assert restarted.historyEntries[0]["id"] == "interrupted-attempt"
    assert restarted.historyEntries[0]["status"] == "interrupted"
    again = factory()
    pump(qapp, lambda: again.documents[0]["status"] == "ready")
    assert len(again.historyEntries) == 1


def test_restart_keeps_committed_completion_when_queue_snapshot_was_interrupted(
    factory, qapp, docx_file, tmp_path
):
    backend = factory()
    qapp.processEvents()
    output = tmp_path / "finished.en.docx"
    shutil.copyfile(docx_file, output)
    report = output.with_name(output.name + ".forma.json")
    report.write_text("{}")
    backend._library.save_queue(
        [
            {
                "id": "job",
                "path": str(docx_file),
                "name": docx_file.name,
                "format": "DOCX",
                "status": "translating",
                "runId": "committed-attempt",
                "progress": 90,
            }
        ]
    )
    backend._library.add_history(
        {
            "id": "committed-attempt",
            "name": docx_file.name,
            "format": "DOCX",
            "source": str(docx_file),
            "output": str(output),
            "report": str(report),
            "status": "done",
            "finishedAt": 100,
            "elapsedSeconds": 12,
            "inputTokens": 55,
            "outputTokens": 22,
        }
    )
    restarted = factory()
    qapp.processEvents()
    assert restarted.documents[0]["status"] == "done"
    assert restarted.documents[0]["output"] == str(output)
    assert restarted.documents[0]["runId"] == ""
    assert len(restarted.historyEntries) == 1
    assert restarted.historyEntries[0]["status"] == "done"
    assert restarted.historyEntries[0]["inputTokens"] == 55
    assert not FakeEngine.calls


def tracked_office_completion(factory, qapp, docx_file, tmp_path):
    backend = factory()
    qapp.processEvents()
    pump(qapp, lambda: not backend._threads)
    output = tmp_path / "external-completion.uk.docx"
    document = OfficeDocument(docx_file)
    translations = {segment.id: segment.source for segment in document.segments}
    document.write(translations, output)
    result = TranslationResult(
        docx_file, output, document.segments, translations, [], input_tokens=23, output_tokens=11,
        source_sha256=file_digest(docx_file), output_sha256=file_digest(output),
        extraction_profile=document.extraction_profile,
    )
    write_translation_report(result, Options("en", "uk", review=False, auto_glossary=False), "fixture-model")
    failed = {
        "id": "job", "path": str(docx_file), "name": docx_file.name, "format": "DOCX",
        "status": "error", "statusText": "Потрібна увага", "error": "Earlier validation failure",
        "sourceLanguage": "en", "targetLanguage": "uk", "model": "fixture-model", "reviewModel": "",
        "startedAt": 1000, "elapsedSeconds": 1, "diagnosticReport": str(tmp_path / "old.html"),
    }
    Path(failed["diagnosticReport"]).write_text("Earlier private diagnostic")
    Path(failed["diagnosticReport"]).with_suffix(".json").write_text('{"kind":"translation_validation_failure"}')
    history = {
        "id": "failed-attempt", "source": str(docx_file), "name": docx_file.name, "format": "DOCX",
        "status": "error", "finishedAt": 2000, "sourceLanguage": "en", "targetLanguage": "uk",
        "model": "fixture-model", "reviewModel": "",
    }
    backend._library.add_history(history)
    history = {**history, "id": "external-completion", "status": "done", "finishedAt": 5000,
               "output": str(output), "report": str(result.report), "inputTokens": 23,
               "outputTokens": 11, "warningCount": 2, "elapsedSeconds": 2}
    backend._library.add_history(history)
    backend._library.save_queue([failed])
    return backend, failed, history, result


def test_terminal_queue_restores_newer_bound_office_completion_in_background(
    factory, qapp, monkeypatch, docx_file, tmp_path,
):
    import forma.presentation.session_reconcile as module

    original_backend, failed, _, result = tracked_office_completion(factory, qapp, docx_file, tmp_path)
    original = module._validated_completion
    entered, release = threading.Event(), threading.Event()
    ticks = []

    def blocked(*args):
        assert threading.current_thread() is not threading.main_thread()
        entered.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(module, "_validated_completion", blocked)
    timer = QTimer()
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start()
    restarted = factory()
    settings = restarted._settings
    before = (docx_file.read_bytes(), result.output.read_bytes(), result.report.read_bytes())
    try:
        pump(qapp, lambda: entered.is_set() and len(ticks) >= 3)
        assert restarted.documents[0]["status"] == "error" and not restarted.busy
        assert restarted._selected == failed["id"]
        release.set()
        pump(qapp, lambda: not restarted._threads)
        restored = restarted.documents[0]
        assert restored["status"] == "done" and restored["output"] == str(result.output)
        assert restored["report"] == str(result.report) and restored["diagnosticReport"] == ""
        assert restored["tokens"] == "34" and restored["warningCount"] == 2
        assert restarted._selected == failed["id"] and restarted._settings == settings
        assert not restarted.reviewSummary["hasResult"]
        assert original_backend._library.load_queue()[0]["status"] == "done"
        assert len(restarted.historyEntries) == 2 and not FakeEngine.calls
        assert before == (docx_file.read_bytes(), result.output.read_bytes(), result.report.read_bytes())
    finally:
        release.set()
        timer.stop()
        pump(qapp, lambda: not restarted._threads)


def test_terminal_reconciliation_rejects_changed_files_newer_failures_and_new_user_intent(
    factory, qapp, monkeypatch, docx_file, tmp_path,
):
    import forma.presentation.session_reconcile as module

    backend, failed, completed, result = tracked_office_completion(factory, qapp, docx_file, tmp_path)
    original_source, original_output = docx_file.read_bytes(), result.output.read_bytes()
    for path, before in ((docx_file, original_source), (result.output, original_output)):
        path.write_bytes(before + b"changed after report")
        backend._library.save_queue([failed])
        restarted = factory()
        qapp.processEvents()
        pump(qapp, lambda restarted=restarted: not restarted._threads)
        assert restarted.documents[0]["status"] == "error"
        path.write_bytes(before)
    report_bytes = result.report.read_bytes()
    raw_report = json.loads(report_bytes)
    for changes in ({"model": "another-profile"},
                    {"options": {**raw_report["options"], "target_language": "de"}}):
        result.report.write_text(json.dumps({**raw_report, **changes}))
        backend._library.save_queue([failed])
        restarted = factory()
        qapp.processEvents()
        pump(qapp, lambda restarted=restarted: not restarted._threads)
        assert restarted.documents[0]["status"] == "error"
    result.report.write_bytes(report_bytes)
    diagnostic = Path(failed["diagnosticReport"]).with_suffix(".json")
    store = ReviewStore()
    state = store.load(diagnostic)
    edits = {result.segments[0].id: result.translations[result.segments[0].id]}
    store.save(diagnostic, {}, edits, expected_fingerprint=state["reportFingerprint"])
    backend._library.save_queue([failed])
    drafted = factory()
    qapp.processEvents()
    pump(qapp, lambda: not drafted._threads)
    assert drafted.documents[0]["status"] == "error" and not drafted._review_edits
    assert store.load(diagnostic)["edits"] == edits
    store.save(diagnostic, {}, {}, expected_fingerprint=state["reportFingerprint"])
    backend._library.add_history({**completed, "id": "newer-cancellation", "status": "cancelled", "finishedAt": 6000,
                                 "report": "", "output": ""})
    backend._library.save_queue([failed])
    cancelled = factory()
    qapp.processEvents()
    pump(qapp, lambda: not cancelled._threads)
    assert cancelled.documents[0]["status"] == "error"
    backend._library.remove_history("newer-cancellation")
    backend._library.save_queue([failed])
    original = module._validated_completion
    entered, release = threading.Event(), threading.Event()

    def blocked(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(module, "_validated_completion", blocked)
    restarted = factory()
    try:
        pump(qapp, lambda: entered.is_set())
        restarted.requeueHistory(completed["id"])
        pump(qapp, lambda: restarted.documents[0]["status"] == "ready")
        release.set()
        pump(qapp, lambda: not restarted._threads)
        assert restarted.documents[0]["status"] == "ready"
        assert not restarted.documents[0].get("output") and not FakeEngine.calls
    finally:
        release.set()
        pump(qapp, lambda: not restarted._threads)


def test_terminal_attempts_enter_history_and_repeat_creates_new_attempt(
    factory, qapp, docx_file, tmp_path
):
    backend = factory()
    backend.setOutputFolder(str(tmp_path / "output"))
    backend.addFiles([str(docx_file)])
    pump(qapp, lambda: not backend._threads)
    backend.start("uk", "en", "General", True, False)
    pump(qapp, lambda: not backend.busy)
    pump(qapp, lambda: backend.historyEntries[0]["reportExists"])
    first = backend.historyEntries[0]
    assert first["status"] == "done" and first["outputExists"] and first["reportExists"]
    assert first["inputTokens"] == 11 and first["outputTokens"] == 7
    assert first["sourceLanguage"] == "uk" and first["targetLanguage"] == "en"
    backend.start("uk", "en", "General", True, False)
    pump(qapp, lambda: not backend.busy)
    assert len(backend.historyEntries) == 2
    assert len({entry["id"] for entry in backend.historyEntries}) == 2
    assert len({entry["output"] for entry in backend.historyEntries}) == 2
    restarted = factory()
    assert {entry["id"] for entry in restarted.historyEntries} == {
        entry["id"] for entry in backend.historyEntries
    }


@pytest.mark.parametrize("outcome", ["error", "cancelled"])
def test_failed_or_cancelled_attempt_is_saved_once(factory, qapp, docx_file, outcome):
    FakeEngine.outcomes[docx_file.name] = outcome
    backend = factory()
    backend.addFiles([str(docx_file)])
    pump(qapp, lambda: not backend._threads)
    backend.start("uk", "en", "General", False, False)
    pump(qapp, lambda: not backend.busy)
    assert len(backend.historyEntries) == 1
    entry = backend.historyEntries[0]
    assert entry["status"] == outcome
    assert entry["error"] and not entry["output"]
    document = backend.documents[0]
    backend._handle_event(
        "cancelled" if outcome == "cancelled" else "file_error",
        {"id": document["id"], "error": "Repeated signal"},
    )
    assert len(backend.historyEntries) == 1
    assert backend.historyEntries[0]["id"] == entry["id"]


def test_forget_preserves_files_and_folder_actions_use_saved_paths(
    factory, qapp, docx_file, tmp_path, monkeypatch
):
    backend = factory()
    folder = tmp_path / "output"
    backend.setOutputFolder(str(folder))
    backend.addFiles([str(docx_file)])
    pump(qapp, lambda: not backend._threads)
    backend.start("uk", "en", "General", False, False)
    pump(qapp, lambda: not backend.busy)
    entry = backend.historyEntries[0]
    opened = []
    monkeypatch.setattr(backend, "openPath", opened.append)
    backend.openOutputFolder()
    backend.openHistoryOutput(entry["id"])
    backend.openHistoryFolder(entry["id"])
    backend.openHistoryReport(entry["id"])
    assert opened == [
        str(folder),
        entry["output"],
        str(folder),
        str(Path(entry["report"]).with_suffix(".html")),
    ]
    backend.forgetHistory(entry["id"])
    assert not backend.historyEntries
    assert all(Path(path).is_file() for path in (entry["source"], entry["output"], entry["report"]))


def test_report_import_deduplicates_existing_history(factory, qapp, docx_file, tmp_path):
    folder = tmp_path / "old-output"
    folder.mkdir()
    output = folder / "old.en.docx"
    shutil.copyfile(docx_file, output)
    report = output.with_name(output.name + ".forma.json")
    report.write_text(
        json.dumps(
            {
                "source": str(docx_file),
                "output": str(output),
                "options": {"source_language": "uk", "target_language": "en"},
                "model": "older-model",
            }
        )
    )
    backend = factory()
    backend.setOutputFolder(str(folder))
    backend.importHistory()
    pump(qapp, lambda: not backend.historyLoading)
    assert len(backend.historyEntries) == 1
    identifier = backend.historyEntries[0]["id"]
    backend.importHistory()
    pump(qapp, lambda: not backend.historyLoading)
    assert [entry["id"] for entry in backend.historyEntries] == [identifier]


def test_requeue_old_relative_report_never_uses_gui_working_directory(factory, qapp, tmp_path):
    project = tmp_path / "project"
    outputs = project / "results"
    outputs.mkdir(parents=True)
    source = project / "sample.txt"
    source.write_text("Original document")
    (tmp_path / "sample.txt").write_text("Unrelated document")
    report = outputs / "sample.uk.txt.forma.json"
    data = {"source": source.name, "output": "sample.uk.txt", "options": {}}
    backend = factory()
    backend.setOutputFolder(str(outputs))
    for verified in (False, True):
        if verified:
            data["source_sha256"] = file_digest(source)
        report.write_text(json.dumps(data))
        backend.importHistory()
        pump(qapp, lambda: not backend._threads)
        entry = backend.historyEntries[0]
        backend.requeueHistory(entry["id"])
        pump(qapp, lambda: not backend._threads)
        if not verified:
            assert not entry["source"] and not backend.documents
    assert backend.documents[0]["path"] == str(source)
    backend.removeDocument(backend.documents[0]["id"])
    source.write_text("Changed after import")
    backend.requeueHistory(entry["id"])
    pump(qapp, lambda: not backend._threads)
    assert not backend.documents and not FakeEngine.calls
    assert "змінився" in backend.message


def test_catalog_uses_unsaved_endpoint_without_reusing_key_or_saving_preferences(
    factory, qapp, monkeypatch, tmp_path
):
    backend = factory()
    backend._settings = backend._settings.with_overrides(api_key="old-provider-key")
    original = backend._settings
    preference_file = tmp_path / "appdata/preferences.json"
    before = preference_file.read_bytes() if preference_file.exists() else None
    calls = []

    def catalogue(settings):
        calls.append(settings)
        return ["available-model"]

    monkeypatch.setattr("forma.presentation.settings_workflow.list_models", catalogue)
    backend.refreshModels({"baseUrl": "http://another-provider/v1", "apiKey": ""})
    pump(qapp, lambda: not backend.modelsBusy)
    assert len(calls) == 1
    assert calls[0].base_url == "http://another-provider/v1" and not calls[0].api_key
    assert backend.modelChoices == ["available-model"]
    assert backend._settings == original
    assert (preference_file.read_bytes() if preference_file.exists() else None) == before


def test_stale_catalog_response_is_ignored_after_clear(factory, qapp, monkeypatch):
    backend = factory()
    started, release = threading.Event(), threading.Event()

    def catalogue(_):
        started.set()
        assert release.wait(4)
        return ["obsolete-model"]

    monkeypatch.setattr("forma.presentation.settings_workflow.list_models", catalogue)
    try:
        backend.refreshModels({})
        pump(qapp, started.is_set)
        backend.clearModels()
        release.set()
        pump(qapp, lambda: not backend.modelsBusy)
        assert backend.modelChoices == [] and backend.modelsMessage == ""
    finally:
        release.set()


def test_catalog_failure_keeps_manual_settings(factory, qapp, monkeypatch):
    backend = factory()
    original = backend._settings

    def unavailable(_):
        raise FormaError("Провайдер не підтримує список моделей; введіть назву вручну.")

    monkeypatch.setattr("forma.presentation.settings_workflow.list_models", unavailable)
    backend.refreshModels({"baseUrl": "http://another-provider/v1", "apiKey": "draft-key"})
    pump(qapp, lambda: not backend.modelsBusy)
    assert backend._settings == original
    assert "вручну" in backend.modelsMessage
    assert not backend.busy


def test_catalog_can_query_new_local_endpoint_without_available_vault(factory, qapp, monkeypatch):
    backend = factory()
    backend._settings = backend._settings.with_overrides(api_key="old-provider-key")
    calls = []

    def unavailable_vault(*args, **kwargs):
        raise CredentialError("Сховище недоступне")

    def catalogue(settings):
        calls.append(settings)
        return ["local-model"]

    monkeypatch.setattr("forma.presentation.settings_workflow.load_api_key", unavailable_vault)
    monkeypatch.setattr("forma.presentation.settings_workflow.list_models", catalogue)
    backend.refreshModels({"baseUrl": "http://localhost:11434/v1", "apiKey": ""})
    pump(qapp, lambda: not backend.modelsBusy)
    assert len(calls) == 1 and not calls[0].api_key
    assert backend.modelChoices == ["local-model"]


def test_catalog_can_query_corrected_endpoint_without_saving_it(factory, qapp, monkeypatch):
    backend = factory()
    backend._settings = backend._settings.with_overrides(base_url="invalid-old-endpoint")
    calls = []

    def catalogue(settings):
        calls.append(settings.base_url)
        return ["available-model"]

    monkeypatch.setattr("forma.presentation.settings_workflow.list_models", catalogue)
    backend.refreshModels({"baseUrl": "http://localhost:11434/v1"})
    pump(qapp, lambda: not backend.modelsBusy)
    assert calls == ["http://localhost:11434/v1"]
    assert backend._settings.base_url == "invalid-old-endpoint"
