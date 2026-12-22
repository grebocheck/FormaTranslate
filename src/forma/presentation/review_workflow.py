"""Review workflow implementation for the Qt Backend facade.

This class deliberately contains no Qt descriptors or QObject inheritance.
Backend owns the Qt metaobject and supplies the shared desktop session state.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

from forma.core.formats import EDITABLE_SUFFIXES, PREVIEW_SUFFIXES
from forma.core.models import (
    FormaError,
    Options,
)
from forma.documents.editor import edit_translation_markup, export_reviewed_copy
from forma.documents.review import (
    actionable_count,
    build_review,
    load_report,
    parse_report_data,
    read_report_data,
    refresh_segment_checks,
    revise_review,
)
from forma.localization.catalog import translate_ui_message as tr
from forma.persistence.library import source_matches
from forma.persistence.review_store import ReviewStore
from forma.presentation.file_availability import inspect_files
from forma.translation.engine import blocking_issues
from forma.translation.recovery import load_failure_report
from forma.translation.references import plan_reference_alignment, reference_label_choice


def _report_signature(path):
    """Worker-only hint; fingerprints still govern every approval and export."""
    try:
        stat = Path(path).stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except (OSError, ValueError):
        return None


def _needs_text_preview(document):
    return bool(
        document and document.get("status") == "done" and document.get("report")
        and not document.get("result") and not document.get("history")
        and Path(document["path"]).suffix.lower() not in PREVIEW_SUFFIXES
    )


def _matches_preview(document, data):
    """Read only paths from the restored queue, never paths supplied in a report."""
    try:
        for role, field in (("source", "path"), ("output", "output")):
            path = Path(document[field])
            if (not isinstance(data.get(role), str) or Path(data[role]) != path
                    or not source_matches(path, data.get(role + "_sha256", ""))):
                return False
    except (OSError, ValueError, KeyError):
        return False
    return True


def _recovery_readonly_reason(metadata):
    if metadata.get("retired_extraction"):
        return "Цей звіт доступний лише для перегляду. Запустіть новий переклад, щоб застосувати виправлену обробку прихованого тексту."
    return "Цей звіт не підтримує ручне продовження. Повторіть переклад: готові фрагменти буде використано повторно."


class ReviewWorkflow:
    def _restore_selected_preview(self):
        if (_needs_text_preview(self._review_document())
                and self._review_request_key != self._current_review_key()):
            self._reload_review()

    def _review_source(self, document):
        context = self._review_context
        result = context.get("result") if context else document.get("result")
        if result and (getattr(result, "preparation", None) or (context or {}).get("recovery")):
            return str(result.source)
        return document.get("path", "")

    def _review_document(self):
        return self._workspace_document(self._review_document_id)

    def reviewDocuments(self):
        return [{"id": row["id"], "name": row["name"], "status": row["status"]}
                for row in self.workspaceDocuments]

    def reviewDocument(self):
        document = self._review_document()
        if not document:
            return {}
        source = self._review_source(document)
        recovery = bool(self._review_context and self._review_context.get("recovery"))
        legacy_recovery = recovery and not self._review_context["recovery"].get("can_resume")
        return {
            **self._display_document(document),
            "path": source,
            "format": Path(source).suffix[1:].upper() if source else document.get("format", ""),
            "outputExists": self._file_status.is_file(document.get("output")),
            "reportExists": bool(document.get("report"))
            and self._file_status.is_file(Path(document["report"]).with_suffix(".html"))
            or recovery and self._file_status.is_file(document.get("diagnosticReport")),
            "recovery": recovery,
            "canResume": recovery and self._can_resume_recovery(),
            "recoveryReason": tr(
                _recovery_readonly_reason(self._review_context["recovery"])
            ) if legacy_recovery else "",
        }

    def reviewEntries(self):
        return [self._display_entry(entry) for entry in self._review_entries]

    def reviewSummary(self):
        return {**self._review_summary, "error": tr(self._review_summary.get("error", ""))}

    def selectedReviewEntry(self):
        entry = next(
            (entry for entry in self._review_entries if entry["id"] == self._review_selected), {}
        )
        if not entry:
            return {}
        document = self._review_document() or {}
        source = self._review_source(document)
        persisted = bool(self._review_context and self._review_context.get("reportFingerprint"))
        recovery = bool(self._review_context and self._review_context.get("recovery"))
        reason = ""
        if entry["kind"] != "segment":
            reason = "Це примітка до документа. Її можна позначити як переглянуту."
        elif Path(source).suffix.lower() not in EDITABLE_SUFFIXES:
            reason = "Редагування тексту PDF зі збереженням верстки поки недоступне."
        elif not persisted:
            reason = "Для збереження правок потрібен доступний звіт Forma."
        elif recovery and not self._review_context["recovery"].get("can_resume"):
            reason = _recovery_readonly_reason(self._review_context["recovery"])
        elif not source or not self._file_status.is_file(source):
            reason = "Оригінальний файл недоступний. Він потрібен для збереження форматування."
        elif not recovery and (not document.get("output") or not self._file_status.is_file(document["output"])):
            reason = "Файл перекладу переміщено або видалено."
        reference_label = reference_label_choice(entry["id"], entry.get("source", ""), entry.get("translation", ""))
        return {
            **self._display_entry(entry),
            "canAccept": persisted and not recovery and entry["severity"] != "error" and not self._review_saving,
            "canEdit": not reason and not self._review_saving,
            "editReason": tr(reason),
            "referenceLabel": reference_label,
            "canAlignReferences": bool(reference_label) and not reason and not recovery and not self._review_saving,
        }

    def beginReviewEdit(self):
        entry = self.selectedReviewEntry
        if self._review_editing or not entry.get("canEdit"):
            return
        self._review_editing = True
        self._review_draft_text = entry["translation"]
        self._review_edit_error = self._review_action_error = ""
        self.reviewEditChanged.emit()

    def updateReviewDraft(self, text):
        if self._review_editing:
            self._review_draft_text = text
            self._review_edit_error = ""
            self.reviewEditChanged.emit()

    def cancelReviewEdit(self):
        if self._review_saving:
            return
        self._review_editing = False
        self._review_draft_text = self._review_edit_error = ""
        self.reviewEditChanged.emit()
        if self._review_refilter:
            self._review_refilter = False
            self._filter_review(nearest=True)

    @staticmethod
    def _write_review_state(context, accepted, edits):
        if not context or not context.get("reportFingerprint") or not context.get("stateFingerprint"):
            raise FormaError("Не вдалося зберегти перевірку: звіт недоступний або змінений.")
        return ReviewStore().save(
            context["report"], accepted, edits,
            expected_fingerprint=context["reportFingerprint"],
            expected_state_fingerprint=context["stateFingerprint"],
        )

    def _save_review_state(self, accepted, edits):
        context = self._review_context
        context["stateFingerprint"] = self._write_review_state(context, accepted, edits)
        self._review_accepted, self._review_edits = accepted, edits

    def _rebuild_review(self):
        context = self._review_context
        context["checked"], payload = revise_review(
            context["result"], context["options"], context["checked"],
            self._review_edits, self._review_accepted,
        )
        self._review_all_entries, self._review_summary = payload["entries"], payload["summary"]
        self._sync_review_counts()
        self._filter_review(nearest=True)

    def _sync_review_counts(self):
        document, context = self._review_document(), self._review_context
        if not document or not context:
            return
        if context.get("recovery"):
            return
        # History describes the saved file. Unexported text drafts do not remove
        # its findings; acknowledgements apply only to exactly matching content.
        count = sum(
            amount for key, fingerprint, amount in context["originalWarnings"]
            if not fingerprint or self._review_accepted.get(key) != fingerprint
        )
        before = document.get("warningCount"), document.get("statusText")
        document["warningCount"] = count
        if any(d is document for d in self._documents):
            if document["status"] == "done":
                document["statusText"] = "Готово · перегляньте зауваження" if count else "Готово"
            if before != (count, document.get("statusText")):
                self._persist_queue()
        report = str(context["report"]) if context.get("report") else ""
        for entry in self._history:
            if report and entry.get("report") == report and entry.get("warningCount") != count:
                entry["warningCount"] = count
                self._history_cache = None
                if self._library:
                    try:
                        self._library.add_history(entry)
                    except FormaError as exc:
                        self._notice(str(exc), "error")

    def applyReviewEdit(self):
        """Validate the selected draft immediately, then queue its durable save."""
        if not self._review_editing or not self._review_context or self._review_saving or self._closing:
            return False
        try:
            context, entry_id = self._review_context, self._review_selected
            result, options = context["result"], context["options"]
            segment = next(s for s in result.segments if s.id == entry_id)
            current = (
                segment.source if context.get("recovery")
                else self._review_edits.get(entry_id, result.translations.get(entry_id, ""))
            )
            revised = edit_translation_markup(current, self._review_draft_text, segment=segment)
            errors = blocking_issues(segment, revised, options)
            if errors:
                raise FormaError(
                    "Правку не збережено: " + " ".join(issue.message for issue in errors)
                )
            if not self._review_draft_text.strip() and segment.plain.strip():
                raise FormaError("Переклад фрагмента не може бути порожнім.")
            edits, accepted = dict(self._review_edits), dict(self._review_accepted)
            if revised == result.translations.get(entry_id, ""):
                edits.pop(entry_id, None)
            else:
                edits[entry_id] = revised
            accepted.pop(entry_id, None)
        except (FormaError, StopIteration) as exc:
            self._review_edit_error = (
                str(exc) or "Фрагмент більше недоступний. Відкрийте документ знову."
            )
            self.reviewEditChanged.emit()
            return False
        generation, draft = self._review_generation, self._review_draft_text
        snapshot = dict(context)
        self._review_saving = True
        self._review_edit_error = ""
        completed = []

        def save(emit):
            checked, payload = revise_review(result, options, snapshot["checked"], edits, accepted)
            token = self._write_review_state(snapshot, accepted, edits)
            completed.append((token, checked, payload))

        def current():
            return (generation == self._review_generation and context is self._review_context
                    and entry_id == self._review_selected)

        def receive(kind, message):
            if kind == "error" and current():
                self._review_edit_error = message

        def finish():
            self._review_saving = False
            close, self._close_after_review = self._close_after_review, False
            if completed and current():
                token, checked, payload = completed.pop()
                context.update(stateFingerprint=token, checked=checked)
                self._review_accepted, self._review_edits = accepted, edits
                self._review_action_error = ""
                self._review_all_entries, self._review_summary = payload["entries"], payload["summary"]
                self._sync_review_counts()
                if self._review_draft_text == draft:
                    self._review_editing = False
                    self._review_draft_text = ""
                    self._review_refilter = False
                    self._filter_review(nearest=True)
                else:
                    # A queued text change can arrive from the editor after Save.
                    # Keep the newer draft attached until the next save or cancel.
                    self._review_refilter = True
                    self.changed.emit()
            self.reviewEditChanged.emit()
            if close and not self._review_editing and self.requestClose():
                self.closedReady.emit()

        self._launch(save, handler=receive, done=finish)
        self.reviewEditChanged.emit()
        return True

    def discardReviewEdit(self):
        entry_id = self._review_selected
        if self._review_editing or self._review_saving or entry_id not in self._review_edits:
            return
        edits, accepted = dict(self._review_edits), dict(self._review_accepted)
        edits.pop(entry_id, None)
        accepted.pop(entry_id, None)
        self._change_review_state(accepted, edits)

    def alignReviewReferences(self):
        """Persist one atomic manual label map; exporting remains a separate action."""
        if self._review_editing or not self.selectedReviewEntry.get("canAlignReferences"):
            return False
        try:
            context = self._review_context
            result, options = context["result"], context["options"]
            current = {**result.translations, **self._review_edits}
            planned = plan_reference_alignment(result.segments, current, self._review_selected)
            if not planned:
                self._review_action_error = ""
                self.reviewEditChanged.emit()
                return True
            segments = {segment.id: segment for segment in result.segments}
            edits, accepted = dict(self._review_edits), dict(self._review_accepted)
            for segment_id, text in planned.items():
                revised = edit_translation_markup(current[segment_id], text, segment=segments[segment_id])
                errors = blocking_issues(segments[segment_id], revised, options)
                if errors:
                    raise FormaError("Правку не збережено: " + " ".join(issue.message for issue in errors))
                if revised == result.translations.get(segment_id, ""):
                    edits.pop(segment_id, None)
                else:
                    edits[segment_id] = revised
                accepted.pop(segment_id, None)
            self._save_review_state(accepted, edits)
            self._review_action_error = ""
            self._rebuild_review()
            self.reviewEditChanged.emit()
            return True
        except FormaError as exc:
            self._review_action_error = str(exc)
            self.reviewEditChanged.emit()
            return False

    def _change_review_state(self, accepted, edits):
        try:
            self._save_review_state(accepted, edits)
            self._review_action_error = ""
            self._rebuild_review()
        except FormaError as exc:
            self._review_action_error = str(exc)
        self.reviewEditChanged.emit()

    def confirmReviewEntry(self):
        entry = self.selectedReviewEntry
        if self._review_editing or not entry.get("canAccept"):
            return
        accepted = {**self._review_accepted, entry["id"]: entry["fingerprint"]}
        self._change_review_state(accepted, dict(self._review_edits))

    def reopenReviewEntry(self):
        entry = self.selectedReviewEntry
        if self._review_editing or self._review_saving or not entry.get("accepted"):
            return
        accepted = dict(self._review_accepted)
        accepted.pop(entry["id"], None)
        self._change_review_state(accepted, dict(self._review_edits))

    def exportReviewEdits(self):
        if self._review_context and self._review_context.get("recovery"):
            self._resume_recovery()
            return
        if (
            self._review_editing
            or self._review_saving
            or not self._review_edits
            or not self._review_context
        ):
            return
        document = dict(self._review_document() or {})
        document["path"] = self._review_source(document)
        context = self._review_context
        if (
            not context.get("reportFingerprint")
            or not document.get("path")
            or not document.get("output")
        ):
            return
        self._review_saving = True
        self._review_action_error = ""
        edits, accepted = dict(self._review_edits), dict(self._review_accepted)
        options = context["options"]

        def export(emit):
            result = export_reviewed_copy(
                Path(document["path"]),
                Path(document["output"]),
                context["report"],
                edits,
                expected_report_fingerprint=context["reportFingerprint"],
            )
            emit("review_export", result)

        def receive(kind, payload):
            if kind != "review_export":
                self._review_action_error = payload
                self.reviewEditChanged.emit()
                return
            result = payload
            problems = []
            try:
                fresh = build_review(result, options)
                transferred = {
                    entry["id"]: entry["fingerprint"]
                    for entry in fresh["entries"]
                    if accepted.get(entry["id"]) == entry["fingerprint"]
                    and entry["severity"] != "error"
                }
                state = ReviewStore().load(result.report)
                ReviewStore().save(
                    result.report, transferred, {},
                    expected_fingerprint=state["reportFingerprint"],
                    expected_state_fingerprint=state["stateFingerprint"],
                )
                # Applied corrections now live in the new copy. Keep acknowledgements
                # of unchanged entries on the original; never approve changed old text.
                remaining = {
                    entry_id: fingerprint
                    for entry_id, fingerprint in accepted.items()
                    if entry_id not in edits
                }
                context["stateFingerprint"] = ReviewStore().save(
                    context["report"],
                    remaining,
                    {},
                    expected_fingerprint=context["reportFingerprint"],
                    expected_state_fingerprint=context["stateFingerprint"],
                )
            except FormaError as exc:
                problems.append(str(exc))
            entry = {
                "id": uuid.uuid4().hex,
                "name": result.output.name,
                "format": result.output.suffix[1:].upper(),
                "source": str(result.source),
                "output": str(result.output),
                "report": str(result.report),
                "sourceLanguage": options.source_language,
                "targetLanguage": options.target_language,
                "model": document.get("model", ""),
                "reviewModel": document.get("reviewModel", ""),
                "status": "done",
                "finishedAt": int(time.time() * 1000),
                "elapsedSeconds": result.elapsed_seconds,
                "inputTokens": 0,
                "outputTokens": 0,
                "warningCount": actionable_count(result.issues),
                "error": "",
            }
            try:
                if self._library:
                    self._library.add_history(entry)
                    self._history = self._library.list_history()
                else:
                    problems.append("Історія недоступна.")
            except FormaError as exc:
                problems.append(str(exc))
            self._review_saving = False
            opened = self._open_workspace_history(entry)
            self.selectWorkspaceDocument(opened["id"])
            if problems:
                self._notice(
                    "Копію збережено: " + str(result.output) + ". " + " ".join(problems), "warning"
                )

        def finish():
            self._review_saving = False
            self.reviewEditChanged.emit()
            self.changed.emit()

        self._launch(export, handler=receive, done=finish)
        self.reviewEditChanged.emit()
        self.changed.emit()

    def setReviewFilter(self, value):
        if not self._review_editing and not self._review_saving and value in ("issues", "all"):
            self._review_filter = value
            self._filter_review()
            self._persist_workspace()

    def setReviewSearch(self, value):
        if self._review_editing or self._review_saving:
            return
        self._review_search = value[:500]
        self._filter_review()

    def _filter_review(self, *, nearest=False):
        previous_index = self._review_positions.get(self._review_selected, 0) if nearest else 0
        query = self._review_search.casefold().strip()
        self._review_entries = [
            entry
            for entry in self._review_all_entries
            if (
                self._review_filter == "all"
                or (entry["issueCount"] > 0 and not entry.get("accepted"))
            )
            and (
                not query
                or query
                in " ".join(
                    (
                        entry["source"],
                        entry["translation"],
                        tr(entry["location"]),
                        *(tr(m) for m in entry["messages"]),
                    )
                ).casefold()
            )
        ]
        # Qt bindings can read the new selection before the list model syncs.
        self._review_positions = {row["id"]: index for index, row in enumerate(self._review_entries)}
        if self._review_selected not in self._review_positions:
            self._review_selected = (
                self._review_entries[min(previous_index, len(self._review_entries) - 1)]["id"]
                if self._review_entries else ""
            )
            if self._review_filter == "all" and not nearest:
                self._review_selected = next(
                    (entry["id"] for entry in self._review_entries if entry["kind"] == "segment"),
                    self._review_selected,
                )
        # Typing updates the in-memory snapshot; switching views/documents or
        # closing flushes it without a disk fsync for every character.
        self._remember_review_navigation()
        self.changed.emit()

    def selectReviewEntry(self, entry_id):
        if self._review_editing or self._review_saving:
            return
        if entry_id in self._review_positions:
            self._review_selected = entry_id
            self._persist_workspace()
            self.changed.emit()

    def stepReviewEntry(self, delta):
        index = self._review_positions.get(self._review_selected, -1)
        target = index + (1 if delta > 0 else -1)
        if 0 <= target < len(self._review_entries):
            self.selectReviewEntry(self._review_entries[target]["id"])

    def selectReviewDocument(self, document_id):
        if self._review_editing or self._review_saving or not self._workspace_document(document_id):
            return
        self._review_enabled = True
        self.selectWorkspaceDocument(document_id)
        self.activateReview()

    def _current_review_key(self):
        document = self._review_document()
        return (self._review_document_id, document.get("report", ""), document.get("diagnosticReport", ""),
                id(document["result"]) if document.get("result") else None) if document else None

    def activateReview(self):
        if self._review_editing or self._review_saving:
            return
        self._review_enabled = True
        # The selected workspace item remains authoritative, including pending files.
        # Returning to this view must not reset navigation or restart an active read.
        if self._review_document_id != self._selected:
            self._review_document_id = self._selected
        if self._review_request_key != self._current_review_key():
            self._reload_review()
        elif self._review_context is None and not self._review_summary.get("loading"):
            document = self._review_document() or {}
            if document.get("report") or document.get("diagnosticReport") or document.get("result"):
                self._reload_review()
        elif self._review_context is not None:
            self._probe_review_report()

    def _probe_review_report(self):
        context = self._review_context
        if self._closing or self._review_editing or self._review_saving or not context or not context.get("report"):
            return
        if self._review_probe_running:
            self._review_probe_pending = True
            return
        self._review_probe_running = True
        generation, document_id = self._review_generation, self._review_document_id
        report = context["report"]

        def read(emit):
            emit("review_signature", _report_signature(report))

        def receive(kind, signature):
            if (kind != "review_signature" or self._closing or self._review_editing or self._review_saving
                    or generation != self._review_generation or document_id != self._review_document_id
                    or context is not self._review_context):
                return
            if signature != context.get("reportSignature"):
                self._reload_review()

        def finish():
            self._review_probe_running = False
            pending, self._review_probe_pending = self._review_probe_pending, False
            if pending and not self._closing:
                self._probe_review_report()

        self._launch(read, handler=receive, done=finish)

    def _reload_review(self):
        if self._review_editing or self._review_saving:
            return
        self._remember_review_navigation()
        self._restore_review_navigation()
        self._review_view_id = self._review_document_id
        self._review_request_key = self._current_review_key()
        self._review_generation += 1
        generation = self._review_generation
        self._review_all_entries, self._review_entries, self._review_selected = [], [], ""
        self._review_positions = {}
        self._review_summary = self._empty_review_summary()
        self._review_context = None
        self._review_accepted, self._review_edits = {}, {}
        self._review_action_error = ""
        self.reviewEditChanged.emit()
        self._review_pending = False
        document = self._review_document()
        preview = _needs_text_preview(document)
        if not document or self._closing or not (self._review_enabled or preview):
            self.changed.emit()
            return
        document = dict(document)
        result, report = document.get("result"), document.get("report", "")
        recovery = not result and not report and bool(document.get("diagnosticReport"))
        if recovery:
            report = str(Path(document["diagnosticReport"]).with_suffix(".json"))
        if not result and not report:
            self.changed.emit()
            return
        self._review_summary["loading"] = True
        if self._review_running:
            self._review_pending = True
            self.changed.emit()
            return
        self._review_running = True
        options = Options(
            source_language=document.get("sourceLanguage") or "auto",
            target_language=document.get("targetLanguage") or "uk",
        )

        def read(emit):
            state = {"reportFingerprint": "", "stateFingerprint": "", "accepted": {}, "edits": {}}
            state_error = ""
            recovery_metadata = None
            preview_matches = False
            signature = _report_signature(report) if report else None
            if report:
                try:
                    state = ReviewStore().load(Path(report))
                except FormaError as exc:
                    state_error = str(exc)
                if recovery:
                    current_result, current_options, recovery_metadata = load_failure_report(Path(report))
                elif preview:
                    data = read_report_data(Path(report))
                    preview_matches = _matches_preview(document, data)
                    current_result, current_options = parse_report_data(data, Path(report))
                    current_result = refresh_segment_checks(current_result, current_options)
                else:
                    current_result, current_options = load_report(Path(report))
                if state["reportFingerprint"]:
                    verified = ReviewStore().load(Path(report))
                    if state["reportFingerprint"] != verified["reportFingerprint"]:
                        raise FormaError("Звіт змінився під час читання. Відкрийте його знову.")
                    if state["stateFingerprint"] != verified["stateFingerprint"]:
                        raise FormaError("Збережена перевірка змінилася. Відкрийте її знову перед збереженням змін.")
                if signature != _report_signature(report):
                    raise FormaError("Звіт змінився під час читання. Відкрийте його знову.")
            else:
                current_options = options
                current_result = refresh_segment_checks(result, current_options)
            segment_ids = {s.id for s in current_result.segments}
            if not set(state["edits"]) <= segment_ids:
                raise FormaError(
                    "Чернетка містить невідомі фрагменти. Збережені правки не змінено."
                )
            payload = build_review(current_result, current_options, accepted=state["accepted"], checks_current=True)
            original_warnings = [
                (entry["id"], entry["fingerprint"] if entry["severity"] != "error" else "", entry["issueCount"])
                for entry in payload["entries"] if entry["issueCount"]
            ]
            checked = current_result
            if state["edits"]:
                checked, payload = revise_review(
                    current_result, current_options, checked, state["edits"], state["accepted"],
                )
            payload.update(
                context={
                    "result": current_result,
                    "checked": checked,
                    "originalWarnings": original_warnings,
                    "options": current_options,
                    "report": Path(report) if report else None,
                    "reportFingerprint": state["reportFingerprint"],
                    "stateFingerprint": state["stateFingerprint"],
                    "reportSignature": signature,
                    "previewMatches": preview_matches,
                    "recovery": recovery_metadata,
                },
                state=state,
                stateError=state_error,
                fileStatus=inspect_files(
                    (
                        str(current_result.source) if current_result.preparation else document.get("path"),
                        document.get("output"),
                        report,
                        str(Path(report).with_suffix(".html")) if report else "",
                    )
                ),
            )
            emit("review", payload)

        def receive(kind, payload):
            if generation != self._review_generation:
                return
            if kind == "review":
                self._file_status.update(payload["fileStatus"], notify=False)
                self._review_context = payload["context"]
                self._review_accepted, self._review_edits = (
                    payload["state"]["accepted"],
                    payload["state"]["edits"],
                )
                self._review_action_error = payload["stateError"]
                self.reviewEditChanged.emit()
                self._review_all_entries = payload["entries"]
                self._review_summary = payload["summary"]
                saved = self._review_restore
                if saved.get("fingerprint") == payload["state"]["reportFingerprint"]:
                    self._review_selected = saved.get("entry", "")
                elif saved:
                    self._review_filter, self._review_search = "all", ""
                self._sync_review_counts()
                self._filter_review()
            else:
                self._review_summary.update(loading=False, error=payload)
                self.changed.emit()

        def finish():
            self._review_running = False
            if self._review_pending and not self._closing:
                self._reload_review()

        self._launch(read, handler=receive, done=finish)
        self.changed.emit()

    def reviewHistory(self, entry_id):
        if self._review_editing or self._review_saving:
            return
        entry = self._history_entry(entry_id)
        if not entry or not entry.get("report"):
            return
        document = self._open_workspace_history(entry)
        self.selectReviewDocument(document["id"])
        self.setWorkspaceMode("review")

    def openReviewReport(self):
        document = self._review_document()
        if document and document.get("report"):
            self.openPath(str(Path(document["report"]).with_suffix(".html")))
        elif document and document.get("diagnosticReport"):
            self.openPath(document["diagnosticReport"])
