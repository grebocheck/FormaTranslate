"""Exclude hidden Excel resources, structured headers and text-sensitive inputs."""
from __future__ import annotations

import re
from collections import defaultdict

from forma.core.models import Issue
from forma.documents.ooxml import S

_CELL = re.compile(r"\$?([A-Z]{1,3})\$?([1-9]\d{0,6})", re.I)
_REFERENCE = re.compile(
    r"(?<![\w.])(?:(?:'((?:[^']|'')+)'|([\w.]+))!)?"
    r"(\$?[A-Z]{1,3}\$?[1-9]\d{0,6}(?::\$?[A-Z]{1,3}\$?[1-9]\d{0,6})?"
    r"|\$?[A-Z]{1,3}:\$?[A-Z]{1,3}|\$?[1-9]\d{0,6}:\$?[1-9]\d{0,6})(?![\w.(])",
    re.I,
)
_TEXT_TEST = re.compile(
    r'[=<>"]|\b(?:[A-Z]*IFS?|[VHX]?LOOKUP|X?MATCH|EXACT|FIND|SEARCH|SWITCH|FILTER|'
    r'INDIRECT|OFFSET|SUBSTITUTE|REPLACE|LEFT|RIGHT|MID|LEN|UPPER|LOWER|TRIM|REGEX\w*)\s*\(', re.I,
)
_MAX_ROW, _MAX_COLUMN = 1048576, 16384
_ZERO = re.compile(r"0+(?:\.0+)?")


def _column(letters):
    value = 0
    for char in letters.upper():
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def _rectangle(address):
    if len(address) > 40:
        return None
    start, _, end = address.replace("$", "").partition(":")
    if start.isalpha() and end.isalpha():
        left, right = sorted((_column(start), _column(end)))
        return 1, _MAX_ROW, left, right
    if start.isdecimal() and end.isdecimal():
        top, bottom = sorted((int(start), int(end)))
        return top, bottom, 1, _MAX_COLUMN
    left, right = _CELL.fullmatch(start), _CELL.fullmatch(end or start)
    if not left or not right:
        return None
    rows = int(left[2]), int(right[2])
    columns = _column(left[1]), _column(right[1])
    return min(rows), max(rows), min(columns), max(columns)


def _hidden(element):
    return element.get("hidden", "").lower() in {"1", "true", "on"}


