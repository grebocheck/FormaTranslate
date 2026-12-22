"""Durable queue and translation history containing document metadata only."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from forma.core.formats import SUPPORTED_FORMATS
from forma.core.models import INFORMATION_CODES, FormaError
from forma.settings.config import data_directory
from forma.translation.report_schema import MAX_REPORT_BYTES

SCHEMA_VERSION = 1
QUEUE_STATUSES = {
    "loading",
    "ready",
    "queued",
    "translating",
    "paused",
    "done",
    "error",
    "cancelled",
    "interrupted",
}
TERMINAL_STATUSES = {"done", "error", "cancelled", "interrupted"}
QUEUE_FIELDS = {
    "id",
    "path",
    "name",
    "format",
    "size",
    "status",
    "statusText",
    "progress",
    "segmentCount",
    "error",
    "output",
    "report",
    "diagnosticReport",
    "tokens",
    "warningCount",
    "startedAt",
    "elapsedSeconds",
    "runId",
    "sourceLanguage",
    "targetLanguage",
    "model",
    "reviewModel",
    "pdfRoute",
    "pdfMode",
}
HISTORY_FIELDS = {
    "id",
    "name",
    "format",
    "source",
    "sourceSha256",
    "output",
    "report",
    "sourceLanguage",
    "targetLanguage",
    "model",
    "reviewModel",
    "status",
    "startedAt",
    "finishedAt",
    "elapsedSeconds",
    "inputTokens",
    "outputTokens",
    "warningCount",
    "error",
}
INTEGER_FIELDS = {
    "progress",
    "segmentCount",
    "warningCount",
    "startedAt",
    "finishedAt",
    "inputTokens",
    "outputTokens",
}
PATH_FIELDS = {"path", "source", "output", "report", "diagnosticReport"}
_URL = re.compile(r"\b(?:https?|ftp)://\S+", re.IGNORECASE)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_FAILURE = "Не вдалося прочитати або зберегти бібліотеку перекладів. Перевірте доступ до папки даних та цілісність бази; наявні дані не перезаписано."


def _clean(record: dict, *, history: bool) -> dict:
    if not isinstance(record, dict):
        raise FormaError("Некоректний запис бібліотеки перекладів.")
    allowed = HISTORY_FIELDS if history else QUEUE_FIELDS
    clean = {}
    for key in allowed & record.keys():
        value = record[key]
        if key in INTEGER_FIELDS:
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2**63 - 1:
                raise FormaError("Некоректне числове поле бібліотеки перекладів.")
            if key == "progress" and value > 100:
                raise FormaError("Некоректний відсоток виконання завдання.")
        elif key == "elapsedSeconds":
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 0 <= value <= 10**10
            ):
                raise FormaError("Некоректний час виконання завдання.")
        else:
            if not isinstance(value, str) or "\x00" in value:
                raise FormaError("Некоректне текстове поле бібліотеки перекладів.")
            limit = 8192 if key in PATH_FIELDS else 4096 if key in {"error", "statusText"} else 1024
            if len(value) > limit:
                raise FormaError("Завелике текстове поле бібліотеки перекладів.")
            if key == "sourceSha256" and value and not _DIGEST.fullmatch(value):
                raise FormaError("Некоректний запис бібліотеки перекладів.")
            if key in {"error", "statusText"}:
                value = _URL.sub("[адресу приховано]", value)
            elif _URL.search(value):
                raise FormaError("Бібліотека зберігає лише локальні шляхи та метадані документів.")
        clean[key] = value
    if not clean.get("id") or len(clean["id"]) > 128:
        raise FormaError("Відсутній або некоректний ідентифікатор запису бібліотеки.")
    if not history and not clean.get("path"):
        raise FormaError("У завданні відсутній шлях до документа.")
    if clean.get("status") not in (TERMINAL_STATUSES if history else QUEUE_STATUSES):
        raise FormaError("Некоректний стан запису бібліотеки перекладів.")
    if clean.get("format", "").upper() not in SUPPORTED_FORMATS:
        raise FormaError("Непідтримуваний формат документа в бібліотеці.")
    clean["format"] = clean["format"].upper()
    if "pdfRoute" in clean and (
        clean["pdfRoute"] not in {"", "ocr", "direct"}
        or clean["pdfRoute"] and clean["format"] != "PDF"
    ):
        raise FormaError("Некоректний запис бібліотеки перекладів.")
    if "pdfMode" in clean and (
        clean["pdfMode"] not in {"auto", "ocr", "direct"} or clean["format"] != "PDF"
    ):
        raise FormaError("Некоректний запис бібліотеки перекладів.")
    return clean


def _report_key(value: str) -> str:
    # Absolute normalization also deduplicates relative reports from earlier app versions.
    return os.path.normcase(os.path.abspath(os.path.expanduser(value))) if value else ""


def source_matches(path: Path, digest: str) -> bool:
    """Compare a regular local file to a saved report identity on a worker."""
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        return False
    if not path.is_absolute() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def _import_source(source: str, digest: str, report: Path) -> str:
    path = Path(source)
    if path.is_absolute():
        return source
    # Older CLI reports used paths relative to the invocation directory. Try
    # colocated files and the default results/ layout only with proof of identity.
    if digest and ".." not in path.parts and not path.drive:
        for base in (report.parent, report.parent.parent):
            candidate = base / path
            try:
                if source_matches(candidate, digest):
                    return str(candidate)
            except OSError:
                continue
    return ""


class TranslationLibrary:
    def __init__(self, path: Path | None = None):
        try:
            self.path = Path(path) if path is not None else data_directory() / "library.sqlite3"
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
            with self._connection(check_version=False) as connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    )
                }
                if version == 0 and not tables:
                    connection.execute(
                        "CREATE TABLE queue (position INTEGER PRIMARY KEY, document_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)"
                    )
                    connection.execute(
                        "CREATE TABLE history (id TEXT PRIMARY KEY, report TEXT NOT NULL DEFAULT '', finished_at INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL)"
                    )
                    connection.execute(
                        "CREATE UNIQUE INDEX history_report ON history(report) WHERE report <> ''"
                    )
                    connection.execute("CREATE INDEX history_finished ON history(finished_at DESC)")
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION or tables != {"queue", "history"}:
                    raise FormaError(
                        "Невідома або пошкоджена версія бібліотеки перекладів. Базу не змінено."
                    )
                # Verify expected columns even for an externally modified v1 database.
                connection.execute("SELECT position, document_id, payload FROM queue LIMIT 0")
                connection.execute("SELECT id, report, finished_at, payload FROM history LIMIT 0")
        except OSError:
            raise FormaError(_FAILURE) from None

    @contextmanager
    def _connection(self, *, check_version=True):
        connection = None
        try:
            connection = sqlite3.connect(self.path, timeout=10)
            if (
                check_version
                and connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
            ):
                raise FormaError("Змінилася версія бібліотеки перекладів. Базу не змінено.")
            with connection:
                yield connection
        except (sqlite3.Error, OSError):
            raise FormaError(_FAILURE) from None
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _decode(payload: str, *, history: bool) -> dict:
        try:
            record = _clean(json.loads(payload), history=history)
            if history and record.get("source") and not Path(record["source"]).is_absolute():
                # Previously imported records must never resolve against the GUI's cwd.
                record["source"] = ""
            return record
        except (ValueError, TypeError, FormaError):
            raise FormaError(
                "Пошкоджений запис бібліотеки перекладів. Наявні дані не змінено."
            ) from None

    def load_queue(self) -> list[dict]:
        with self._connection() as connection:
            return [
                self._decode(row[0], history=False)
                for row in connection.execute("SELECT payload FROM queue ORDER BY position")
            ]

    def save_queue(self, documents: list[dict]) -> None:
        if not isinstance(documents, list):
            raise FormaError("Некоректна черга перекладу.")
        records = [_clean(record, history=False) for record in documents]
        if len({record["id"] for record in records}) != len(records):
            raise FormaError("У черзі повторюються ідентифікатори документів.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM queue")
            connection.executemany(
                "INSERT INTO queue(position, document_id, payload) VALUES (?, ?, ?)",
                [
                    (index, record["id"], json.dumps(record, ensure_ascii=False, allow_nan=False))
                    for index, record in enumerate(records)
                ],
            )

    def add_history(self, record: dict, *, imported: bool = False) -> None:
        clean = _clean(record, history=True)
        report = _report_key(clean.get("report", ""))
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = (
                connection.execute("SELECT id, payload FROM history WHERE report=?", (report,)).fetchone()
                if report
                else None
            )
            if existing:
                clean["id"] = existing[0]
                if imported:
                    previous = self._decode(existing[1], history=True)
                    # Local timestamps and reviewed counts describe this attempt
                    # more accurately than file mtime and raw report warnings.
                    if not (previous.get("sourceSha256") and clean.get("sourceSha256")
                            and previous["sourceSha256"] != clean["sourceSha256"]):
                        for key, value in previous.items():
                            if key != "output" and (value != "" or key not in clean):
                                clean[key] = value
            connection.execute(
                "INSERT INTO history(id, report, finished_at, payload) VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET report=excluded.report, finished_at=excluded.finished_at, payload=excluded.payload",
                (
                    clean["id"],
                    report,
                    clean.get("finishedAt", 0),
                    json.dumps(clean, ensure_ascii=False, allow_nan=False),
                ),
            )

    def list_history(self) -> list[dict]:
        with self._connection() as connection:
            return [
                self._decode(row[0], history=True)
                for row in connection.execute(
                    "SELECT payload FROM history ORDER BY finished_at DESC, rowid DESC LIMIT 1000"
                )
            ]

    def remove_history(self, record_id: str) -> None:
        if not isinstance(record_id, str):
            raise FormaError("Некоректний ідентифікатор запису бібліотеки.")
        with self._connection() as connection:
            connection.execute("DELETE FROM history WHERE id=?", (record_id,))

    def import_report(self, report_path: Path) -> bool:
        path = Path(report_path).expanduser().absolute()
        if not path.name.lower().endswith(".forma.json"):
            return False
        try:
            if path.stat().st_size > MAX_REPORT_BYTES:
                return False
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("options"), dict):
                return False
            adjacent = Path(str(path)[: -len(".forma.json")])
            output_value = data.get("output")
            if not isinstance(output_value, str) or _URL.search(output_value):
                return False
            output = adjacent if adjacent.is_file() else Path(output_value)
            if not output.is_absolute():
                output = path.parent / output
            file_format = output.suffix[1:].upper()
            if file_format not in SUPPORTED_FORMATS:
                return False
            source = data.get("source")
            if not isinstance(source, str) or not source or _URL.search(source):
                return False
            digest = data.get("source_sha256", "")
            preparation = data.get("preparation")
            if (isinstance(preparation, dict) and preparation.get("kind") == "ocr"
                    and preparation.get("prepared_source") == source):
                source = preparation.get("original_source")
                digest = preparation.get("original_source_sha256")
                if not isinstance(source, str) or not source or _URL.search(source):
                    return False
            if not isinstance(digest, str) or (digest and not _DIGEST.fullmatch(digest)):
                return False
            profile = data.get("translation_profile", {})
            if not isinstance(profile, dict):
                return False
            options = data["options"]
            record = {
                "id": "import-" + uuid.uuid5(uuid.NAMESPACE_URL, _report_key(str(path))).hex,
                "name": output.name,
                "format": file_format,
                "source": _import_source(source, digest, path),
                "sourceSha256": digest,
                "output": str(output),
                "report": str(path),
                "sourceLanguage": options.get("source_language", "auto"),
                "targetLanguage": options.get("target_language", ""),
                "model": data.get("model", ""),
                "reviewModel": profile.get("review_model", data.get("review_model", "")),
                "status": "done",
                "finishedAt": int(path.stat().st_mtime * 1000),
                "elapsedSeconds": data.get("elapsed_seconds", 0),
                "inputTokens": data.get("input_tokens", 0),
                "outputTokens": data.get("output_tokens", 0),
                "warningCount": sum(
                    isinstance(issue, dict)
                    and (
                        issue.get("severity") == "error"
                        or (
                            issue.get("severity") != "info"
                            and issue.get("code") not in INFORMATION_CODES
                        )
                    )
                    for issue in data.get("issues", [])
                )
                if isinstance(data.get("issues", []), list)
                else 0,
                "error": "",
            }
            _clean(record, history=True)
        except (OSError, UnicodeError, ValueError, TypeError, FormaError):
            return False
        self.add_history(record, imported=True)
        return True
