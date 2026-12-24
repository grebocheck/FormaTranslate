"""Exclude hidden Excel resources, structured headers and text-sensitive inputs."""
from __future__ import annotations

import re
from bisect import bisect_left
from collections import defaultdict
from functools import lru_cache

from forma.core.models import Issue
from forma.documents.ooxml import S

_CELL = re.compile(r"\$?([A-Z]{1,3})\$?([1-9]\d{0,6})", re.I)
_REFERENCE = re.compile(
    r"(?<![\w.])(?:(?:'((?:[^']|'')+)'|([\w.]+))!)?"
    r"(\$?[A-Z]{1,3}\$?[1-9]\d{0,6}(?::\$?[A-Z]{1,3}\$?[1-9]\d{0,6})?"
    r"|\$?[A-Z]{1,3}:\$?[A-Z]{1,3}|\$?[1-9]\d{0,6}:\$?[1-9]\d{0,6})(?![\w.(])",
    re.I,
)
_IDENTIFIER = re.compile(
    r"(?<![\w.])(?:(?:'((?:[^']|'')+)'|([\w.]+))!)?([\w.]+)(?![\w.(])"
)
_TEXT_TEST = re.compile(
    r'\b(?:[A-Z]*IFS?|[VHX]?LOOKUP|X?MATCH|EXACT|FIND|SEARCH|SWITCH|FILTER|'
    r'INDIRECT|OFFSET|SUBSTITUTE|REPLACE|LEFT|RIGHT|MID|LEN|UPPER|LOWER|TRIM|REGEX\w*)\s*\(', re.I,
)
_DYNAMIC = re.compile(r"\b(?:INDIRECT|OFFSET)\s*\(", re.I)
_QUOTED = re.compile(r'"(?:[^"]|"")*"')
_MAX_ROW, _MAX_COLUMN = 1048576, 16384
_SHEET = (1, _MAX_ROW, 1, _MAX_COLUMN)
_ZERO = re.compile(r"0+(?:\.0+)?")


def _text_test(text):
    # The common case is a reference or arithmetic without any function.
    return ('"' in text or "=" in text or "<" in text or ">" in text
            or "(" in text and _TEXT_TEST.search(text))


@lru_cache(maxsize=1024)
def _column(letters):
    value = 0
    for char in letters.upper():
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def _rectangle(address):
    if len(address) > 40:
        return None
    start, _, end = address.replace("$", "").partition(":")
    if not end:
        match = _CELL.fullmatch(start)
        if match:
            row, col = int(match[2]), _column(match[1])
            return row, row, col, col
        return None
    if start.isalpha() and end.isalpha():
        left, right = sorted((_column(start), _column(end)))
        return 1, _MAX_ROW, left, right
    if start.isdecimal() and end.isdecimal():
        top, bottom = sorted((int(start), int(end)))
        return top, bottom, 1, _MAX_COLUMN
    left, right = _CELL.fullmatch(start), _CELL.fullmatch(end)
    if not left or not right:
        return None
    rows = int(left[2]), int(right[2])
    columns = _column(left[1]), _column(right[1])
    return min(rows), max(rows), min(columns), max(columns)


def _hidden(element):
    return element.get("hidden", "").lower() in {"1", "true", "on"}


def _hides_text(code):
    """A fourth number-format section replaces text unless it displays the value."""
    section = 0
    quoted = False
    escaped = False
    for char in code:
        if escaped:
            escaped = False
        elif char == '"':
            quoted = not quoted
        elif not quoted:
            if char in "\\_*":
                escaped = True
            elif char == ";":
                section += 1
            elif section == 3 and char == "@":
                return False
    return section == 3


def _hidden_formats(document, legacy):
    parts = document._related_parts("xl/workbook.xml", "styles")
    part = parts[0] if len(parts) == 1 else "xl/styles.xml"
    if part not in document.parts:
        return set(), False
    styles = document._tree(part)
    invisible = set()
    extended = False
    for node in styles.iter(f"{{{S}}}numFmt"):
        code = node.get("formatCode", "").strip()
        if code == ";;;":
            invisible.add(node.get("numFmtId"))
        elif not legacy and _hides_text(code):
            invisible.add(node.get("numFmtId"))
            extended = True
    return {
        str(index) for index, node in enumerate(styles.findall(f"{{{S}}}cellXfs/{{{S}}}xf"))
        if node.get("numFmtId") in invisible
    }, extended