def _hidden_formats(document):
    """Excel's three separators with no display sections hide even text values."""
    parts = document._related_parts("xl/workbook.xml", "styles")
    part = parts[0] if len(parts) == 1 else "xl/styles.xml"
    if part not in document.parts:
        return set()
    styles = document._tree(part)
    invisible = {
        node.get("numFmtId") for node in styles.iter(f"{{{S}}}numFmt")
        if node.get("formatCode", "").strip() == ";;;"
    }
    return {
        str(index) for index, node in enumerate(styles.findall(f"{{{S}}}cellXfs/{{{S}}}xf"))
        if node.get("numFmtId") in invisible
    }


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
        elif len(self.areas) >= 256:
            # Keep scanning bounded for thousands of distinct lookup ranges.
            # Protect all text on this sheet if dependencies become too complex.
            self.areas = {(1, _MAX_ROW, 1, _MAX_COLUMN)}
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
        self.inputs = defaultdict(_Ranges)
        self.tables = {}
        self.aliases = {}
        self.hidden_formats = _hidden_formats(document)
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
        definitions = {
            node.get("name", "").casefold(): node.text or ""
            for node in workbook.iter(f"{{{S}}}definedName")
        }
        for part in sheets:
            # A hidden sheet can still have formulas that use visible inputs.
            for index, formula in enumerate(document._tree(part).iter(f"{{{S}}}f")):
                if index % 1024 == 0:
                    document.check_cancel()
                self._formula(part, formula, names, definitions)
        self._follow_aliases()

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
            for cell in document._tree(part).iter(f"{{{S}}}c"):
                if cell.get("t") not in {"s", "inlineStr"} and part not in self.hidden:
                    continue
                position = self._position(cell.get("r", ""))
                if part in self.hidden and self.hidden[part].contains(position):
                    self.excluded.add(cell)
                elif cell.get("t") in {"s", "inlineStr"}:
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
        for row in tree.iter(f"{{{S}}}row"):
            if _hidden(row) or _ZERO.fullmatch(row.get("ht", "")):
                if not row.get("r", "").isdecimal():
                    self.hidden_parts.add(part)
                    return
                number = int(row.get("r"))
                self.hidden[part].add((number, number, 1, _MAX_COLUMN))
        for column in tree.iter(f"{{{S}}}col"):
            if _hidden(column) or _ZERO.fullmatch(column.get("width", "")):
                self.hidden[part].add((1, _MAX_ROW, int(column.get("min", "1")),
                                       int(column.get("max", str(_MAX_COLUMN)))))
        if self.hidden_formats:
            for cell in tree.iter(f"{{{S}}}c"):
                if cell.get("s", "0") in self.hidden_formats:
                    position = self._position(cell.get("r", ""))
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

    def _formula(self, part, node, names, definitions):
        formula = node.text or ""
        if not _TEXT_TEST.search(formula):
            alias = _REFERENCE.fullmatch(formula.strip())
            if alias:
                address = self._position(node.getparent().get("r", ""))
                reference = self._position(alias[3])
                owner = self._owner(part, alias, names)
                if address and reference and owner:
                    self.aliases[part, address] = owner, reference
            return
        # Preserve operands, not string constants that happen to look like
        # references. INDIRECT with a literal address is a special case.
        expression = re.sub(r'"(?:[^"]|"")*"', '""', formula)
        literal = list(re.finditer(r'\bINDIRECT\s*\(\s*"([^"]+)"\s*[,)]', formula, re.I))
        for match in literal:
            self._references(part, match[1], names)
        if (len(literal) < len(re.findall(r'\bINDIRECT\s*\(', expression, re.I))
                or re.search(r'\bOFFSET\s*\(', expression, re.I)):
            # The actual address may be computed from other cells at runtime.
            # Preserve local text rather than guessing a single operand.
            self.inputs[part].add((1, _MAX_ROW, 1, _MAX_COLUMN))
        if definitions or self.tables:
            for identifier in set(re.findall(r"[\w.]+", expression.casefold())):
                if identifier in definitions:
                    self._references(part, definitions[identifier], names)
                if identifier in self.tables:
                    owner, bounds = self.tables[identifier]
                    self.inputs[owner].add(bounds)
        if "[@" in expression:
            # An unqualified structured reference belongs to the current table.
            for owner, bounds in self.tables.values():
                if owner == part:
                    self.inputs[owner].add(bounds)
        shared = _rectangle(node.get("ref", "")) if node.get("t") == "shared" else None
        self._references(part, expression, names, shared)

    def _references(self, part, expression, names, shared=None):
        for match in _REFERENCE.finditer(expression):
            owner = self._owner(part, match, names)
            bounds = _rectangle(match[3])
            if owner and bounds:
                if shared:
                    # Include relative operands of follower formulas whose XML
                    # contains only the group ID. Avoid expanding the range.
                    top, bottom, left, right = bounds
                    bounds = (top, bottom + shared[1] - shared[0],
                              left, right + shared[3] - shared[2])
                self.inputs[owner].add(bounds)

    @staticmethod
    def _owner(part, match, names):
        sheet = (match[1] or match[2] or "").replace("''", "'")
        return names.get(sheet.casefold()) if sheet else part

    def _follow_aliases(self):
        """Follow plain references behind comparisons without chasing cycles."""
        pending = [
            (part, position) for part, position in self.aliases
            if part in self.inputs and self.inputs[part].contains(position)
        ]
        while pending:
            target = self.aliases.pop(pending.pop(), None)
            if target is not None:
                part, position = target
                self.inputs[part].singles.add(position)
                if target in self.aliases:
                    pending.append(target)
        self.aliases.clear()

    @staticmethod
    def _position(address):
        match = _CELL.fullmatch(address)
        return (int(match[2]), _column(match[1])) if match else None

    def hidden_comment(self, part, address):
        return part in self.hidden and self.hidden[part].contains(self._position(address))
