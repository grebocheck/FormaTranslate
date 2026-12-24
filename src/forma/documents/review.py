"""Local review of current results and saved reports; never calls a provider."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import replace
from pathlib import Path, PureWindowsPath

from forma.core.formats import DOCUMENT_FORMATS, get_format
from forma.core.models import (
    INFORMATION_CODES,
    ISSUE_EXPLANATIONS,
    FormaError,
    Issue,
    Options,
    Segment,
    TranslationResult,
    plain_text,
    valid_profile_text,
)
from forma.documents.adapters import segment_plain_text
from forma.translation.engine import translation_issues
from forma.translation.references import (
    REFERENCE_CODES,
    check_document_references,
    document_reference_findings,
)
from forma.translation.report_schema import (
    MAX_REPORT_BYTES,
    MAX_REPORT_ITEMS,
    context_table,
    segment_context,
    valid_preparation_path,
)

# These describe the workflow, not a defect in the translated document.
SEGMENT_CHECK_CODES = {
    "formatting",
    "numbers",
    "protected_values",
    "possible_filename",
    "missing_text",
    "quantity_units",
    "unchanged",
    "expansion",
    "short_translation",
    "repeated_text",
    "untranslated_prose",
    "remaining_source_text",
    "missing_translation",
}


def actionable_count(issues: list[Issue]) -> int:
    return sum(
        issue.severity == "error"
        or (issue.severity != "info" and issue.code not in INFORMATION_CODES)
        for issue in issues
    )


def read_report_data(path: Path) -> dict:
    """Read a bounded report, not arbitrary objects or external references."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES:
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise FormaError(
            "Не вдалося прочитати звіт. Перевірте, чи файл існує та є коректним звітом Forma."
        ) from None


def load_report(path: Path) -> tuple[TranslationResult, Options]:
    result, options = parse_report_data(read_report_data(path), path)
    return refresh_segment_checks(result, options), options


def _parse_preparation(data: dict, options: Options) -> dict:
    """Read a bounded provenance record without opening any referenced path."""
    preparation = data.get("preparation", {})
    if not isinstance(preparation, dict) or len(preparation) > 32:
        raise ValueError("preparation")
    if not preparation:
        return {}
    required = {
        "kind", "provider", "original_source", "original_source_sha256", "prepared_source",
        "prepared_source_sha256", "source_language", "page_count", "coverage",
    }
    if not required <= preparation.keys():
        raise ValueError("preparation fields")
    clean = {key: preparation[key] for key in required}
    if "reused" in preparation:
        if type(preparation["reused"]) is not bool:
            raise ValueError("preparation reuse")
        clean["reused"] = preparation["reused"]
    if (
        clean["kind"] != "ocr" or clean["provider"] not in {"forma", "abbyy", "abbyy_extended"}
        or clean["coverage"] != ("complete" if clean["provider"] == "forma" else "not_verified")
        or type(clean["page_count"]) is not int or not 1 <= clean["page_count"] <= 200
        or clean["source_language"] != options.source_language
    ):
        raise ValueError("preparation identity")
    for key in ("original_source_sha256", "prepared_source_sha256"):
        if not isinstance(clean[key], str) or not re.fullmatch(r"[0-9a-f]{64}", clean[key]):
            raise ValueError("preparation hash")
    for key, suffix in (("original_source", ".pdf"), ("prepared_source", ".docx")):
        value = clean[key]
        if not valid_preparation_path(value, suffix):
            raise ValueError("preparation path")
    if data.get("source") != clean["prepared_source"] or data.get("source_sha256") != clean["prepared_source_sha256"]:
        raise ValueError("preparation source binding")
    return clean


