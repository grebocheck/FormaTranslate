"""Excel chart labels and exact, local links to translated cell text."""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from forma.documents.ooxml import C15, A, C, R, S
from forma.documents.xlsx_protection import _MAX_COLUMN, _MAX_ROW, WorkbookProtection, _column

_X = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
_C = f"{{{C}}}"
_A = f"{{{A}}}"
_C15 = f"{{{C15}}}"
_ID = f"{{{R}}}id"
_TRUE = {"1", "true", "on"}
_ADDRESS = r"\$?([a-zA-Z]{1,3})\$?([1-9][0-9]{0,6})"
_REFERENCE = re.compile(r"(?:'((?:[^']|'')+)'|([\w.]+))!" + _ADDRESS + "(?::" + _ADDRESS + ")?")


def _number(value):
    return int(value) if value and len(value) <= 8 and value.isdecimal() else -1


def _visible_anchor(anchor, hidden):
    if any(node.get("hidden", "").lower() in _TRUE for node in anchor.iter(_X + "cNvPr")):
        return False
    if anchor.tag == _X + "absoluteAnchor":
        return True
    start, end = anchor.find(_X + "from"), anchor.find(_X + "to")
    if start is None or (anchor.tag == _X + "twoCellAnchor" and end is None):
        return False
    for axis, limit in (("row", _MAX_ROW), ("col", _MAX_COLUMN)):
        first = _number(start.findtext(_X + axis)) + 1
        last = first
        if end is not None:
            last = _number(end.findtext(_X + axis)) + 1
            if last > first and end.findtext(_X + axis + "Off", "0") == "0":
                last -= 1
        if not 1 <= first <= last <= limit:
            return False
        if not hidden:
            continue
        # A chart may span hidden rows or columns and still be visible. Test
        # only the extent of this object, never the values of cells below it.
        if axis == "row":
            if len(hidden.rows) >= last - first + 1 and all(
                row in hidden.rows for row in range(first, last + 1)
            ):
                return False
        else:
            for top, bottom, left, right in sorted(hidden.areas):
                if top == 1 and bottom == _MAX_ROW:
                    while first in hidden.columns:
                        first += 1
                    if left <= first <= right:
                        first = right + 1
            if first > last or all(col in hidden.columns for col in range(first, last + 1)):
                return False
    return True


def _visible_parts(document, sheets, protection):
    visible, blocked = set(), set()
    for sheet in sheets:
        for rid, drawing in document._relationships(sheet, "drawing"):
            targets = dict(document._relationships(drawing, "chart"))
            if not targets:
                continue
            if sheet in protection.hidden_parts or not any(
                node.get(_ID) == rid for node in document._tree(sheet).iter(f"{{{S}}}drawing")
            ):
                blocked.update(targets.values())
                continue
            for anchor in document._tree(drawing).getroot():
                for chart in anchor.iter(_C + "chart"):
                    part = targets.get(chart.get(_ID))
                    if part:
                        shown = _visible_anchor(anchor, protection.hidden.get(sheet))
                        (visible if shown else blocked).add(part)
    return visible - blocked


def _static(node):
    for parent in node.iterancestors():
        if parent.tag in {_C + "extLst", _C + "strRef", _C + "numRef", _A + "fld"}:
            return False
        deleted = parent.find(_C + "delete")
        if deleted is not None and deleted.get("val", "1").lower() in _TRUE:
            return False
    return True


class ExcelCharts:
    """Index only actual cache points, even for references to a whole column."""

    def __init__(self, document, sheets, protection):
        self.parts = {
            part for part in document.parts
            if re.fullmatch(r"xl/charts/[^/]+\.xml", part)
            and document._tree(part).getroot().tag == _C + "chartSpace"
        }
        self.visible = _visible_parts(document, sheets, protection) & self.parts
        self._sheets = {name.casefold(): part for part, name in sheets.items()}
        self._points = defaultdict(list)
        self.active = self.visible != self.parts - protection.hidden_parts
        for part in self.visible:
            tree = document._tree(part)
            for ref in tree.iter(_C + "strRef", _C15 + "dlblFTEntry"):
                if ref.tag == _C + "strRef":
                    self._link(part, ref.findtext(_C + "f"), ref.find(_C + "strCache"))
                else:
                    self._link(part, ref.findtext(_C15 + "f"), ref.find(_C15 + "dlblFieldTableCache"))
            if next(self._literals(tree), None) is not None or any(
                not _static(node) for node in tree.iter(_A + "t")
            ):
                self.active = True
        self.active |= bool(self._points)

    def _link(self, part, formula, cache):
        match = _REFERENCE.fullmatch(formula.strip()) if formula and cache is not None else None
        if not match:
            return
        quoted, name, col, row, end_col, end_row = match.groups()
        sheet = self._sheets.get((name or quoted.replace("''", "'")).casefold())
        top, left = int(row), _column(col)
        bottom, right = int(end_row or row), _column(end_col or col)
        if (not sheet or not top <= bottom <= _MAX_ROW or not left <= right <= _MAX_COLUMN
                or top != bottom and left != right):
            return
        size = max(bottom - top, right - left) + 1
        count = cache.find(_C + "ptCount")
        if count is not None and _number(count.get("val")) != size:
            return
        for point in cache.iterchildren(_C + "pt"):
            index = _number(point.get("idx"))
            value = point.find(_C + "v")
            if value is not None and 0 <= index < size:
                position = top + index if top != bottom else top, left + index if left != right else left
                self._points[sheet, position].append((part, value))

    def linked_points(self, target):
        key = target.worksheet_part, WorkbookProtection._position(target.cell.get("r", ""))
        original = "".join(node.text or "" for node in target.nodes)
        for part, point in self._points.get(key, ()):
            if point.text == original:
                yield part, point

    @staticmethod
    def _literals(tree):
        for node in tree.iter(_C + "v"):
            parent = node.getparent()
            if parent.tag == _C + "tx" and parent.find(_C + "strRef") is None:
                if _static(node):
                    yield node
            elif (parent.tag == _C + "pt" and parent.getparent().tag == _C + "strLit"
                  and _static(node)):
                yield node

    def extract(self, document, part):
        if part not in self.visible:
            return
        tree = document._tree(part)
        for index, paragraph in enumerate(tree.iter(_A + "p"), 1):
            nodes = [node for node in paragraph.iter(_A + "t") if _static(node)]
            document._add(part, f"{Path(part).stem} · напис {index}", nodes)
        for index, node in enumerate(self._literals(tree), 1):
            document._add(part, f"{Path(part).stem} · напис даних {index}", [node])
