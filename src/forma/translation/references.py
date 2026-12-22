"""Conservative consistency checks for explicit appendix headings in Word.

Labels belong to the document: this check neither transliterates nor renumbers
them. Only unambiguous heading pairs participate; prose, ranges and subappendices
are outside its scope. Findings are warnings and never trigger provider calls.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass

from forma.core.models import FormaError, Issue, plain_text

REFERENCE_CODES = frozenset({"reference_consistency", "reference_collision"})
_LETTER = r"(?:(?i:shch|zh|kh|ts|ch|sh)|[A-Za-zА-Яа-яЁёЇїІіЄєҐґ])"
_KEYWORDS = r"appendix|annexure|annexe|annex|додаток|приложение|załącznik|anhang|anlage|anexo"
_HEADING = re.compile(
    rf"^\s*(?i:{_KEYWORDS})\s+({_LETTER})(?!\w)"
)
_OTHER_REFERENCE = re.compile(rf"(?i:{_KEYWORDS})\s+{_LETTER}(?!\w)")
_SUBLABEL = rf"(?:\d+|{_LETTER}|[ivxlcdmIVXLCDM]+)(?!\w)"
_DASHES = r"\-‐‑‒–—−"
_COMPOSITE = re.compile(rf"^(?:[./{_DASHES}]\w|\s*[{_DASHES}/.,]\s*{_SUBLABEL})")
_ALTERNATIVE = re.compile(
    rf"^\s+(?i:or|and|або|та|і|й|или|и|et|ou|y|o|und|oder|i|lub)\s+{_LETTER}(?!\w)"
)
# Printed Cyrillic/Latin lookalikes are equivalent for this narrow label check.
# Do not apply transliteration: Г/D and Д/D can be a real target collision.
_LOOKALIKES = str.maketrans("АВЕІКМНОРСТХ", "ABEIKMHOPCTX")


@dataclass(frozen=True)
class ReferenceFinding:
    issue: Issue
    context_fingerprint: str


def _label(text, *, source=False):
    text = plain_text(text)
    match = _HEADING.match(text)
    if not match:
        return ""
    tail = text[match.end():]
    if _COMPOSITE.match(tail) or _ALTERNATIVE.match(tail) or _OTHER_REFERENCE.search(tail):
        return ""
    # A lower-case continuation without heading punctuation is usually prose
    # ("Appendix A contains ..."), not an independent appendix heading.
    if source and tail[:1].isspace() and tail.lstrip()[:1].islower():
        return ""
    return match.group(1).upper().translate(_LOOKALIKES)


def document_reference_findings(segments, translations):
    """Return one finding per inconsistent source label or colliding target.

    Dependency fingerprints bind acknowledgements to every participating heading,
    so an edit to a different reference cannot leave a stale approval hidden.
    """
    by_source, by_target = defaultdict(list), defaultdict(list)
    for segment in segments:
        part, separator, _ = segment.id.partition("#")
        if not separator or not part.removeprefix("docx-v18:").startswith("word/"):
            continue
        source_label = _label(segment.source, source=True)
        target = translations.get(segment.id, "")
        target_label = _label(target)
        if not source_label or not target_label:
            continue
        item = (segment.id, segment.source, target, source_label, target_label)
        by_source[part, source_label].append(item)
        by_target[part, target_label].append(item)

    def finding(records, code, message):
        fingerprint = hashlib.sha256(
            json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        return ReferenceFinding(Issue(code, message, records[0][0], "warning"), fingerprint)

    findings = []
    for records in by_source.values():
        if len({item[4] for item in records}) > 1:
            findings.append(finding(
                records, "reference_consistency",
                "Один додаток має різні позначення у перекладі. Узгодьте його позначення у змісті та заголовках.",
            ))
    for records in by_target.values():
        if len({item[3] for item in records}) > 1:
            findings.append(finding(
                records, "reference_collision",
                "Позначення різних додатків збігаються або виглядають однаково. Перевірте зміст і заголовки.",
            ))
    return findings


def check_document_references(segments, translations):
    return [finding.issue for finding in document_reference_findings(segments, translations)]


def reference_label_choice(segment_id, source, translation):
    """The current explicit heading label a reviewer can choose for its peers."""
    part, separator, _ = segment_id.partition("#")
    if not separator or not part.removeprefix("docx-v18:").startswith("word/") or not _label(source, source=True):
        return ""
    if not _label(translation):
        return ""
    return _HEADING.match(plain_text(translation)).group(1)


def plan_reference_alignment(segments, translations, selected_id):
    """Plan plain-text label edits using the selected heading's exact spelling.

    This is an explicit review action, not an alphabet/numbering policy. Only
    unambiguous headings in the same Word part participate, including TOC text.
    A collision or an unrecognizable peer refuses the entire plan. Callers apply
    these small edits through the ordinary run-preserving editor and validators.
    """
    selected = next((segment for segment in segments if segment.id == selected_id), None)
    choice = reference_label_choice(
        selected_id, selected.source if selected else "", translations.get(selected_id, ""),
    )
    if not choice:
        raise FormaError("Виберіть заголовок додатка з однозначним позначенням у перекладі.")
    source_label = _label(selected.source, source=True)
    target_label = choice.upper().translate(_LOOKALIKES)
    part = selected_id.partition("#")[0]
    peers = []
    for segment in segments:
        if segment.id.partition("#")[0] != part:
            continue
        label = _label(segment.source, source=True)
        if not label:
            continue
        target = translations.get(segment.id, "")
        if label != source_label:
            if _label(target) == target_label:
                raise FormaError(
                    "Це позначення вже використано для іншого додатка. Спочатку задайте різні позначення."
                )
            continue
        if not _label(target):
            raise FormaError(
                "Не всі заголовки цього додатка мають однозначне позначення. Спочатку відредагуйте їх вручну."
            )
        peers.append((segment.id, plain_text(target)))
    changes = {}
    for segment_id, target in peers:
        match = _HEADING.match(target)
        revised = target[:match.start(1)] + choice + target[match.end(1):]
        if revised != target:
            changes[segment_id] = revised
    return changes