def parse_report_data(data: dict, path: Path) -> tuple[TranslationResult, Options]:
    """Validate already-read report data without reading paths or using a provider."""
    try:
        if (
            not isinstance(data, dict)
            or not {"segments", "issues", "engine", "options"} <= data.keys()
        ):
            raise ValueError
        raw_segments, raw_issues = data.get("segments", []), data.get("issues", [])
        if not isinstance(raw_segments, list) or not isinstance(raw_issues, list):
            raise ValueError
        if len(raw_segments) > MAX_REPORT_ITEMS or len(raw_issues) > MAX_REPORT_ITEMS:
            raise ValueError
        contexts = context_table(data)
        segments, translations, seen = [], {}, set()
        for item in raw_segments:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(key), str)
                for key in ("id", "location", "source", "translation")
            ):
                raise ValueError
            if not item["id"] or item["id"] in seen:
                raise ValueError
            seen.add(item["id"])
            segments.append(Segment(item["id"], item["location"], item["source"], segment_context(item, contexts)))
            translations[item["id"]] = item["translation"]
        issues = []
        for item in raw_issues:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(key, ""), str)
                for key in ("code", "message", "segment_id", "severity")
            ):
                raise ValueError
            if not item.get("code") or not item.get("message"):
                raise ValueError
            issues.append(
                Issue(
                    item["code"],
                    item["message"],
                    item.get("segment_id", ""),
                    item.get("severity", "warning"),
                )
            )
        raw_options = data.get("options", {})
        if not isinstance(raw_options, dict):
            raise ValueError
        source_language = raw_options.get("source_language", "auto")
        target_language = raw_options.get("target_language", "uk")
        if not isinstance(source_language, str) or not isinstance(target_language, str):
            raise ValueError
        options = Options(source_language=source_language, target_language=target_language)
        options.validate()
        engine = data.get("engine", "forma-ooxml")
        if engine not in ("forma-ooxml", "forma-corpus", "forma-text", "forma-odf", "forma-epub", "babeldoc"):
            raise ValueError
        extraction_profile = data.get("extraction_profile", 1)
        profiles = {profile for item in DOCUMENT_FORMATS for profile in item.extraction_profiles}
        if type(extraction_profile) is not int or extraction_profile not in profiles:
            raise ValueError("extraction profile")
        if extraction_profile != 1:
            capability = get_format(PureWindowsPath(data["source"]).suffix) if isinstance(data.get("source"), str) else None
            if (capability is None or extraction_profile not in capability.extraction_profiles
                    or engine != capability.engine):
                raise ValueError("extraction format")
        elif engine in {"forma-text", "forma-odf", "forma-epub"}:
            raise ValueError("extraction engine")
        result = TranslationResult(
            path, None, segments, translations, issues, engine=engine, report=path,
            extraction_profile=extraction_profile,
        )
        for field in ("usage_run_id", "usage_document_id"):
            value = data.get(field, "")
            if not isinstance(value, str) or (value and not re.fullmatch(r"[0-9a-f]{32}", value)):
                raise ValueError("usage identity")
            setattr(result, field, value)
        profile = data.get("translation_profile", {})
        allowed_profile = {"app_version", "protocol", "model", "review_model", "api_mode", "response_format", "reasoning_effort", "max_output_tokens"}
        if not isinstance(profile, dict) or not set(profile) <= allowed_profile:
            raise ValueError("translation profile")
        for key, value in profile.items():
            if key in {"protocol", "max_output_tokens"}:
                if type(value) is not int or value < 0:
                    raise ValueError("translation profile number")
            elif not valid_profile_text(value):
                raise ValueError("translation profile value")
        result.translation_profile = dict(profile)
        if "completed_requests" in data:
            from forma.accounting.context import STAGES

            counts = data["completed_requests"]
            if (not isinstance(counts, dict) or not counts.keys() <= STAGES or
                    any(type(value) is not int or value < 0 for value in counts.values())):
                raise ValueError("request counts")
            result.completed_requests = dict(counts)
        result.preparation = _parse_preparation(data, options)
        if result.preparation:
            if engine not in {"forma-ooxml", "forma-corpus"}:
                raise ValueError("preparation engine")
            result.source = Path(result.preparation["prepared_source"])
            result.source_sha256 = result.preparation["prepared_source_sha256"]
        return result, options
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, FormaError):
        raise FormaError(
            "Не вдалося прочитати звіт. Перевірте, чи файл існує та є коректним звітом Forma."
        ) from None