class _Ranges:
    """Keep whole columns/rows compact, including lookup ranges on other sheets."""

    def __init__(self):
        self.singles = set()
        self.rows = set()
        self.columns = set()
        self.areas = set()

    def add(self, rectangle):
        top, bottom, left, right = rectangle
        if top == bottom and left == right:
            self.singles.add((top, left))
        elif top == bottom and left == 1 and right == _MAX_COLUMN:
            self.rows.add(top)
        elif left == right and top == 1 and bottom == _MAX_ROW:
            self.columns.add(left)
        elif rectangle in self.areas or _SHEET in self.areas:
            return
        elif len(self.areas) >= 256:
            # Keep scanning bounded for thousands of distinct lookup ranges.
            # Protect all text on this sheet if dependencies become too complex.
            self.areas = {_SHEET}
        else:
            self.areas.add(rectangle)

    def contains(self, position):
        if not position:
            return bool(self.singles or self.areas or self.rows or self.columns)
        row, col = position
        return row in self.rows or col in self.columns or position in self.singles or any(
            top <= row <= bottom and left <= col <= right
            for top, bottom, left, right in self.areas
        )


class WorkbookProtection:
    def __init__(self, document, workbook, sheet_names, sheets):
        self.hidden_parts = set()
        self.hidden = defaultdict(_Ranges)
        self.headers = defaultdict(_Ranges)
        self.tables = {}
        # An explicit v19 projection is only used to reopen a historical report.
        self.legacy = document.extraction_profile == 19
        self.hidden_formats, self.extended = _hidden_formats(document, self.legacy)
        self.excluded = set()
        self.issues = []
        names = {name.casefold(): part for part, name in sheet_names.items()}
        for node in workbook.iter(f"{{{S}}}sheet"):
            if node.get("state") in {"hidden", "veryHidden"}:
                part = names.get(node.get("name", "").casefold())
                if part:
                    self.hidden_parts.add(part)
                else:
                    # Missing relationships must not promote unbound sheets to visible.
                    self.hidden_parts.update(set(sheets) - set(sheet_names))

        for part in sheets:
            tree = document._tree(part)
            if part not in self.hidden_parts:
                self._visibility(part, tree)
                for table in document._related_parts(part, "table"):
                    self._header(part, document._tree(table).getroot())
        dependencies = _FormulaInputs(document, workbook, sheets, names, self.tables, self.legacy)
        self.inputs = dependencies.inputs
        self.extended |= dependencies.extended
        del dependencies  # Release formula nodes and range indexes before collecting excluded cells.

        hidden = bool(self.hidden_parts or self.hidden)
        headers, inputs = False, False
        for part in sheets:
            document.check_cancel()
            if part in self.hidden_parts or part in self.hidden:
                # A drawing or cached chart may depend on a hidden area. No
                # source data or anchors are rewritten on the retained sheet.
                for drawing in document._related_parts(part, "drawing"):
                    self.hidden_parts.add(drawing)
                    self.hidden_parts.update(document._related_parts(drawing, "chart"))
            if part in self.hidden_parts:
                self.hidden_parts.update(document._related_parts(part, "comments"))
                continue
            if part not in self.hidden and part not in self.headers and part not in self.inputs:
                continue
            formula = f"{{{S}}}f"
            for index, cell in enumerate(document._tree(part).iter(f"{{{S}}}c")):
                if index % 4096 == 0:
                    document.check_cancel()
                text_cell = cell.get("t") in {"s", "inlineStr"}
                # Profiles protecting a hidden sheet already exclude formula
                # results and empty numeric cells from all neighboring context.
                if not text_cell and (part not in self.hidden or not len(cell) or cell[0].tag == formula):
                    continue
                position = self._position(cell.get("r", ""))
                if part in self.hidden and self.hidden[part].contains(position):
                    self.excluded.add(cell)
                elif text_cell:
                    if part in self.headers and self.headers[part].contains(position):
                        self.excluded.add(cell)
                        headers = True
                    if part in self.inputs and self.inputs[part].contains(position):
                        self.excluded.add(cell)
                        inputs = True

        self.has_hidden = hidden
        if headers:
            self.issues.append(Issue(
                "xlsx_table_headers_preserved",
                "Заголовки таблиць XLSX збережено для сумісності зі структурованими посиланнями.",
                severity="info",
            ))
        if inputs:
            self.issues.append(Issue(
                "xlsx_formula_inputs_preserved",
                "Текстові дані, від яких можуть залежати формули XLSX, збережено. Перевірте результати обчислень.",
                severity="info",
            ))
        self.active = hidden or headers or inputs

    def _visibility(self, part, tree):
        default = tree.find(f"{{{S}}}sheetFormatPr")
        if default is not None and default.get("zeroHeight") in {"1", "true"}:
            self.hidden_parts.add(part)
            return
        inherited = _Ranges()
        for row in tree.iter(f"{{{S}}}row"):
            hidden = _hidden(row) or _ZERO.fullmatch(row.get("ht", ""))
            if hidden or not self.legacy and row.get("s") in self.hidden_formats:
                if not row.get("r", "").isdecimal():
                    self.hidden_parts.add(part)
                    return
                number = int(row.get("r"))
                region = self.hidden[part] if hidden else inherited
                region.add((number, number, 1, _MAX_COLUMN))
        for column in tree.iter(f"{{{S}}}col"):
            hidden = _hidden(column) or _ZERO.fullmatch(column.get("width", ""))
            if hidden or not self.legacy and column.get("style") in self.hidden_formats:
                region = self.hidden[part] if hidden else inherited
                region.add((1, _MAX_ROW, int(column.get("min", "1")),
                            int(column.get("max", str(_MAX_COLUMN)))))
        if self.hidden_formats:
            self.extended |= inherited.contains(None)
            for cell in tree.iter(f"{{{S}}}c"):
                position = self._position(cell.get("r", ""))
                if cell.get("s", "0") in self.hidden_formats or (
                    cell.get("s") is None and inherited.contains(position)
                ):
                    if position is None:
                        self.hidden_parts.add(part)
                        return
                    row, col = position
                    self.hidden[part].add((row, row, col, col))

    def _header(self, part, table):
        count = int(table.get("headerRowCount", "1"))
        bounds = _rectangle(table.get("ref", ""))
        if bounds:
            for attr in ("name", "displayName"):
                if table.get(attr):
                    self.tables[table.get(attr).casefold()] = (part, bounds)
        if count and bounds:
            top, bottom, left, right = bounds
            self.headers[part].add((top, min(bottom, top + count - 1), left, right))

    @staticmethod
    def _position(address):
        match = _CELL.fullmatch(address)
        return (int(match[2]), _column(match[1])) if match else None

    def hidden_comment(self, part, address):
        return part in self.hidden and self.hidden[part].contains(self._position(address))


