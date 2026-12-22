"""Shared limits and lossless context references for completed reports."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict
from pathlib import Path, PureWindowsPath

from forma.core.models import FormaError

MAX_REPORT_BYTES = 64 * 1024 * 1024
MAX_REPORT_ITEMS = 100_000
_TOO_LARGE = "Звіт завеликий для перевірки. Розділіть документ на менші файли та повторіть переклад."


def valid_preparation_path(value, suffix):
    """Accept exactly the local paths that can be stored in OCR provenance."""
    return not (
        not isinstance(value, str) or not 0 < len(value) <= 8192
        or any(ord(char) < 32 for char in value) or value.startswith(("//", "\\\\"))
        or Path(value).suffix.lower() != suffix
        or not (
            Path(value).is_absolute()
            or (re.fullmatch(r"[A-Za-z]:", PureWindowsPath(value).drive) and PureWindowsPath(value).root)
        )
    )


def check_preparation_paths(source, prepared=None):
    if not valid_preparation_path(str(source), ".pdf") or (
        prepared is not None and not valid_preparation_path(str(prepared), ".docx")
    ):
        raise FormaError("Використайте локальні шляхи до PDF та DOCX без керівних знаків.")


def check_report_inputs(document, options):
    """Reject known oversize inputs before provider work. Output size is checked at export."""
    if len(document.segments) > MAX_REPORT_ITEMS or len(document.issues) > MAX_REPORT_ITEMS:
        raise FormaError(_TOO_LARGE)
    # A lower bound even for compact JSON. Count each context only once.
    size = len(json.dumps(asdict(options), ensure_ascii=False, separators=(",", ":")).encode())
    seen = set()
    for segment in document.segments:
        size += len(segment.source.encode()) + len(segment.location.encode()) + len(segment.id.encode())
        if segment.context not in seen:
            size += len(segment.context.encode())
            seen.add(segment.context)
        if size > MAX_REPORT_BYTES:
            raise FormaError(_TOO_LARGE)


def encode_report(payload, report):
    """Store repeated context once, retaining the original strings exactly."""
    from forma.documents.review import parse_report_data

    items = payload["segments"]
    if len(items) > MAX_REPORT_ITEMS or len(payload["issues"]) > MAX_REPORT_ITEMS:
        raise FormaError(_TOO_LARGE)
    counts = Counter(item["context"] for item in items if len(item["context"]) >= 32)
    repeated = [text for text, count in counts.items() if count > 1]
    indices = {text: index for index, text in enumerate(repeated)}
    if indices:
        payload["segment_contexts"] = {"version": 1, "values": repeated}
        for item in items:
            if item["context"] in indices:
                item["context_index"] = indices[item.pop("context")]
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    if len(raw) > MAX_REPORT_BYTES:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_REPORT_BYTES:
        raise FormaError(_TOO_LARGE)
    # Apply the reader's metadata, provenance and identity rules before any
    # member of the output set is published. Never open a path from the report.
    parse_report_data(payload, report)
    return raw


def context_table(data):
    if "segment_contexts" not in data:
        return []
    table = data["segment_contexts"]
    if (not isinstance(table, dict) or type(table.get("version")) is not int
            or table["version"] != 1 or not isinstance(table.get("values"), list)
            or len(table["values"]) > MAX_REPORT_ITEMS
            or not all(isinstance(value, str) for value in table["values"])):
        raise ValueError("report context table")
    return table["values"]


def segment_context(item, table):
    if "context_index" in item:
        index = item["context_index"]
        if "context" in item or type(index) is not int or not 0 <= index < len(table):
            raise ValueError("report context index")
        return table[index]
    value = item.get("context", "")
    # Older reports did not require this optional field to be present.
    return value if isinstance(value, str) else ""
