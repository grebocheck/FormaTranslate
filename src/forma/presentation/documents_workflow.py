"""Document workflow implementation for the Qt Backend facade.

This class deliberately contains no Qt descriptors or QObject inheritance.
Backend owns the Qt metaobject and supplies the shared desktop session state.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from forma.core.formats import SUPPORTED_SUFFIXES, format_capabilities
from forma.core.models import (
    Cancelled,
    FormaError,
    Options,
)
from forma.documents.adapters import open_document, segment_plain_text
from forma.documents.pdf import inspect_pdf, needs_ocr
from forma.documents.review import actionable_count
from forma.localization.catalog import current_language
from forma.localization.catalog import translate_ui_message as tr
from forma.presentation.session_reconcile import restore_history_completions
from forma.providers.client import JobControl
from forma.settings.config import update_preferences
from forma.translation.engine import TranslationEngine
from forma.translation.handoff import AbbyyContinuation
from forma.translation.jobs import DocumentQueue, RunContext, run_documents


@dataclass
class DocumentInspection:
    path: str
    cancelled: Event = field(default_factory=Event)

    def check_cancel(self):
        if self.cancelled.is_set():
            raise Cancelled()


def _pdf_route(document):
    mode = document.get("pdfMode", "auto")
    return document.get("pdfRoute") if mode == "auto" else mode


class DocumentWorkflow:
    def documentModelPlan(self):
        """Describe configured stages, never infer billed calls from a model name."""
        run = self._run_context
        statuses = {"queued", "translating"} if run else {"loading", "ready", "error", "cancelled"}
        pending = [d for d in self._documents if d["status"] in statuses]
        selected = self._workspace_document() if not run and not pending else None
        if selected and selected["status"] == "done":
            return {
                "recorded": True,
                "model": selected.get("model", ""),
                # Older records may omit review metadata. An empty string means explicitly off.
                "reviewModel": selected.get("reviewModel"),
                "directPdf": selected.get("format") == "PDF"
                and Path(selected.get("output") or "").suffix.lower() == ".pdf",
            }
        settings = run.settings if run else self._settings
        direct = sum(d.get("format") == "PDF" and _pdf_route(d) == "direct" for d in pending)
        return {
            "recorded": False,
            "model": settings.model,
            "reviewModel": (settings.review_model or settings.model) if not run or run.options.review else "",
            "directPdf": bool(pending) and direct == len(pending),
            "mixedPdf": 0 < direct < len(pending),
        }

    def pendingPdf(self):
        statuses = {"queued", "translating"} if self._translation_active else {"ready", "error", "cancelled"}
        for document in self._documents:
            if document["format"] == "PDF" and document["status"] in statuses:
                return {"id": document["id"], "name": document["name"]}
        return {}

    def canMoveQueue(self, index, delta):
        return any(
            self._can_remove(self._documents[position])
            and self._documents[position]["status"] in {"ready", "loading", "queued"}
            for position in range(index + delta, len(self._documents) if delta > 0 else -1, delta)
        ) if delta in {-1, 1} and 0 <= index < len(self._documents) else False

    def setDocumentPdfMode(self, document_id, mode):
        if self.busy or self._review_editing or self._review_saving or mode not in {"auto", "ocr", "direct"}:
            return
        document = next((item for item in self._documents if item["id"] == document_id), None)
        if not document or document["format"] != "PDF":
            return
        document["pdfMode"] = mode
        self._persist_queue()
        self.changed.emit()

    def translationPreparing(self):
        active = [d for d in self._documents if d["status"] == "translating"]
        return bool(self._translation_active and active and not self._paused) and all(
            d.get("phase") in {"preparing", "waiting_ocr"} for d in active
        )

    def _workflow_details(self, document):
        if document.get("format") != "PDF":
            notes = document.get("scopeNotes", ())
            return {"scopeText": "\n".join(tr(note) for note in notes)} if notes else {}
        if document.get("status") == "loading":
            return {}
        if document.get("phase") == "waiting_ocr":
            text = "Збережіть DOCX в ABBYY та імпортуйте його. Переклад продовжиться автоматично."
            return {"workflowText": tr(text), "workflowKind": "manual"}
        route = _pdf_route(document)
        if route not in {"ocr", "direct"}:
            return {}
        if route == "ocr":
            text = "Скан PDF: під час перекладу програма підготує DOCX через OCR."
        elif document.get("pdfMode") == "direct" and document.get("pdfRoute") == "ocr":
            text = "Прямий PDF перекладає лише текстовий шар. Написи у зображеннях можуть залишитися без перекладу; для них виберіть OCR."
        else:
            text = "Текстовий PDF: прямий переклад зі збереженням верстки. Пам’ять абзаців застосовується до редагованих документів; глосарій зберігається."
        return {"workflowText": tr(text), "workflowKind": "info"}

    def documents(self):
        return [self._document_row(document) for document in self._documents]

    def _document_row(self, document):
        return {
            **self._display_document(document), **self._workflow_details(document),
            "capabilities": format_capabilities(document.get("format", "")),
            "pdfMode": document.get("pdfMode", "auto"),
            "canRemove": self._can_remove(document),
            "canMove": self._can_remove(document) and document["status"] in ("loading", "ready", "queued"),
        }

    def _selected_document(self):
        return next((d for d in self._documents if d["id"] == self._selected), None)

    def selectedDocument(self):
        document = self._workspace_document()
        return {**self._workspace_row(document), **self._workflow_details(document)} if document else {}

    def _segment_source(self):
        document = self._workspace_document()
        if not document:
            return None, (), None, current_language()
        result = document.get("result")
        if (self._review_view_id == document["id"] and self._review_context
                and (document.get("history") or self._review_context.get("previewMatches"))
                and self._review_request_key == self._current_review_key()):
            result = self._review_context.get("result")
        segments = result.segments if result else document.get("segments", ())
        return document, segments, result, current_language()

    @staticmethod
    def _same_segment_source(previous, source):
        # Worker results replace whole snapshots. Never compare segment lists by value.
        return (previous is not None and previous[0] is source[0] and previous[1] is source[1]
                and previous[2] is source[2] and previous[3] == source[3])

    def segments(self):
        source = self._segment_source()
        if self._same_segment_source(self._segments_cache, source):
            return self._segments_cache[4]
        _, segments, result, _ = source
        rows = [
            {
                "location": tr(s.location),
                "source": segment_plain_text(s),
                "translation": segment_plain_text(s, result.translations.get(s.id, "")) if result else "",
            }
            for s in segments
        ]
        self._segments_cache = (*source, rows)
        return rows

    def issues(self):
        document = self._selected_document()
        result = document.get("result") if document else None
        if (
            document and document.get("id") == self._review_document_id
            and self._review_context and self._review_context.get("result") is not None
        ):
            # Reuse the background-loaded current findings, including saved
            # reports. A binding read must never recheck an entire document.
            result = self._review_context["result"]
        if not result:
            return []
        segments = {s.id: s for s in result.segments}
        return [
            {
                "message": tr(i.message),
                "severity": i.severity,
                "code": i.code,
                "segmentId": i.segment_id,
                "location": tr(segments[i.segment_id].location) if i.segment_id in segments else "",
                "source": segment_plain_text(segments[i.segment_id]) if i.segment_id in segments else "",
                "translation": segment_plain_text(segments[i.segment_id], result.translations.get(i.segment_id, "")) if i.segment_id in segments else "",
            }
            for i in result.issues
        ]

    def selectDocument(self, document_id):
        self.selectWorkspaceDocument(document_id)

    def addFiles(self, urls):
        if not self.canAddDocuments:
            return
        for value in urls:
            url = QUrl(value)
            path = (
                Path(url.toLocalFile() if url.isLocalFile() else str(value)).expanduser().resolve()
            )
            if path.suffix.lower() not in SUPPORTED_SUFFIXES or not path.is_file():
                self._notice("Непідтримуваний формат документа. Виберіть файл зі списку підтримуваних форматів.", "error")
                continue
            if any(d["path"] == str(path) for d in self._documents):
                continue
            did = uuid.uuid4().hex
            self._documents.append(
                {
                    "id": did,
                    "path": str(path),
                    "name": path.name,
                    "format": path.suffix[1:].upper(),
                    "size": f"{path.stat().st_size / 1024:.0f} КБ",
                    "status": "loading",
                    "statusText": "Читаємо документ",
                    "progress": 0,
                    "startedAt": 0,
                    "elapsedSeconds": 0,
                    "segmentCount": 0,
                    "error": "",
                    "output": "",
                    "segments": [],
                    "report": "",
                    "diagnosticReport": "",
                    "tokens": "",
                    "warningCount": 0,
                }
            )
            if not self._selected:
                self.selectWorkspaceDocument(did)

            self._inspect_document(self._documents[-1])
        self._persist_queue()
        self.changed.emit()

    def _restore_queue(self):
        if self._closing:
            return
        for document in self._documents:
            if document["id"] in self._restored_ids and document["status"] == "loading":
                self._inspect_document(document)
        self._restored_ids.clear()
        self._persist_queue()
        if not self._review_document_id and self._selected:
            self._review_document_id = self._selected
        restore_history_completions(self)

    def _inspect_document(self, document):
        if self._closing or document.get("status") != "loading":
            return
        did, path = document["id"], document["path"]
        active = self._inspection_active.get(did)
        if not active or active.path != path or active.cancelled.is_set():
            if active:
                active.cancelled.set()
            self._inspection_pending[did] = path
        self._drain_inspections()

    def _drain_inspections(self):
        if self._closing:
            self._inspection_pending.clear()
            return
        limit = max(1, min(2, self._settings.parallel_documents))
        while len(self._inspection_active) < limit:
            candidate = next(
                ((did, path) for did, path in self._inspection_pending.items()
                 if did not in self._inspection_active),
                None,
            )
            if candidate is None:
                return
            did, path = candidate
            self._inspection_pending.pop(did)
            document = next((item for item in self._documents if item["id"] == did), None)
            if not document or document["path"] != path or document["status"] != "loading":
                continue
            self._start_inspection(did, path)

    def _start_inspection(self, did, source_path):
        path = Path(source_path)
        inspection = DocumentInspection(source_path)
        self._inspection_active[did] = inspection

        def inspect(emit):
            try:
                if path.suffix.lower() == ".pdf":
                    info = inspect_pdf(path, check_cancel=inspection.check_cancel)
                    emit(
                        "inspected",
                        {
                            "id": did, "segments": [], "count": len(info["pages"]), "pdf": True,
                            "pdfRoute": "ocr" if needs_ocr(info) else "direct",
                        },
                    )
                else:
                    source = open_document(path, check_cancel=inspection.check_cancel)
                    emit(
                        "inspected",
                        {
                            "id": did,
                            "segments": source.segments,
                            "count": len(source.segments),
                            "pdf": False,
                            "scopeNotes": list(dict.fromkeys(
                                issue.message for issue in getattr(source, "issues", ())
                                if issue.code in {
                                    "office_hidden_preserved", "xlsx_table_headers_preserved",
                                    "xlsx_formula_inputs_preserved",
                                }
                            )),
                        },
                    )
            except Exception as exc:
                if inspection.cancelled.is_set():
                    return
                emit(
                    "file_error",
                    {
                        "id": did,
                        "error": str(exc)
                        if isinstance(exc, FormaError)
                        else "Не вдалося прочитати документ. Перевірте, чи файл існує.",
                    },
                )

        def receive(kind, payload):
            document = next((item for item in self._documents if item["id"] == did), None)
            if (
                inspection.cancelled.is_set() or self._closing or not document
                or document["path"] != source_path or document["status"] != "loading"
            ):
                return
            self._handle_event(kind, payload)

        def finish():
            self._inspection_active.pop(did, None)
            self._drain_inspections()

        self._launch(inspect, handler=receive, done=finish)

    def _can_remove(self, document):
        if self._closing or (self._busy and not self._translation_active):
            return False
        if document["status"] == "translating":
            return False
        if document["status"] == "queued" and self._queue:
            return self._queue.contains(document["id"])
        return True

    def removeDocument(self, document_id):
        if self._review_editing or self._review_saving:
            return
        document = next((d for d in self._documents if d["id"] == document_id), None)
        if not document or not self._can_remove(document):
            return
        if document["status"] == "queued" and self._queue and not self._queue.remove(document_id):
            return  # The scheduler has already claimed this file.
        self._inspection_pending.pop(document_id, None)
        if inspection := self._inspection_active.get(document_id):
            inspection.cancelled.set()
        self._documents.remove(document)
        if self._selected == document_id or self._review_document_id == document_id:
            self._select_workspace_neighbor()
        self._persist_queue()
        self.changed.emit()

    def moveDocument(self, document_id, delta):
        movable = [
            d
            for d in self._documents
            if self._can_remove(d) and d["status"] in ("ready", "loading", "queued")
        ]
        current = next((i for i, d in enumerate(movable) if d["id"] == document_id), -1)
        target = current + (1 if delta > 0 else -1)
        if current < 0 or not 0 <= target < len(movable):
            return
        a, b = self._documents.index(movable[current]), self._documents.index(movable[target])
        self._documents[a], self._documents[b] = self._documents[b], self._documents[a]
        if self._queue:
            self._queue.reorder([d["id"] for d in self._documents])
        positions = {document["id"]: index for index, document in enumerate(self._documents)}
        self._inspection_pending = dict(sorted(
            self._inspection_pending.items(), key=lambda item: positions.get(item[0], len(positions)),
        ))
        self._persist_queue()
        self.changed.emit()

    def clearCompleted(self):
        for document in self._documents[:]:
            if document["status"] == "done":
                self.removeDocument(document["id"])

    def setOutputFolder(self, url):
        value = QUrl(url)
        self._folder = value.toLocalFile() if value.isLocalFile() else url
        try:
            update_preferences({"output_folder": self._folder})
        except OSError:
            self._notice(
                "Папку вибрано для цієї сесії; не вдалося зберегти її в налаштуваннях.", "warning"
            )
        self.changed.emit()

    def start(self, source_language, target_language, domain, review, auto_glossary):
        if self.busy or self._review_editing or self._review_saving:
            return
        # An unfinished inspection would join the run after the user confirmed
        # a smaller batch. Only files added during a run should join it later.
        if self.loadingDocumentCount:
            self._notice("Додайте документи або дочекайтеся завершення їх читання.")
            return
        if self._memory_project and (
            source_language != self._memory_project.source_language
            or target_language != self._memory_project.target_language
        ):
            self._notice("Мови перекладу мають відповідати вибраному проєкту пам’яті.", "error")
            return
        try:
            self._settings.validate()
        except FormaError as exc:
            self._notice(str(exc), "error")
            return
        pending = [d for d in self._documents if d["status"] in ("ready", "error", "cancelled")]
        if not pending and self._documents and all(d["status"] == "done" for d in self._documents):
            pending = list(self._documents)
        if not pending:
            self._notice("Додайте документи або дочекайтеся завершення їх читання.")
            return
        options = Options(
            source_language,
            target_language,
            domain,
            review,
            auto_glossary,
            dict(self._glossary),
            instructions=self._settings.translation_instructions,
            memory_project_id=self._settings.memory_project_id,
            uniform_repeats=self.uniformRepeats,
        )
        self._start_documents(pending, options)

    def _start_documents(self, pending, options, *, settings=None, recovery_checkpoint=""):
        settings = settings or self._settings
        self._busy, self._paused, self._translation_active = True, False, True
        self._control = JobControl(max_parallel_requests=settings.max_parallel_requests)
        self._run_options = options
        self._run_context = RunContext.capture(options, settings, self._folder)
        self._run_options = self._run_context.options
        for document in pending:
            diagnostic = document.get("diagnosticReport", "") if recovery_checkpoint else ""
            self._prepare_run(document)
            if recovery_checkpoint:
                document["recoveryCheckpoint"] = recovery_checkpoint
                document["diagnosticReport"] = diagnostic
        # A recovery checkpoint and its captured options belong to one document.
        # Earlier inspections can still finish while the recovery worker is running.
        self._queue = DocumentQueue(pending, allow_additions=not recovery_checkpoint)
        queue = self._queue
        self._persist_queue()
        self._reload_review()
        context = self._run_context
        settings, control, folder = context.settings, self._control, context.folder
        self._pdf_continuation = AbbyyContinuation(settings, folder, control)
        continuation = self._pdf_continuation
        self._message = ""

        def run(emit):
            run_documents(
                queue, folder, options, settings, control, emit, engine_factory=TranslationEngine,
                pdf_handoff=continuation,
                run_context=context,
            )

        self._launch(run, done=self._finished)
        self.changed.emit()

    def _finished(self):
        self._busy, self._paused, self._translation_active = False, False, False
        self._queue = None
        self._run_context = None
        self._pdf_continuation = None
        if self._abbyy_handoff.get("continueTranslation"):
            self._abbyy_handoff = {}
        self.changed.emit()

    def _prepare_run(self, document):
        options = self._run_options
        settings = self._run_context.settings if self._run_context else self._settings
        document.pop("result", None)
        document.pop("recoveryCheckpoint", None)
        document.update(
            runId=uuid.uuid4().hex,
            sourceLanguage=options.source_language,
            targetLanguage=options.target_language,
            model=settings.model,
            reviewModel=(settings.review_model or settings.model)
            if options.review
            else "",
            status="queued",
            phase="",
            statusText="У черзі",
            startedAt=0,
            elapsedSeconds=0,
            progress=0,
            output="",
            report="",
            diagnosticReport="",
            tokens="",
            warningCount=0,
            error="",
            memorySegments=0,
            repeatedSegments=0,
            adaptedSegments=0,
        )

    def togglePause(self):
        if self._control and self._busy and self._translation_active and not self.translationPreparing:
            self._paused = not self._paused
            if self._paused:
                self._control.paused.set()
                self._notice("Пауза діє після поточного запиту; для PDF — перед наступним файлом.")
            else:
                self._control.paused.clear()
                self._message = ""
            self.changed.emit()

    def cancel(self):
        if self._control:
            self._control.cancelled.set()
            self._control.paused.clear()
            self._notice(
                "Зупиняємо розпізнавання PDF…"
                if self._scan_active or self.translationPreparing
                else "Зупиняємо після поточного API-запиту. Перевірені фрагменти залишаться для продовження."
            )

    def openPath(self, path):
        if path:
            target = Path(path).expanduser().resolve()
            if not target.exists():
                self._notice("Файл або папку переміщено чи видалено.", "warning")
            elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
                self._notice("Операційна система не змогла відкрити файл або папку.", "warning")

    def openSelectedReport(self):
        doc = self._selected_document()
        if doc and doc.get("report"):
            self.openPath(str(Path(doc["report"]).with_suffix(".html")))

    def openFailureReport(self):
        document = self._selected_document()
        value = document.get("diagnosticReport") if document else ""
        if not isinstance(value, str) or not value:
            return
        try:
            path = Path(value).expanduser().resolve()
            if path.suffix.lower() != ".html" or not path.is_file():
                raise OSError
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise OSError
        except (OSError, ValueError):
            self._notice(
                "Не вдалося відкрити звіт помилок. Повторіть переклад, щоб створити новий звіт.",
                "warning",
            )

    def requestClose(self):
        if self._review_editing:
            if self._review_saving or self.applyReviewEdit():
                self._close_after_review = True
            else:
                self._review_edit_error += " Застосуйте або скасуйте правку перед закриттям."
                self.reviewEditChanged.emit()
            return False
        self._persist_queue()
        self._inspection_pending.clear()
        for inspection in self._inspection_active.values():
            inspection.cancelled.set()
        self._local_setup.cancel.set()
        self._preview.close()
        if not self._threads:
            return True
        self._closing = True
        self._quick.cancel()
        self._glossary_editor.cancel()
        self.cancel()
        self._notice("Завершуємо поточну операцію перед закриттям…")
        return False

    def _flush_progress(self):
        self._progress_timer.stop()
        for doc in self._documents:
            if doc["id"] in self._progress_rows:
                self._document_model.update_row(self._document_row(doc))
                self._workspace_document_model.update_row(self._workspace_row(doc))
        self._progress_rows.clear()
        self._skip_document_sync = True
        self.changed.emit()

    def _handle_event(self, kind, payload):
        if kind == "ocr_handoff":
            if not self._pdf_continuation or not self._pdf_continuation.context(payload["promptId"]):
                return
            self._abbyy_handoff = payload
            doc = next((d for d in self._documents if d["id"] == payload["sourceId"]), None)
            if doc:
                doc.update(phase="waiting_ocr", status="translating", statusText="Очікуємо DOCX з ABBYY")
        elif kind == "ocr_handoff_closed":
            if self._abbyy_handoff.get("promptId") == payload["promptId"]:
                self._abbyy_handoff = {}
        elif kind == "error":
            for document in self._documents:
                if document["status"] in ("queued", "translating"):
                    document.update(status="error", statusText="Потрібна увага", error=payload)
                    self._record_history(document)
            self._api_status = "Дія не завершена"
            self._notice(payload, "error")
        elif kind == "api_ok":
            self._api_status = payload
            self._notice(payload, "success")
        else:
            doc = next((d for d in self._documents if d["id"] == payload.get("id")), None)
            if not doc:
                return
            if kind == "inspected":
                if doc["status"] != "loading":
                    return
                empty = not payload["pdf"] and not payload["count"]
                doc.update(
                    scopeNotes=payload.get("scopeNotes", []),
                    segments=payload["segments"],
                    segmentCount=payload["count"],
                    status="empty" if empty else "ready",
                    pdfRoute=payload.get("pdfRoute", ""),
                    error="",
                    statusText="Немає тексту для перекладу" if empty else (
                        f"{payload['count']} стор. · готовий"
                        if payload["pdf"]
                        else f"{payload['count']} фрагментів · готовий"
                    ),
                )
                if (
                    not empty
                    and self._translation_active
                    and self._queue
                    and self._queue.allow_additions
                    and not self._control.cancelled.is_set()
                ):
                    self._prepare_run(doc)
                    if not self._queue.add(doc):
                        doc.update(
                            status="ready", statusText="Готовий до наступного запуску", runId=""
                        )
                if not self._review_document_id and self._selected == doc["id"]:
                    self._review_document_id = doc["id"]
            elif kind == "queued":
                # _start_documents already persisted the entire initial queue.
                if doc["status"] == "queued":
                    return
                doc.update(
                    status="queued",
                    phase="",
                    statusText="У черзі",
                    progress=0,
                    error="",
                    startedAt=0,
                    elapsedSeconds=0,
                )
            elif kind == "progress":
                phase = payload.get("phase", "translating")
                if doc.get("phase") == "waiting_ocr" and phase == "preparing":
                    phase = "waiting_ocr"
                transition = doc["status"] != "translating" or doc.get("phase") != phase
                if not transition and doc.get("progress") == payload["percent"] and doc.get("statusText") == payload["text"]:
                    return
                if not doc.get("startedAt"):
                    doc["startedAt"] = int(time.time() * 1000)
                    self._persist_queue()
                doc.update(
                    progress=payload["percent"],
                    statusText=payload["text"],
                    status="translating",
                    phase=phase,
                    error="",
                )
                # Keep state current, but present only the latest update per row
                # in a burst. Phase changes also control Pause, so show them now.
                self._progress_rows.add(doc["id"])
                if transition:
                    self._flush_progress()
                elif not self._progress_timer.isActive():
                    self._progress_timer.start()
                return
            elif kind in ("file_error", "cancelled"):
                if doc.get("startedAt"):
                    doc["elapsedSeconds"] = max(0, int(time.time() - doc["startedAt"] / 1000))
                doc.update(
                    status="cancelled" if kind == "cancelled" else "error",
                    phase="",
                    statusText="Зупинено" if kind == "cancelled" else "Потрібна увага",
                    error=payload["error"],
                    diagnosticReport=payload.get("diagnosticReport") or (
                        doc.get("diagnosticReport", "") if doc.get("recoveryCheckpoint") else ""
                    )
                    if kind == "file_error"
                    else "",
                )
                self._notice(payload["error"], "error" if kind == "file_error" else "info")
                self._record_history(doc)
                # The user can open Review while the worker is still running.
                # Its report key changes when a diagnostic arrives or is cleared.
                if self._workspace_mode == "review" and self._selected == doc["id"]:
                    self.activateReview()
            elif kind == "result":
                result = payload["result"]
                doc.pop("recoveryCheckpoint", None)
                warnings = actionable_count(result.issues)
                doc.update(
                    result=result,
                    segments=result.segments,
                    status="done",
                    phase="",
                    progress=100,
                    statusText="Готово · перегляньте зауваження" if warnings else "Готово",
                    output=str(result.output),
                    report=str(result.report),
                    diagnosticReport="",
                    tokens=f"{result.input_tokens + result.output_tokens:,}"
                    if result.engine != "babeldoc"
                    else "—",
                    warningCount=warnings,
                    elapsedSeconds=int(result.elapsed_seconds),
                    memorySegments=getattr(result, "memory_segments", 0),
                    repeatedSegments=getattr(result, "repeated_segments", 0),
                    adaptedSegments=getattr(result, "adapted_segments", 0),
                )
                self._record_history(doc)
                if self._review_document_id == doc["id"]:
                    self._reload_review()
        self._persist_queue()
        self.changed.emit()