class _FormulaInputs:
    """Follow operands of text tests through formulas and names, once per dependency."""

    def __init__(self, document, workbook, sheets, names, tables, legacy):
        self.legacy = legacy
        self.extended = False
        self.names = names
        self.tables = tables
        self.inputs = defaultdict(_Ranges)
        self.pending = []
        self.formulas = defaultdict(dict)
        self.shared = {}
        self.processed_names = set()
        self.processed_ranges = set()
        self.indexes = {}
        self.definitions = {}
        # Bound the coordinate cache to this workbook, never its formulas or text.
        self.rectangle = lru_cache(maxsize=4096)(_rectangle)
        owners = [names.get(node.get("name", "").casefold()) for node in workbook.iter(f"{{{S}}}sheet")]
        for node in workbook.iter(f"{{{S}}}definedName"):
            scope = node.get("localSheetId", "")
            owner = owners[int(scope)] if not legacy and scope.isdecimal() and int(scope) < len(owners) else None
            self.definitions[owner, node.get("name", "").casefold()] = node
        self.identifiers = {name for _, name in self.definitions} | set(tables)
        for part in sheets:
            # Even a hidden worksheet may consume an input on a visible one.
            for index, node in enumerate(document._tree(part).iter(f"{{{S}}}f")):
                if index % 1024 == 0:
                    document.check_cancel()
                text = node.text or ""
                if node.get("t") == "shared" and text:
                    self.shared[part, node.get("si")] = node
                if _text_test(text):
                    self.pending.append((part, node))
                else:
                    if legacy:
                        alias = _REFERENCE.fullmatch(text.strip())
                        if not alias or not _CELL.fullmatch(alias[3]):
                            continue
                    position = WorkbookProtection._position(node.getparent().get("r", ""))
                    if position:
                        self.formulas[part][position] = node

        count = 0
        while self.pending:
            if count % 1024 == 0:
                document.check_cancel()
            count += 1
            part, node = self.pending.pop()
            if node.get("t") == "shared":
                node = self.shared.pop((part, node.get("si")), None)
                if node is None:
                    continue
            self._formula(part, node)

    def _formula(self, part, node):
        formula = node.text or ""
        if not _text_test(formula):
            alias = _REFERENCE.fullmatch(formula.strip())
            if alias and _CELL.fullmatch(alias[3]) and (self.legacy or node.get("t") != "shared"):
                self._references(part, formula)
                return
            self.extended = True
        # Preserve operands, not string constants that look like references.
        expression = _QUOTED.sub('""', formula) if '"' in formula else formula
        if "(" in formula and _DYNAMIC.search(formula):
            literal = list(re.finditer(r'\bINDIRECT\s*\(\s*"([^"]+)"\s*[,)]', formula, re.I))
            for match in literal:
                self._references(part, match[1])
            if (len(literal) < len(re.findall(r'\bINDIRECT\s*\(', expression, re.I))
                    or re.search(r'\bOFFSET\s*\(', expression, re.I)):
                self._protect(part, _SHEET)
        if self.identifiers and self._may_reference_name(expression):
            if self.legacy:
                identifiers = ((part, value) for value in re.findall(r"[\w.]+", expression.casefold()))
            else:
                identifiers = ((self._owner(part, m), m[3].casefold()) for m in _IDENTIFIER.finditer(expression))
            for owner, identifier in identifiers:
                if not owner:
                    continue
                key = owner, identifier
                definition = self.definitions.get(key, self.definitions.get((None, identifier)))
                if definition is not None and key not in self.processed_names:
                    self.processed_names.add(key)
                    if self.legacy:
                        self._references(owner, definition.text or "")
                    else:
                        self.extended = True
                        self.pending.append((owner, definition))
                if identifier in self.tables:
                    self._protect(*self.tables[identifier])
        if self.legacy and "[@" in expression:
            for owner, bounds in self.tables.values():
                if owner == part:
                    self._protect(owner, bounds)
        elif not self.legacy and "[" in expression:
            # Unqualified column references such as [Status] belong to the host table.
            position = WorkbookProtection._position(node.getparent().get("r", ""))
            self.extended = True
            for owner, bounds in self.tables.values():
                top, bottom, left, right = bounds
                if owner == part and position and top <= position[0] <= bottom and left <= position[1] <= right:
                    self._protect(owner, bounds)
        shared = _rectangle(node.get("ref", "")) if node.get("t") == "shared" else None
        self._references(part, expression, shared)

    def _may_reference_name(self, expression):
        # Print ranges are often the only defined names in a large workbook.
        # Skip identifier tokenization only if a match is impossible. For many
        # names use the original single pass, not one scan per name.
        if len(self.identifiers) > 16:
            return True
        folded = expression.casefold()
        return any(name in folded for name in self.identifiers)

    def _references(self, part, expression, shared=None):
        for match in _REFERENCE.finditer(expression):
            owner = self._owner(part, match)
            bounds = self.rectangle(match[3])
            if owner and bounds:
                if shared:
                    # Include relative operands of follower formulas whose XML
                    # contains only the group ID. Avoid expanding the range.
                    top, bottom, left, right = bounds
                    bounds = (top, bottom + shared[1] - shared[0],
                              left, right + shared[3] - shared[2])
                self._protect(owner, bounds)

    def _owner(self, part, match):
        sheet = match[1] or match[2]
        return self.names.get(sheet.replace("''", "'").casefold()) if sheet else part

    def _protect(self, part, bounds):
        """Visit only existing formulas, never materialize all cells of a reference."""
        ranges = self.inputs[part]
        if _SHEET in ranges.areas and bounds[1] <= _MAX_ROW and bounds[3] <= _MAX_COLUMN:
            # Every formula was queued when this sheet became fully protected.
            return
        ranges.add(bounds)
        formulas = self.formulas.get(part)
        if not formulas:
            return
        top, bottom, left, right = bounds
        if top == bottom and left == right:
            node = formulas.pop((top, left), None)
            if node is not None:
                self.pending.append((part, node))
            return
        if _SHEET in self.inputs[part].areas:
            self.pending.extend((part, node) for node in formulas.values())
            formulas.clear()
            self.indexes.pop((part, True), None)
            self.indexes.pop((part, False), None)
            return
        if (part, bounds) in self.processed_ranges:
            return
        self.processed_ranges.add((part, bounds))
        # Index by the shorter dimension, so an entire column only visits
        # that column's formulas. Unrelated calculations remain translatable.
        by_column = right - left < bottom - top
        key = part, by_column
        if key not in self.indexes:
            self.indexes[key] = sorted((col, row) for row, col in formulas) if by_column else sorted(formulas)
        positions = self.indexes[key]
        first, last = ((left, top), (right, bottom)) if by_column else ((top, left), (bottom, right))
        for index in range(bisect_left(positions, first), len(positions)):
            point = positions[index]
            if point > last:
                break
            if first[1] <= point[1] <= last[1]:
                node = formulas.pop(point[::-1] if by_column else point, None)
                if node is not None:
                    self.pending.append((part, node))