def entry_fingerprint(entry: dict) -> str:
    fields = {
        key: entry[key] for key in ("id", "source", "translation", "messages", "severity", "kind")
    }
    if "referenceContextFingerprint" in entry:
        fields["referenceContextFingerprint"] = entry["referenceContextFingerprint"]
    return hashlib.sha256(
        json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def refresh_segment_checks(
    result: TranslationResult, options: Options, *, changed_ids: set[str] | None = None,
) -> TranslationResult:
    """Return current local findings without mutating the report or its result.

    Only deterministic findings for present Office segments are replaced. Keep
    unknown findings/IDs and document guidance, including explicit failures.
    """
    issues = list(result.issues)
    if result.engine != "babeldoc":
        # Re-evaluate old heuristic findings with today's rules. Structural and
        # document-level findings remain; the original report is never rewritten.
        segment_ids = changed_ids if changed_ids is not None else {s.id for s in result.segments}
        issues = [
            issue
            for issue in issues
            if issue.code not in REFERENCE_CODES
            and (issue.code not in SEGMENT_CHECK_CODES or issue.segment_id not in segment_ids)
        ]
        for segment in result.segments:
            if segment.id not in segment_ids:
                continue
            translated = result.translations.get(segment.id, "")
            if not plain_text(translated).strip() and segment.plain.strip():
                issues.append(
                    Issue(
                        "missing_translation",
                        "Для цього фрагмента відсутній переклад.",
                        segment.id,
                        "error",
                    )
                )
            else:
                issues.extend(translation_issues(segment, translated, options))
        issues.extend(check_document_references(result.segments, result.translations))
    return replace(result, issues=[
        replace(issue, severity="info")
        if issue.code in INFORMATION_CODES and issue.severity != "error" else issue
        for issue in issues
    ])


def build_review(result: TranslationResult, options: Options, *, edits=None, accepted=None, checks_current=False) -> dict:
    edits, accepted = edits or {}, accepted or {}
    if edits:
        result = replace(result, translations={**result.translations, **edits})
    # Background report loading already refreshed the saved translations. Edits
    # always need fresh checks; callers cannot use the flag to bypass them.
    if edits or not checks_current:
        result = refresh_segment_checks(result, options)
    return _review_entries(result, edits, accepted)


def revise_review(original, options, previous, edits, accepted):
    """Reuse checks for unchanged translations in the same loaded report.

    The original is immutable. A discarded edit restores the original text and
    triggers the same checks as a new edit. Document references always use all
    translations, since one heading can invalidate another's acknowledgement.
    """
    translations = {**original.translations, **edits}
    changed = {
        segment.id for segment in original.segments
        if previous.translations.get(segment.id) != translations.get(segment.id)
    }
    current = previous
    if changed:
        current = refresh_segment_checks(
            replace(previous, translations=translations), options, changed_ids=changed,
        )
    return current, _review_entries(current, edits, accepted)


def _review_entries(result, edits, accepted):
    issues = result.issues
    entries = {
        segment.id: {
            "id": segment.id,
            "location": segment.location,
            "source": segment_plain_text(segment),
            "translation": segment_plain_text(segment, result.translations.get(segment.id, "")),
            "messages": [],
            "severity": "",
            "kind": "segment",
            "issueCount": 0,
        }
        for segment in result.segments
    }
    document_entries, merged = {}, {}
    priority = {"": 0, "info": 1, "warning": 2, "error": 3}
    warning_count = 0
    for issue in issues:
        severity = (
            "info"
            if issue.code in INFORMATION_CODES and issue.severity != "error"
            else issue.severity
        )
        if severity not in ("info", "warning", "error"):
            severity = "warning"
        if issue.code in ISSUE_EXPLANATIONS and issue.severity != "error":
            issue = replace(issue, message=ISSUE_EXPLANATIONS[issue.code])
        key = (issue.code, issue.segment_id, issue.message)
        if key not in merged or priority[severity] > priority[merged[key][1]]:
            merged[key] = (issue, severity)
    for issue, severity in merged.values():
        if issue.segment_id in entries:
            entry = entries[issue.segment_id]
        else:
            entry_id = "document:" + issue.code
            entry = document_entries.setdefault(
                entry_id,
                {
                    "id": entry_id,
                    "location": "Документ",
                    "source": "",
                    "translation": "",
                    "messages": [],
                    "severity": "",
                    "kind": "document",
                    "issueCount": 0,
                },
            )
        entry["messages"].append(issue.message)
        if severity != "info":
            entry["issueCount"] += 1
            warning_count += 1
        if priority[severity] > priority[entry["severity"]]:
            entry["severity"] = severity
    all_entries = [*document_entries.values(), *entries.values()]
    reference_contexts = defaultdict(list)
    if any(issue.code in REFERENCE_CODES for issue in issues):
        for finding in document_reference_findings(result.segments, result.translations):
            reference_contexts[finding.issue.segment_id].append(
                (finding.issue.code, finding.context_fingerprint)
            )
    for entry in all_entries:
        if entry["id"] in reference_contexts:
            entry["referenceContextFingerprint"] = hashlib.sha256(
                json.dumps(reference_contexts[entry["id"]], sort_keys=True).encode()
            ).hexdigest()
        entry["fingerprint"] = entry_fingerprint(entry)
        entry["accepted"] = (
            entry["severity"] != "error" and accepted.get(entry["id"]) == entry["fingerprint"]
        )
        entry["edited"] = entry["id"] in edits
    return {
        "entries": all_entries,
        "summary": {
            "segments": len(result.segments),
            "attention": sum(
                entry["issueCount"] > 0 and not entry["accepted"] for entry in all_entries
            ),
            "notes": sum(entry["severity"] == "info" for entry in all_entries),
            "warningCount": sum(
                entry["issueCount"] for entry in all_entries if not entry["accepted"]
            ),
            "accepted": sum(entry["accepted"] for entry in all_entries),
            "edited": sum(entry["edited"] for entry in all_entries),
            "loading": False,
            "error": "",
            "hasResult": True,
        },
    }
