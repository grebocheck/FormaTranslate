"""Offline review edits: preserve run identities and patch a separate Office copy."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import zip_longest
from pathlib import Path
from xml.sax.saxutils import escape

from lxml import etree

from forma.core.formats import WORD_CHART_PROFILES, XLSX_CELL_PROFILES, get_format
from forma.core.models import FormaError, Segment, TranslationResult, plain_text
from forma.documents.ooxml import A, OfficeDocument, S, Target, W
from forma.documents.review import SEGMENT_CHECK_CODES
from forma.persistence.files import atomic_bytes
from forma.translation.engine import translation_issues
from forma.translation.quality import immutable_spans, parse_translation
from forma.translation.references import REFERENCE_CODES, check_document_references
from forma.translation.report_schema import MAX_REPORT_BYTES
from forma.translation.reports import write_translation_report


def _edit_zone(bindings: list[tuple[str, str]], edited: str) -> dict[str, str]:
    """Assign a diff to its original runs; replacements share their former styles."""
    original = "".join(text for _, text in bindings)
    owners = [tag for tag, text in bindings for _ in text]
    result = {tag: [] for tag, _ in bindings}
    if edited and not bindings:
        raise FormaError("Між цими службовими позначками немає текстового фрагмента для вставки.")
    for operation, start, end, new_start, new_end in SequenceMatcher(
        None, original, edited, autojunk=True
    ).get_opcodes():
        text = edited[new_start:new_end]
        if operation == "equal":
            for offset, char in enumerate(text, start):
                result[owners[offset]].append(char)
        elif operation == "replace":
            for offset, char in enumerate(text):
                result[owners[start + offset * (end - start) // len(text)]].append(char)
        elif operation == "insert":
            owner = owners[max(0, start - 1)] if owners else bindings[0][0]
            result[owner].append(text)
    return {tag: "".join(chars) for tag, chars in result.items()}


def edit_translation_markup(original_markup: str, edited_plain: str, *, segment: Segment | None = None) -> str:
    """Map plain edits to existing runs without exposing XML or moving control anchors.

    Every visible newline represents an existing control anchor or text newline.
    Its position between text regions may change, but its identity/order cannot.
    """
    if segment is not None and segment.id.startswith(("subtitle-v11:", "subtitle-v12:")):
        from forma.documents.subtitle_editor import edit_caption_markup

        return edit_caption_markup(segment, original_markup, edited_plain)
    parse_translation(original_markup, original_markup)
    if not isinstance(edited_plain, str) or len(edited_plain) > max(
        20000, len(original_markup) * 12
    ):
        raise FormaError("Текст редактури завеликий або має некоректний формат.")
    if edited_plain == plain_text(original_markup):
        return original_markup
    edited_plain = edited_plain.replace("\r\n", "\n").replace("\r", "\n")
    root = etree.fromstring(
        f"<root>{original_markup}</root>".encode(),
        etree.XMLParser(resolve_entities=False, no_network=True),
    )
    zones: list[list[tuple[str, str]]] = [[]]
    boundaries: list[str | None] = []
    values = {node.tag: "" for node in root if node.tag.startswith("r")}
    for node in root:
        if node.tag.startswith("k"):
            boundaries.append(None)
            zones.append([])
            continue
        pieces = (node.text or "").split("\n")
        for index, piece in enumerate(pieces):
            if index:
                boundaries.append(node.tag)
                zones.append([])
            zones[-1].append((node.tag, piece))
    lines = edited_plain.split("\n")
    if len(lines) != len(zones):
        raise FormaError(
            "Збережіть кількість переносів рядка: вони позначають наявні табуляції, "
            "переноси або інші службові елементи документа."
        )
    for index, (bindings, edited) in enumerate(zip(zones, lines, strict=True)):
        for tag, text in _edit_zone(bindings, edited).items():
            values[tag] += text
        if index < len(boundaries) and boundaries[index] is not None:
            values[boundaries[index]] += "\n"
    translated = "".join(
        f"<{node.tag}>{escape(values[node.tag])}</{node.tag}>"
        if node.tag.startswith("r")
        else f"<{node.tag}/>"
        for node in root
    )
    parse_translation(original_markup, translated)
    if plain_text(translated) != edited_plain:
        raise FormaError("Редактуру не вдалося безпечно розподілити між стилями фрагмента.")
    return translated


def _fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _content_nodes(tree, tags):
    root = tree.getroot()
    if root.tag != f"{{{S}}}worksheet":
        for node in tree.iter():
            if node.tag in tags:
                yield tree.getpath(node), node
        return

    # getpath(cell) counts preceding siblings of the row for every cell.
    # Build unambiguous paths in one pass, retaining only the current ancestry.
    path, positions = [], [defaultdict(int)]
    for event, node in etree.iterwalk(root, events=("start", "end")):
        if event == "end":
            positions.pop()
            path.pop()
            continue
        # XPath uses wildcard positions in the default namespace and same-tag
        # positions for prefixed elements. Keep prefixed run styles out of the latter.
        siblings = positions[-1]
        siblings[None] += 1
        key = node.tag if node.prefix else None
        if key is not None:
            siblings[key] += 1
        path.append((node.tag, siblings[key]))
        positions.append(defaultdict(int))
        if node.tag in tags:
            yield tuple(path), node


def _shape(document: OfficeDocument, part: str, *, shared_cells=frozenset()) -> list[tuple]:
    """Comparable signatures for the DOCX reference importer."""
    return [signature for signature, _ in _shape_nodes(document, part, shared_cells)]


def _shape_nodes(document: OfficeDocument, part: str, shared_cells):
    """Text/control topology, ignoring run styles and current translated text."""
    content_tags = {
        **dict.fromkeys(
            (
                f"{{{W}}}{tag}"
                for tag in (
                    "p",
                    "r",
                    "t",
                    "tab",
                    "br",
                    "cr",
                    "sym",
                    "fldChar",
                    "instrText",
                    "footnoteReference",
                    "endnoteReference",
                )
            ),
            "word",
        ),
        **dict.fromkeys((f"{{{A}}}{tag}" for tag in ("p", "r", "t", "br")), "drawing"),
        **dict.fromkeys(
            (
                f"{{{S}}}{tag}"
                for tag in (
                    "row",
                    "c",
                    "si",
                    "is",
                    "r",
                    "t",
                    "comment",
                )
            ),
            "sheet",
        ),
    }
    tree = document._tree(part)
    presentation = document.extraction_profile == 4
    if presentation:
        from forma.documents.pptx import P

        content_tags.update(dict.fromkeys(
            [f"{{{P}}}{tag}" for tag in ("sp", "grpSp", "graphicFrame", "cNvPr", "ph")]
            + [f"{{{A}}}{tag}" for tag in ("tbl", "tr", "tc", "fld")], "presentation",
        ))
    for path, node in _content_nodes(tree, content_tags):
        attributes = ()
        reference = ""
        if node.tag == f"{{{S}}}c":
            attributes = tuple((key, node.get(key, "")) for key in ("r", "t"))
            if node.get("t") == "s":
                if (part, node.get("r")) not in shared_cells or node.find(f"{{{S}}}f") is not None:
                    reference = node.findtext(f"{{{S}}}v", "")
        elif node.tag == f"{{{S}}}row":
            attributes = (("r", node.get("r", "")),)
        elif node.tag == f"{{{S}}}comment":
            attributes = (("ref", node.get("ref", "")),)
        elif node.tag in {
            f"{{{W}}}{tag}"
            for tag in (
                "tab",
                "br",
                "cr",
                "sym",
                "fldChar",
                "footnoteReference",
                "endnoteReference",
            )
        }:
            attributes = tuple(sorted(node.attrib.items()))
        elif presentation and node.tag not in {f"{{{A}}}p", f"{{{A}}}r", f"{{{A}}}t"}:
            attributes = tuple(sorted(node.attrib.items()))
        yield (path, node.tag, attributes, reference), node


def _same_shape(original, current, part, shared_cells, sheet_nodes):
    if part not in current.parts:
        return False
    before = _shape_nodes(original, part, shared_cells)
    after = _shape_nodes(current, part, shared_cells)
    for left, right in zip_longest(before, after):
        if left is None or right is None or left[0] != right[0]:
            return False
        if left[1] in sheet_nodes:
            sheet_nodes[left[1]] = right[1]
    return True


def _locate_target(
    original: OfficeDocument, current: OfficeDocument, target: Target,
    sheet_nodes=None, shared_items=(),
) -> Target:
    if target.chart_key:
        group = current.chart_labels.groups.get(target.chart_key) if current.chart_labels else None
        if group is None:
            raise FormaError("Структура перекладеного документа змінилася; зіставлення редактури небезпечне.")
        part, node = group.nodes[0]
        return Target(part, [node], chart_key=target.chart_key)
    if original.extraction_profile in XLSX_CELL_PROFILES and target.cell is not None:
        # The paired traversal already verified each cell's position, type and
        # address. Reuse the matched nodes even when more than one cell uses a string.
        cell = sheet_nodes.get(target.cell) if sheet_nodes is not None else None
        if cell is None:
            raise FormaError("Структура перекладеного документа змінилася; зіставлення редактури небезпечне.")
        if target.original_shared_index is not None:
            # _shared_index validates the index against the collection length.
            index = current._shared_index(cell, shared_items)
            original_item = next(target.nodes[0].iterancestors(f"{{{S}}}si"))
            item = shared_items[index]

            def topology(node):
                tree = etree.ElementTree(node)
                return [(tree.getpath(child), child.tag)
                        for child in node.iter() if child.tag in {f"{{{S}}}r", f"{{{S}}}t"}]

            if topology(original_item) != topology(item):
                raise FormaError("Структура перекладеного документа змінилася; зіставлення редактури небезпечне.")
            return Target(target.part, current._spreadsheet_text_nodes(item),
                          cell=cell, worksheet_part=target.worksheet_part, original_shared_index=index)
    tree, current_tree = original._tree(target.part), current._tree(target.part)

    def locate(node):
        if target.cell is not None:
            matched = sheet_nodes.get(node)
            if matched is None:
                raise FormaError("Структура перекладеного документа змінилася; зіставлення редактури небезпечне.")
            return matched
        # Excel may declare DrawingML prefixes only on a chart's rich text.
        namespaces = {key: value for key, value in node.nsmap.items() if key}
        matches = current_tree.xpath(tree.getpath(node), namespaces=namespaces)
        if (
            len(matches) != 1
            or not isinstance(matches[0], etree._Element)
            or matches[0].tag != node.tag
        ):
            raise FormaError(
                "Структура перекладеного документа змінилася; зіставлення редактури небезпечне."
            )
        return matches[0]

    return Target(
        target.part, [locate(n) for n in target.nodes], [locate(n) for n in target.markers],
        cell=cell if original.extraction_profile in XLSX_CELL_PROFILES and target.cell is not None else None,
        worksheet_part=target.worksheet_part, original_shared_index=target.original_shared_index,
    )


def _target_markup(document: OfficeDocument, target: Target) -> str:
    nodes = {node: index for index, node in enumerate(target.nodes)}
    markers = {node: index for index, node in enumerate(target.markers)}
    if target.part not in document._orders:
        document._orders[target.part] = {
            node: index for index, node in enumerate(document._tree(target.part).iter())
        }
    events = sorted([*nodes, *markers], key=document._orders[target.part].__getitem__)
    return "".join(
        f"<r{nodes[node]}>{escape(node.text or '')}</r{nodes[node]}>"
        if node in nodes
        else f"<k{markers[node]}/>"
        for node in events
    )


def _unique_destination(output: Path, folder: Path) -> Path:
    for number in range(1, 10000):
        suffix = "" if number == 1 else f"-{number}"
        candidate = folder / f"{output.stem}.reviewed{suffix}{output.suffix}"
        paths = [
            candidate,
            candidate.with_name(candidate.name + ".forma.json"),
            candidate.with_name(candidate.name + ".forma.html"),
        ]
        if not any(path.exists() for path in paths):
            return candidate
    raise FormaError("Не вдалося вибрати вільне ім’я для відредагованої копії.")


def export_reviewed_copy(
    source: Path,
    output: Path,
    report: Path,
    edits: dict[str, str],
    destination: Path | None = None,
    *,
    expected_report_fingerprint: str | None = None,
) -> TranslationResult:
    """Validate a report-bound edit and publish a separate native copy with reports.

    Source IDs are never interpreted as node indexes. The full reported source is
    matched by location + exact markup; output nodes follow verified XML paths.
    Unedited external text/style changes are preserved from the current output.
    """
    started = time.monotonic()
    source, output, report = Path(source), Path(output), Path(report)
    capability = get_format(source)
    if (
        capability is None or not capability.manual_export
        or output.suffix.lower() != source.suffix.lower()
    ):
        raise FormaError("Ручний експорт потребує підтримуваних файлів оригіналу й перекладу одного формату.")
    if source.resolve() == output.resolve():
        raise FormaError("Оригінал і переклад мають бути різними файлами.")
    if (
        not isinstance(edits, dict)
        or not edits
        or not all(isinstance(key, str) and isinstance(value, str) for key, value in edits.items())
    ):
        raise FormaError("Немає коректних змін для збереження у копії.")
    try:
        if not capability.office:
            from forma.documents.source_editor import export_source_copy

            return export_source_copy(source, output, report, edits,
                                      Path(destination) if destination else output.parent,
                                      expected_report_fingerprint, started)
        return _export(
            source,
            output,
            report,
            edits,
            Path(destination) if destination else output.parent,
            expected_report_fingerprint,
            started,
        )
    except (OSError, etree.LxmlError) as exc:
        raise FormaError(
            "Не вдалося створити відредаговану копію. Перевірте доступ до файлів."
        ) from exc


def _export(source, output, report, edits, folder, expected_report_fingerprint, started):
    from forma.documents.review import parse_report_data

    with report.open("rb") as stream:
        report_bytes = stream.read(MAX_REPORT_BYTES + 1)
    if len(report_bytes) > MAX_REPORT_BYTES:
        raise FormaError("Звіт завеликий для безпечного читання.")
    report_fingerprint = hashlib.sha256(report_bytes).hexdigest()
    if (
        expected_report_fingerprint is not None
        and expected_report_fingerprint != report_fingerprint
    ):
        raise FormaError("Звіт змінився після відкриття. Відкрийте його знову перед експортом.")
    try:
        metadata = json.loads(report_bytes)
    except (ValueError, UnicodeError, RecursionError):
        raise FormaError("Не вдалося прочитати звіт Forma.") from None
    previous, options = parse_report_data(metadata, report)
    saved_options = metadata["options"]
    for key in ("domain", "review", "auto_glossary", "glossary", "instructions", "memory_project_id", "uniform_repeats"):
        value = saved_options.get(key)
        if type(value) is type(getattr(options, key)) and (
            key != "glossary"
            or all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
        ):
            setattr(options, key, value)
    options.validate()
    if previous.engine not in {"forma-ooxml", "forma-corpus"}:
        raise FormaError("Цей звіт не підтримує ручний експорт Office.")
    if not set(edits) <= set(previous.translations):
        raise FormaError("Редактура містить фрагменти, яких немає в цьому звіті.")
    source_hash, output_hash = _fingerprint(source), _fingerprint(output)
    if metadata.get("source_sha256", source_hash) != source_hash:
        raise FormaError("Оригінал змінився після створення звіту.")
    original = OfficeDocument(source, extraction_profile=previous.extraction_profile)
    current = OfficeDocument(output, extraction_profile=previous.extraction_profile)
    if previous.extraction_profile == 4 and original.presentation_slides != current.presentation_slides:
        raise FormaError("Структура перекладеного документа змінилася; зіставлення редактури небезпечне.")
    if previous.extraction_profile in WORD_CHART_PROFILES and (
        original.chart_labels is None or not original.chart_labels.compatible_layout(current.chart_labels)
    ):
        raise FormaError("Структура перекладеного документа змінилася; зіставлення редактури небезпечне.")
    by_source = defaultdict(list)
    for segment in original.segments:
        by_source[(segment.location, segment.source)].append(segment)
    reported = [(segment.location, segment.source) for segment in previous.segments]
    # Before 0.5.0, text separated by tabs/breaks could be concatenated into a
    # false identifier and omitted. Accept only that precisely reproducible gap
    # in old reports; all reported segments still require exact unique matches.
    legacy_gaps = set(by_source) - set(reported)

    def legacy_omission(markup):
        if not re.search(r"<k\d+\s*/>", markup):
            return False
        collapsed = plain_text(re.sub(r"<k\d+\s*/>", "", markup)).strip()
        return any(
            start == 0 and end == len(collapsed) for start, end, _ in immutable_spans(collapsed)
        )

    if (
        len(set(reported)) != len(reported)
        or not set(reported) <= set(by_source)
        or any(not legacy_omission(markup) for _, markup in legacy_gaps)
        or any(len(matches) != 1 for matches in by_source.values())
    ):
        raise FormaError(
            "Оригінал не відповідає повному набору фрагментів звіту; редактуру не застосовано."
        )
    parts = {original.targets[segment.id].part for segment in original.segments}
    if source.suffix.lower() == ".xlsx":
        original_sheets = original._sheet_names(original._tree("xl/workbook.xml"))
        current_sheets = current._sheet_names(current._tree("xl/workbook.xml"))
        if original_sheets != current_sheets:
            raise FormaError("Змінилися аркуші книги; зіставлення редактури небезпечне.")
        # Shared-string nodes live outside worksheets. Verify their cell references
        # even when a worksheet has no inline-text targets of its own.
        parts.update(original_sheets)
        for part in original_sheets:
            if original._related_parts(part, "comments") != current._related_parts(
                part, "comments"
            ):
                raise FormaError("Змінилися посилання на примітки книги; редактуру не застосовано.")
    sheet_nodes, shared_cells, shared_items = {}, set(), []
    if original.extraction_profile in XLSX_CELL_PROFILES:
        for target in original.targets.values():
            if target.cell is None:
                continue
            parts.add(target.worksheet_part)
            sheet_nodes[target.cell] = None
            if target.original_shared_index is None:
                sheet_nodes.update(dict.fromkeys(target.nodes))
                sheet_nodes.update(dict.fromkeys(target.markers))
            else:
                shared_cells.add((target.worksheet_part, target.cell.get("r")))
    shared_part = "xl/sharedStrings.xml"
    for part in parts:
        if part == shared_part and original.extraction_profile in XLSX_CELL_PROFILES:
            # Per-use output appends rich-text clones. Original SI entries,
            # including values used by formula caches, must stay untouched.
            before = list(original._tree(part).iter(f"{{{S}}}si"))
            shared_items = list(current._tree(part).iter(f"{{{S}}}si")) if part in current.parts else []
            same = len(shared_items) >= len(before) and all(
                etree.tostring(left, method="c14n") == etree.tostring(right, method="c14n")
                for left, right in zip(before, shared_items, strict=False)
            )
        else:
            same = _same_shape(original, current, part, shared_cells, sheet_nodes)
        if not same:
            raise FormaError(
                "Структура перекладеного документа змінилася; збережіть редактуру в редакторі Office."
            )
    segments, targets, translations = [], {}, {}
    for old in previous.segments:
        segment = by_source[(old.location, old.source)][0]
        target = _locate_target(original, current, original.targets[segment.id], sheet_nodes, shared_items)
        present = _target_markup(current, target)
        if old.id in edits and parse_translation(old.source, present) != parse_translation(
            old.source, previous.translations[old.id]
        ):
            raise FormaError(
                "Редагований фрагмент у файлі вже змінився після звіту. Зміни не перезаписано."
            )
        segments.append(Segment(old.id, old.location, old.source, segment.context))
        targets[old.id] = target
        translations[old.id] = edits.get(old.id, present)
    segment_ids = set(previous.translations)
    issues = [
        issue
        for issue in previous.issues
        if issue.code not in REFERENCE_CODES
        and (issue.code not in SEGMENT_CHECK_CODES or issue.segment_id not in segment_ids)
    ]
    present_scope = {issue.code for issue in issues}
    issues.extend(
        issue for issue in current.issues
        if issue.code in {"chart_labels_preserved", "embedded_image_text"}
        and issue.code not in present_scope
    )
    for segment in segments:
        if segment.plain.strip() and not plain_text(translations[segment.id]).strip():
            raise FormaError("Переклад фрагмента не може бути порожнім.")
        issues.extend(translation_issues(segment, translations[segment.id], options))
    issues.extend(check_document_references(segments, translations))
    issues = [issue for issue in issues if issue.code != "pptx_text_fit"]
    # Estimate against source geometry/text, while exporting from the current copy.
    issues.extend(original.layout_issues({
        by_source[(old.location, old.source)][0].id: translations[old.id]
        for old in previous.segments
    }))
    if any(issue.severity == "error" for issue in issues):
        raise FormaError(
            "Експорт зупинено: перевірте числа, коди й форматування відредагованих фрагментів."
        )
    current.segments, current.targets = segments, targets
    folder.mkdir(parents=True, exist_ok=True)
    final = _unique_destination(output, folder)
    created = []
    with tempfile.TemporaryDirectory(prefix=".forma-edit-", dir=folder) as temporary:
        stage = Path(temporary) / final.name
        current.write(translations, stage)
        result = TranslationResult(
            source.resolve() if previous.preparation else source,
            stage,
            segments,
            translations,
            issues,
            engine=previous.engine,
            elapsed_seconds=time.monotonic() - started,
            usage_note="Ручна редактура без нових запитів до API.",
            memory_project_id=options.memory_project_id,
            source_sha256=source_hash,
            output_sha256=_fingerprint(stage),
            preparation=(
                {**previous.preparation, "prepared_source": str(source.resolve())}
                if previous.preparation else {}
            ),
              extraction_profile=previous.extraction_profile,
            translation_profile=dict(previous.translation_profile),
        )
        # Unknown legacy glossary provenance stays unknown. Manual edits never
        # become preferred memory entries without the separate explicit action.
        glossary = metadata.get("effective_glossary")
        if isinstance(glossary, dict) and all(
            isinstance(key, str) and isinstance(value, str) for key, value in glossary.items()
        ):
            result.effective_glossary = dict(glossary)
        automatic = metadata.get("automatic_glossary")
        if metadata.get("automatic_glossary_policy") == 2 and isinstance(automatic, dict) and all(
            isinstance(key, str) and isinstance(value, str) for key, value in automatic.items()
        ):
            result.automatic_glossary = dict(automatic)
        revision = metadata.get("memory_revision")
        if type(revision) is int and revision >= 0:
            result.memory_revision = revision
        references = metadata.get("memory_references", {})
        if options.memory_project_id and isinstance(references, dict):
            for sid, entry in references.items():
                if (
                    sid not in edits and sid in translations
                    and translations[sid] == previous.translations[sid]
                    and isinstance(entry, dict)
                    and type(entry.get("entry_id")) is int and entry["entry_id"] > 0
                    and type(entry.get("revision")) is int and entry["revision"] >= 0
                    and entry.get("status") in {"machine_final", "human_approved"}
                ):
                    result.memory_references[sid] = {
                        "entry_id": entry["entry_id"], "revision": entry["revision"],
                        "status": entry["status"], "kind": "manual_copy",
                    }
        model = metadata.get("model", "Невідома модель")
        write_translation_report(
            result, options, model if isinstance(model, str) else "Невідома модель",
            manual_copy=(final, report, list(edits)),
        )
        stage_report = result.report
        if (
            _fingerprint(source) != source_hash
            or _fingerprint(output) != output_hash
            or _fingerprint(report) != report_fingerprint
        ):
            raise FormaError("Вхідні файли змінилися під час експорту. Повторіть збереження копії.")
        stage_paths = [stage, stage_report, stage_report.with_suffix(".html")]
        try:
            for path in stage_paths:
                target = folder / path.name
                atomic_bytes(target, path.read_bytes(), overwrite=False)
                created.append(target)
        except OSError:
            for path in created:
                path.unlink(missing_ok=True)
            raise
        result.output = final
        result.report = final.with_name(final.name + ".forma.json")
        return result
