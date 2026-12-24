"""Surgical OOXML editing: untouched ZIP members retain their original bytes."""

from __future__ import annotations

import io
import os
import posixpath
import re
import tempfile
import zlib
from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import BadZipFile, ZipFile

from lxml import etree

from forma.core.formats import (
    WORD_CHART_PROFILES,
    WORD_HIDDEN_PROFILES,
    XLSX_CELL_PROFILES,
    XLSX_PROTECTED_PROFILES,
    get_format,
)
from forma.core.models import ISSUE_EXPLANATIONS, FormaError, Issue, Segment, plain_text
from forma.translation.quality import immutable_spans

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
C15 = "http://schemas.microsoft.com/office/drawing/2012/chart"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
NS = {"w": W, "a": A, "s": S}
MAX_UNPACKED = 512 * 1024 * 1024
MAX_XML = 64 * 1024 * 1024
RASTER_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}


def parse_xml(data: bytes) -> etree._ElementTree:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, remove_blank_text=False)
    tree = etree.parse(io.BytesIO(data), parser)
    if tree.docinfo.doctype:
        raise FormaError("XML із DTD не підтримується.")
    return tree


def tag_name(element: etree._Element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


@dataclass
class Target:
    part: str
    nodes: list[etree._Element]
    markers: list[etree._Element] = field(default_factory=list)
    cell: etree._Element | None = None
    worksheet_part: str | None = None
    original_shared_index: int | None = None
    chart_key: str = ""


class _ZipParts(Mapping):
    """Read a member on demand without retaining expanded media in memory."""

    def __init__(self, path, infos, check_cancel):
        self.path, self.infos, self.check_cancel = path, {info.filename: info for info in infos}, check_cancel
        self.signature = self._signature()
        self._reader = None

    @contextmanager
    def reading(self, archive=None):
        """Reuse one central-directory parse during a bounded operation."""
        if self._reader is not None:
            yield self._reader
            return
        reader = archive if archive is not None else ZipFile(self.path)
        self._reader = reader
        try:
            self.check()
            yield reader
        finally:
            self._reader = None
            if archive is None:
                reader.close()

    def _signature(self):
        info = self.path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def check(self):
        self.check_cancel()
        if self._signature() != self.signature:
            raise FormaError("Оригінал змінився під час читання. Повторіть переклад.")

    def __iter__(self):
        return iter(self.infos)

    def __len__(self):
        return len(self.infos)

    def __contains__(self, name):
        return name in self.infos

    def __getitem__(self, name):
        info = self.infos[name]
        self.check()
        with self.reading() as archive:
            data = archive.read(info)
        self.check()
        return data

    def items(self):
        with self.reading():
            for name in self:
                yield name, self[name]


class OfficeDocument:
    engine = "forma-ooxml"

    def __init__(self, path: Path, *, extraction_profile: int | None = None, check_cancel=lambda: None):
        self.path = Path(path)
        self.check_cancel = check_cancel
        self.check_cancel()
        self.parts: Mapping[str, bytes] = {}
        self.trees: dict[str, etree._ElementTree] = {}
        self._orders: dict[str, dict] = {}
        self.segments: list[Segment] = []
        self.targets: dict[str, Target] = {}
        self.issues: list[Issue] = []
        suffix = self.path.suffix.lower()
        capability = get_format(self.path)
        if capability is None or not capability.office:
            raise FormaError("Цей рушій підтримує DOCX, XLSX і PPTX.")
        allowed_profiles = capability.extraction_profiles + ((2,) if suffix == ".docx" else ())
        if extraction_profile is not None and (type(extraction_profile) is not int or extraction_profile not in allowed_profiles):
            raise ValueError("Unsupported document extraction profile")
        # DOCX profile 2 was historically treated as profile 1. Preserve that
        # legacy projection; all newly registered adapters use their own profile.
        self.extraction_profile = extraction_profile or {".pptx": 4, ".xlsx": 2, ".docx": 3}[suffix]
        if suffix == ".docx" and self.extraction_profile == 2:
            self.extraction_profile = 1
        self._protect_office = extraction_profile in (None, *WORD_HIDDEN_PROFILES, *XLSX_PROTECTED_PROFILES)
        self._read_excel_charts = extraction_profile in (None, 22)
        self.excel_charts = None
        self.hidden_nodes = set()
        self.chart_labels = None
        try:
            with ZipFile(self.path) as archive:
                infos = archive.infolist()
                if sum(x.file_size for x in infos) > MAX_UNPACKED or len(infos) > 20000:
                    raise FormaError(
                        "Документ завеликий для безпечного розпакування (ліміт 512 МБ)."
                    )
                if len({x.filename for x in infos}) != len(infos):
                    raise FormaError("Документ містить дублікати частин ZIP.")
                self.infos = infos
                self.zip_comment = archive.comment
                if any(x.flag_bits & 1 for x in infos):
                    raise FormaError("Файл пошкоджений, зашифрований або не є документом Office.")
                self.parts = _ZipParts(self.path, infos, self.check_cancel)
        except (BadZipFile, RuntimeError) as exc:
            raise FormaError("Файл пошкоджений, зашифрований або не є документом Office.") from exc
        if "[Content_Types].xml" not in self.parts:
            raise FormaError("У файлі відсутня структура Office Open XML.")
        if any(name.startswith("_xmlsignatures/") for name in self.parts):
            raise FormaError(
                "Документ має цифровий підпис. Для перекладу створіть непідписану копію."
            )
        try:
            with self.parts.reading():
                self._extract()
        except etree.XMLSyntaxError as exc:
            raise FormaError("У документі знайдено некоректний XML.") from exc
        except (BadZipFile, RuntimeError) as exc:
            raise FormaError("Файл пошкоджений, зашифрований або не є документом Office.") from exc

    def _tree(self, part: str) -> etree._ElementTree:
        self.check_cancel()
        if part not in self.trees:
            if self.parts.infos[part].file_size > MAX_XML:
                raise FormaError(f"XML-частина документа завелика: {part}")
            self.trees[part] = parse_xml(self.parts[part])
        return self.trees[part]

    def _add(
        self,
        part: str,
        location: str,
        nodes: list,
        markers: list | None = None,
        *,
        context: str = "",
        cell: etree._Element | None = None,
        worksheet_part: str | None = None,
        original_shared_index: int | None = None,
        chart_key: str = "",
    ) -> None:
        self.check_cancel()
        if not nodes or not any(c.isalpha() for n in nodes for c in (n.text or "")):
            return
        # Use the same protected-value rules as translation validation. Uppercase
        # descriptive labels such as IN-SERVICE are words, not equipment codes.
        marker_nodes = markers or []
        node_ids = {id(n): i for i, n in enumerate(nodes)}
        marker_ids = {id(n): i for i, n in enumerate(marker_nodes)}
        if part not in self._orders:
            self._orders[part] = {n: i for i, n in enumerate(self._tree(part).iter())}
        order = self._orders[part]
        events = sorted([*nodes, *marker_nodes], key=lambda n: order[n])
        source = "".join(
            f"<r{node_ids[id(n)]}>{escape(n.text or '')}</r{node_ids[id(n)]}>"
            if id(n) in node_ids
            else f"<k{marker_ids[id(n)]}/>"
            for n in events
        )
        # Tabs/breaks separate a TOC heading from its page number. Joining only
        # text runs turned e.g. ДОДАТКИ + tab + 40 into the false code ДОДАТКИ40.
        plain = plain_text(source).strip()
        if any(start == 0 and end == len(plain) for start, end, _ in immutable_spans(plain)):
            return
        sid = f"{part}#{len(self.segments)}"
        if self.extraction_profile in XLSX_CELL_PROFILES:
            sid = f"xlsx-v{self.extraction_profile}:" + sid
        elif self.extraction_profile in WORD_HIDDEN_PROFILES:
            sid = f"docx-v{self.extraction_profile}:" + sid
        elif self.extraction_profile == 4:
            sid = "pptx-v4:" + sid
        self.segments.append(Segment(sid, location, source, context))
        self.targets[sid] = Target(part, nodes, marker_nodes, cell, worksheet_part, original_shared_index, chart_key)

    def _extract(self) -> None:
        if self.extraction_profile == 4:
            from forma.documents.pptx import extract_presentation

            extract_presentation(self)
        elif self.path.suffix.lower() == ".docx":
            if "word/document.xml" not in self.parts:
                raise FormaError("У DOCX відсутня основна частина документа.")
            chart_data_labels = False
            chart_parts = []
            word_parts = [
                part for part in self.parts
                if re.fullmatch(r"word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml", part)
            ]
            if self._protect_office:
                from forma.documents.word_protection import hidden_nodes

                self.hidden_nodes, conditional = hidden_nodes(self, word_parts)
                if self.hidden_nodes:
                    self.extraction_profile = 20 if conditional or self.extraction_profile == 20 else 18
                    self._hidden_content_issue()
            word_parts = set(word_parts)
            for part in self.parts:
                if part in word_parts:
                    self._word(part)
                elif re.fullmatch(r"word/(charts|diagrams)/[^/]+\.xml", part):
                    self._drawing(part)
                    if part.startswith("word/charts/"):
                        chart_parts.append(part)
                        if self.extraction_profile == 1 and self._chart_data_labels(part):
                            chart_data_labels = True
            if self.extraction_profile in WORD_CHART_PROFILES:
                from forma.documents.charts import ChartLabels

                self.chart_labels = ChartLabels(self, chart_parts)
                chart_data_labels = self.chart_labels.unsupported
                if not self.chart_labels.groups and self.extraction_profile == 3:
                    # Keep legacy checkpoints/identities for documents whose
                    # translatable surface did not expand.
                    self.extraction_profile = 1
                for index, group in enumerate(self.chart_labels.groups.values(), 1):
                    part, node = group.nodes[0]
                    self._add(part, f"{Path(part).stem} · напис даних {index}", [node],
                              context=self.chart_labels.context(group),
                              chart_key=group.key)
            if chart_data_labels:
                self.issues.append(Issue(
                    "chart_labels_preserved",
                    "Деякі підписи вбудованих діаграм збережено без перекладу. Перевірте назви рядів і категорій у Word.",
                ))
            if any(part.startswith("word/media/") and Path(part).suffix.lower() in RASTER_IMAGE_SUFFIXES
                   for part in self.parts):
                self.issues.append(Issue(
                    "embedded_image_text",
                    "Текст усередині вбудованих зображень не перекладається автоматично. Якщо зображення містять написи, перевірте їх окремо.",
                    severity="info",
                ))
        else:
            self._excel()
        for i, segment in enumerate(self.segments):
            if segment.context:
                continue
            neighbors = self.segments[max(0, i - 1) : i] + self.segments[i + 1 : i + 2]
            # ZIP part boundaries and shared-string storage order are not reading order.
            segment.context = "\n".join(
                n.plain[:700]
                for n in neighbors
                if self.targets[n.id].part == self.targets[segment.id].part
            )

    def _chart_data_labels(self, part: str) -> bool:
        # DrawingML a:t is already extracted. Chart string caches/direct series
        # names need different handling, including their source workbook. Report
        # that boundary without treating numeric caches or identifiers as prose.
        for node in self._tree(part).iter(f"{{{C}}}v"):
            parent = node.getparent()
            if parent is None:
                continue
            container = parent.getparent()
            if not (parent.tag == f"{{{C}}}tx" or (
                parent.tag == f"{{{C}}}pt" and container is not None
                and container.tag == f"{{{C}}}strCache"
            )):
                continue
            value = (node.text or "").strip()
            if any(character.isalpha() for character in value) and not any(
                start == 0 and end == len(value) for start, end, _ in immutable_spans(value)
            ):
                return True
        return False

    def _hidden_content_issue(self):
        self.issues.append(Issue(
            "office_hidden_preserved",
            "Прихований вміст Office виключено з перекладу та контексту.",
            severity="info",
        ))

    def _word(self, part: str) -> None:
        tree = self._tree(part)
        if etree.QName(tree.getroot()).namespace != W:
            raise FormaError(
                "Strict OOXML поки не підтримується. Збережіть копію як звичайний DOCX."
            )
        text_fields = {"TOC", "TOA", "REF", "HYPERLINK", "INDEX"}
        field_stack = []
        protected = set()
        for node in tree.iter():
            if node.tag == f"{{{W}}}fldChar":
                kind = node.get(f"{{{W}}}fldCharType")
                if kind == "begin":
                    field_stack.append({"instruction": "", "result": False})
                elif kind == "separate" and field_stack:
                    field_stack[-1]["result"] = True
                elif kind == "end" and field_stack:
                    field_stack.pop()
            elif node.tag == f"{{{W}}}instrText" and field_stack:
                field_stack[-1]["instruction"] += node.text or ""
            if node.tag == f"{{{W}}}t" and any(
                not field["result"]
                or not field["instruction"].strip()
                or field["instruction"].strip().split()[0].upper() not in text_fields
                for field in field_stack
            ):
                protected.add(node)
        if protected:
            self.issues.append(
                Issue(
                    "fields_preserved",
                    "Коди полів і номери сторінок збережено; видимий текст змісту та посилань перекладається.",
                    severity="info",
                )
            )
        if tree.find(".//w:ins", NS) is not None or tree.find(".//w:del", NS) is not None:
            self.issues.append(
                Issue(
                    "tracked_changes",
                    ISSUE_EXPLANATIONS["tracked_changes"],
                    severity="info",
                )
            )
        table_contexts = self._word_table_contexts(tree)
        for index, paragraph in enumerate(tree.iter(f"{{{W}}}p"), 1):
            nodes, markers = [], []
            for node in paragraph.iter():
                nearest = next(node.iterancestors(f"{{{W}}}p"), None)
                if node is paragraph or nearest is not paragraph:
                    continue
                if node.tag == f"{{{W}}}t":
                    if node in self.hidden_nodes:
                        markers.append(node)
                        continue
                    if node in protected or any(
                        a.tag == f"{{{W}}}del"
                        or (
                            a.tag == f"{{{W}}}fldSimple"
                            and (a.get(f"{{{W}}}instr", "").strip().split() or [""])[0].upper()
                            not in text_fields
                        )
                        for a in node.iterancestors()
                    ):
                        continue
                    nodes.append(node)
                elif node.tag in {
                    f"{{{W}}}{name}"
                    for name in ("tab", "br", "cr", "footnoteReference", "endnoteReference", "sym")
                }:
                    markers.append(node)
            cell = next(paragraph.iterancestors(f"{{{W}}}tc"), None)
            self._add(
                part,
                f"{Path(part).stem} · абзац {index}",
                nodes,
                markers,
                context=table_contexts.get(cell, ""),
            )
        self._drawing(part)

    def _word_table_contexts(self, tree: etree._ElementTree) -> dict:
        contexts = {}
        for table in tree.iter(f"{{{W}}}tbl"):
            rows = [
                row
                for row in table.iter(f"{{{W}}}tr")
                if next(row.iterancestors(f"{{{W}}}tbl"), None) is table
            ]
            first_row = ""
            for row_index, row in enumerate(rows, 1):
                cells = [
                    cell
                    for cell in row.iter(f"{{{W}}}tc")
                    if next(cell.iterancestors(f"{{{W}}}tr"), None) is row
                ]
                values = []
                for cell in cells:
                    text = " ".join(
                        "".join(
                            n.text or ""
                            for n in paragraph.iter(f"{{{W}}}t")
                            if next(n.iterancestors(f"{{{W}}}tc"), None) is cell
                            and n not in self.hidden_nodes
                            and next(n.iterancestors(f"{{{W}}}p"), None) is paragraph
                            and not any(a.tag == f"{{{W}}}del" for a in n.iterancestors())
                        )
                        for paragraph in cell.iter(f"{{{W}}}p")
                        if next(paragraph.iterancestors(f"{{{W}}}tc"), None) is cell
                    )
                    values.append(" ".join(text.split())[:160])
                row_text = " | ".join(values)[:1000]
                if row_index == 1:
                    first_row = row_text
                for cell_index, cell in enumerate(cells, 1):
                    lines = [f"Table row {row_index}, cell {cell_index}: {row_text}"]
                    if row_index > 1 and first_row:
                        lines.append(f"Table first row: {first_row}")
                    contexts[cell] = "\n".join(lines)
        return contexts

    def _drawing(self, part: str) -> None:
        for index, paragraph in enumerate(self._tree(part).iter(f"{{{A}}}p"), 1):
            self._add(part, f"{Path(part).stem} · напис {index}",
                      [node for node in paragraph.iter(f"{{{A}}}t") if node not in self.hidden_nodes])

    def _excel(self) -> None:
        if "xl/workbook.xml" not in self.parts:
            raise FormaError("У XLSX відсутня книга.")
        workbook = self._tree("xl/workbook.xml")
        if etree.QName(workbook.getroot()).namespace != S:
            raise FormaError(
                "Strict OOXML поки не підтримується. Збережіть копію як звичайний XLSX."
            )
        sheet_names = self._sheet_names(workbook)
        sheets = [
            part for part in self.parts
            if part in sheet_names or re.fullmatch(r"xl/worksheets/sheet\d+\.xml", part)
        ]
        protection = None
        if self._protect_office:
            from forma.documents.xlsx_protection import WorkbookProtection

            protection = WorkbookProtection(self, workbook, sheet_names, sheets)
            if self._read_excel_charts and any(part.startswith("xl/charts/") for part in self.parts):
                from forma.documents.xlsx_charts import ExcelCharts

                self.excel_charts = ExcelCharts(self, sheet_names, protection)
                if self.excel_charts.active:
                    self.extraction_profile = 22
            if protection.active:
                if self.extraction_profile != 22:
                    self.extraction_profile = 21 if protection.extended or self.extraction_profile == 21 else 19
                if protection.has_hidden:
                    self._hidden_content_issue()
                self.issues.extend(protection.issues)
        per_cell = self.extraction_profile in XLSX_CELL_PROFILES
        shared_part = "xl/sharedStrings.xml"
        shared_items = (
            list(self._tree(shared_part).iter(f"{{{S}}}si")) if shared_part in self.parts else []
        )
        shared_values = [
            "".join(n.text or "" for n in self._spreadsheet_text_nodes(item))
            for item in shared_items
        ]
        shared_locations: dict[int, list[str]] = {}
        shared_contexts: dict[int, dict[str, list[str]]] = {}
        comment_sheets: dict[str, str] = {}
        comment_owners = {}
        for part in sheets:
            if not protection or part not in protection.hidden_parts:
                tree = self._tree(part)
                name = sheet_names.get(part, Path(part).stem)
                for comment_part in self._related_parts(part, "comments"):
                    comment_sheets[comment_part] = name
                    comment_owners[comment_part] = part
                contexts = self._sheet_contexts(
                    tree, name, shared_values, protection.excluded if protection else ()
                )
                for cell, context in contexts.items():
                    address = f"{name}!{cell.get('r', '?')}"
                    if cell.get("t") == "inlineStr":
                        inline = cell.find(f"{{{S}}}is")
                        if inline is not None:
                            self._add(
                                part,
                                address,
                                self._spreadsheet_text_nodes(inline),
                                context=context,
                                cell=cell if per_cell else None,
                                worksheet_part=part if per_cell else None,
                            )
                    elif cell.get("t") == "s":
                        index = self._shared_index(cell, shared_values)
                        if per_cell:
                            self._add(
                                shared_part,
                                address,
                                self._spreadsheet_text_nodes(shared_items[index]),
                                context=context,
                                cell=cell,
                                worksheet_part=part,
                                original_shared_index=index,
                            )
                            continue
                        shared_locations.setdefault(index, []).append(address)
                        examples = shared_contexts.setdefault(index, {}).setdefault(part, [])
                        if len(examples) < 3:
                            examples.append(context)
        for index, item in enumerate(shared_items):
            locations = shared_locations.get(index)
            if locations:
                # Show distinct worksheets first, then other uses of the same shared string.
                groups = list(shared_contexts[index].values())
                examples = [group[i] for i in range(3) for group in groups if len(group) > i][:3]
                self._add(
                    shared_part,
                    ", ".join(locations[:4]),
                    self._spreadsheet_text_nodes(item),
                    context="\n\n".join(examples)[:3000],
                    original_shared_index=index,
                )
        for part in self.parts:
            if self.excel_charts and part in self.excel_charts.parts:
                self.excel_charts.extract(self, part)
                continue
            if protection and part in protection.hidden_parts:
                continue
            if re.fullmatch(r"xl/(drawings|charts)/[^/]+\.xml", part):
                self._drawing(part)
            elif part in comment_sheets or re.fullmatch(
                r"xl/(?:comments[^/]*|comments/[^/]+)\.xml", part
            ):
                for comment in self._tree(part).iter(f"{{{S}}}comment"):
                    address = comment.get("ref", "")
                    if protection and protection.hidden_comment(comment_owners.get(part), address):
                        continue
                    sheet = comment_sheets.get(part, "")
                    self._add(
                        part,
                        f"Примітка {sheet + '!' if sheet else ''}{address}",
                        self._spreadsheet_text_nodes(comment),
                        context=f"Worksheet: {sheet}; comment on cell {address}" if sheet else "",
                    )
        self.issues.append(
            Issue(
                "sheet_names_preserved",
                "Назви аркушів, формули та числа збережено. Текстові кеші діаграм оновлюються лише за перевіреними посиланнями на перекладені комірки."
                if self.extraction_profile == 22 else
                "Назви аркушів, формули, числові комірки та кеші діаграм залишено без змін.",
                severity="info",
            )
        )

    def _related_parts(self, part: str, relationship_type: str) -> list[str]:
        return [target for _, target in self._relationships(part, relationship_type)]

    def _relationships(self, part: str, relationship_type: str):
        directory, filename = posixpath.split(part)
        relationships = f"{directory}/_rels/{filename}.rels"
        if relationships not in self.parts:
            return
        for relation in self._tree(relationships).getroot():
            if relation.get("TargetMode") == "External" or not relation.get("Type", "").endswith(
                f"/{relationship_type}"
            ):
                continue
            target = relation.get("Target", "")
            resolved = posixpath.normpath(
                target.lstrip("/") if target.startswith("/") else f"{directory}/{target}"
            )
            if resolved in self.parts:
                yield relation.get("Id"), resolved

    def _sheet_names(self, workbook: etree._ElementTree) -> dict[str, str]:
        relationships = "xl/_rels/workbook.xml.rels"
        if relationships not in self.parts:
            return {}
        targets = {}
        for relation in self._tree(relationships).getroot():
            if relation.get("TargetMode") == "External" or not relation.get("Type", "").endswith(
                "/worksheet"
            ):
                continue
            target = relation.get("Target", "")
            part = posixpath.normpath(
                target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            )
            if part in self.parts:
                targets[relation.get("Id")] = part
        return {
            targets[sheet.get(f"{{{R}}}id")]: sheet.get("name", "Аркуш")
            for sheet in workbook.iter(f"{{{S}}}sheet")
            if sheet.get(f"{{{R}}}id") in targets
        }

    @staticmethod
    def _spreadsheet_text_nodes(element: etree._Element) -> list:
        return [
            node
            for node in element.iter(f"{{{S}}}t")
            if not any(a.tag == f"{{{S}}}rPh" for a in node.iterancestors())
        ]

    @staticmethod
    def _shared_index(cell: etree._Element, values: list[str]) -> int:
        try:
            index = int(cell.findtext(f"{{{S}}}v", ""))
            if not 0 <= index < len(values):
                raise ValueError
        except ValueError as exc:
            raise FormaError(
                f"Пошкоджене посилання на текст у комірці {cell.get('r', '?')} XLSX."
            ) from exc
        return index

    def _sheet_contexts(
        self, tree: etree._ElementTree, name: str, shared_values: list[str], excluded=()
    ) -> dict:
        rows, columns, displays = {}, {}, {}
        coordinates, contexts = {}, {}
        protected = self.extraction_profile in XLSX_PROTECTED_PROFILES
        formula, value_tag = f"{{{S}}}f", f"{{{S}}}v"
        for index, cell in enumerate(tree.iter(f"{{{S}}}c")):
            if index % 4096 == 0:
                self.check_cancel()
            if cell in excluded:
                continue
            kind = cell.get("t")
            text_cell = kind in {"s", "inlineStr"}
            if not text_cell and not len(cell):
                continue
            # A formula usually comes first. Preserve the same exclusion for
            # unusual child order, without an XPath lookup per numeric cell.
            has_formula = (protected or text_cell) and len(cell) and (
                cell[0].tag == formula or len(cell) > 1 and cell.find(formula) is not None
            )
            if protected and has_formula:
                continue
            if text_cell and not has_formula:
                contexts[cell] = ""
            if kind == "s":
                value = shared_values[self._shared_index(cell, shared_values)]
            elif kind == "inlineStr":
                value = "".join(n.text or "" for n in self._spreadsheet_text_nodes(cell))
            else:
                value = cell.findtext(value_tag, "")
            if not value:
                continue
            address = cell.get("r", "")
            match = re.fullmatch(r"([A-Z]+)([1-9]\d*)", address)
            if not match:
                continue
            displays[cell] = f"{address}={value[:160]}"
            column, row = match.groups()
            col_index = 0
            for letter in column:
                col_index = col_index * 26 + ord(letter) - ord("A") + 1
            coordinates[cell] = (int(row), col_index)
            rows.setdefault(int(row), []).append(cell)
            columns.setdefault(col_index, []).append(cell)
        positions = {}
        for groups, coordinate in ((rows, 1), (columns, 0)):
            for cells in groups.values():
                cells.sort(key=lambda cell: coordinates[cell][coordinate])
                for i, cell in enumerate(cells):
                    if cell in contexts:
                        positions[cell, coordinate] = i
        # The first pass retained just the text targets in document order.
        for cell in contexts:
            lines = [f"Worksheet: {name}; cell {cell.get('r', '?')}"]
            if cell in coordinates:
                row, column = coordinates[cell]
                for label, cells, coordinate in (
                    ("Same row", rows[row], 1),
                    ("Same column", columns[column], 0),
                ):
                    i = positions[cell, coordinate]
                    selected = sorted({0, 1, i - 2, i - 1, i + 1, i + 2} - {i})
                    values = [displays[cells[j]] for j in selected if 0 <= j < len(cells)]
                    if values:
                        lines.append(f"{label}: " + " | ".join(values)[:1000])
            contexts[cell] = "\n".join(lines)
        return contexts

    def layout_issues(self, translations: dict[str, str]) -> list[Issue]:
        """Presentation fit estimates are warnings, independent of text validation."""
        if self.extraction_profile != 4:
            return []
        from forma.documents.pptx import layout_issues

        return layout_issues(self, translations)

    def validate_package(self) -> None:
        """Check every member before paid work, without retaining expanded media."""
        try:
            with self.parts.reading() as archive:
                for info in self.infos:
                    self.parts.check()
                    with archive.open(info) as member:
                        while member.read(1024 * 1024):
                            self.check_cancel()
                self.parts.check()
        except (BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
            raise FormaError("Файл пошкоджений, зашифрований або не є документом Office.") from exc

    def write(
        self, translations: dict[str, str], output: Path, *, decimal_comma_to_point: bool = False
    ) -> None:
        from forma.translation.quality import parse_translation

        if output.resolve() == self.path.resolve():
            raise FormaError("Результат має зберігатися в окремий файл.")
        if set(translations) != {s.id for s in self.segments}:
            raise FormaError("Експорт зупинено: переклад містить не всі фрагменти.")
        # Validate the whole result before changing any XML nodes.
        parsed = {s.id: parse_translation(s.source, translations[s.id]) for s in self.segments}
        # Stage copies so shared prototypes and a second export from this same
        # document remain independent of earlier translations/cloned SI entries.
        staged, staged_nodes = {}, {}

        def editable(part, node):
            if part not in staged:
                tree = self._tree(part)
                staged[part] = deepcopy(tree)
                staged_nodes[part] = list(staged[part].iter())
                if part not in self._orders:
                    self._orders[part] = {item: index for index, item in enumerate(tree.iter())}
            return staged_nodes[part][self._orders[part][node]]

        def replace_text(node, text):
            node.text = text
            if text != text.strip():
                node.set(XML_SPACE, "preserve")

        clones = {}
        chart_replacements = {}
        shared_items = None
        shared_anchor = None
        for segment in self.segments:
            target = self.targets[segment.id]
            values = tuple(parsed[segment.id][f"r{index}"] for index in range(len(target.nodes)))
            if target.chart_key:
                chart_replacements[target.chart_key] = values[0]
                for part, node in self.chart_labels.groups[target.chart_key].nodes:
                    if values[0] != (node.text or ""):
                        replace_text(editable(part, node), values[0])
                continue
            if values == tuple(node.text or "" for node in target.nodes):
                continue
            if self.excel_charts and target.cell is not None:
                for part, node in self.excel_charts.linked_points(target):
                    replace_text(editable(part, node), "".join(values))
            if target.original_shared_index is not None and target.cell is not None:
                if shared_items is None:
                    shared_items = list(self._tree(target.part).iter(f"{{{S}}}si"))
                key = target.original_shared_index, values
                if key not in clones:
                    root = editable(target.part, self._tree(target.part).getroot())
                    clone = deepcopy(shared_items[target.original_shared_index])
                    for node, text in zip(self._spreadsheet_text_nodes(clone), values, strict=True):
                        replace_text(node, text)
                    if not clones:
                        last = next(node for node in reversed(root) if node.tag == f"{{{S}}}si")
                        shared_anchor = last.getnext()
                    clones[key] = len(shared_items) + len(clones)
                    if shared_anchor is None:
                        root.append(clone)
                    else:
                        shared_anchor.addprevious(clone)
                    if "uniqueCount" in root.attrib:
                        root.set("uniqueCount", str(len(shared_items) + len(clones)))
                cell = editable(target.worksheet_part, target.cell)
                cell.find(f"{{{S}}}v").text = str(clones[key])
                continue
            for index, node in enumerate(target.nodes):
                text = values[index]
                if text != (node.text or ""):
                    replace_text(editable(target.part, node), text)
        if decimal_comma_to_point and self.path.suffix.lower() == ".docx":
            from forma.documents.word_protection import localize_numeric_cells

            localize_numeric_cells(self, editable)
        chart_workbooks = self.chart_labels.write_workbooks(chart_replacements) if self.chart_labels else {}
        output.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".forma-", dir=output.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w+b") as stream, ZipFile(self.path) as original, self.parts.reading(original), ZipFile(stream, "w") as archive:
                self.parts.check()
                archive.comment = self.zip_comment
                for info in self.infos:
                    self.parts.check()
                    data = chart_workbooks.get(info.filename)
                    if info.filename in staged:
                        raw = self.parts[info.filename]
                        data = etree.tostring(
                            staged[info.filename], encoding="UTF-8",
                            xml_declaration=raw.lstrip().startswith(b"<?xml"),
                            standalone=self.trees[info.filename].docinfo.standalone,
                        )
                    if data is not None:
                        archive.writestr(deepcopy(info), data)
                    else:
                        with original.open(info.filename) as source, archive.open(deepcopy(info), "w") as destination:
                            while chunk := source.read(1024 * 1024):
                                self.check_cancel()
                                destination.write(chunk)
                self.parts.check()
                archive.close()
                stream.flush()
                os.fsync(stream.fileno())
            if staged and self.path.suffix.lower() == ".docx":
                from forma.documents.word_protection import verify_word_xml

                with ZipFile(temporary) as saved:
                    verify_word_xml(self, staged, parsed, saved)
            self.parts.check()
            os.link(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
