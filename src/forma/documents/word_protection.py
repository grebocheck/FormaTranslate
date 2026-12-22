"""Word visibility, numeric-only cells and checks on final XML."""
from __future__ import annotations

import re
from collections import defaultdict

from forma.core.models import FormaError
from forma.documents.ooxml import NS, A, W, parse_xml

_VALUE = f"{{{W}}}val"
_NUMERIC = re.compile(r"\s*\(?[+−-]?(?:\d|[ \u00a0\u202f])+,\d+(?:\s*%)?\)?\s*")
_TEXT = {f"{{{W}}}t", f"{{{A}}}t"}


def _enabled(node):
    return node is not None and node.get(_VALUE, "1").lower() not in {"false", "0", "off"}


def _hidden(properties):
    return properties is not None and any(
        _enabled(properties.find(f"{{{W}}}{tag}")) for tag in ("vanish", "webHidden")
    )


def _style_id(parent, path):
    node = parent.find(path, NS)
    return node.get(_VALUE) if node is not None else None


def _conditional_text(table, conditions):
    """Honor the table's enabled header, footer and edge-column styles."""
    look = table.find("w:tblPr/w:tblLook", NS)

    def enabled(name, bit, *, negative=False):
        if look is None:
            return True
        flag = look.get(f"{{{W}}}{name}")
        if flag is not None:
            return (flag.lower() in {"1", "true", "on"}) != negative
        try:
            return bool(int(look.get(_VALUE, ""), 16) & bit) != negative
        except ValueError:
            return True

    if ("wholeTable" in conditions
            or conditions & {"band1Horz", "band2Horz"} and enabled("noHBand", 512, negative=True)
            or conditions & {"band1Vert", "band2Vert"} and enabled("noVBand", 1024, negative=True)):
        # Exact banding depends on inherited stripe widths and merged cells.
        yield from table.iter(*_TEXT)
        return
    rows = [row for row in table.iter(f"{{{W}}}tr")
            if next(row.iterancestors(f"{{{W}}}tbl"), None) is table]
    for index, row in enumerate(rows):
        first = index == 0 and enabled("firstRow", 32)
        last = index == len(rows) - 1 and enabled("lastRow", 64)
        if (first and "firstRow" in conditions) or (last and "lastRow" in conditions):
            yield from row.iter(*_TEXT)
            continue
        cells = [cell for cell in row.iter(f"{{{W}}}tc")
                 if next(cell.iterancestors(f"{{{W}}}tr"), None) is row]
        for cell, key, flag, bit, north, south in (
            (0, "firstCol", "firstColumn", 128, "nwCell", "swCell"),
            (-1, "lastCol", "lastColumn", 256, "neCell", "seCell"),
        ):
            masked = key in conditions or first and north in conditions or last and south in conditions
            if cells and masked and enabled(flag, bit):
                yield from cells[cell].iter(*_TEXT)


def hidden_nodes(document, parts):
    """Resolve inherited run/paragraph visibility conservatively before extraction."""
    hidden_styles, descendants, default_styles = set(), {}, {}
    conditional_styles = defaultdict(set)
    defaults = False
    parts_with_styles = document._related_parts("word/document.xml", "styles")
    style_part = parts_with_styles[0] if len(parts_with_styles) == 1 else "word/styles.xml"
    if style_part in document.parts:
        styles = document._tree(style_part)
        defaults = _hidden(styles.find("w:docDefaults/w:rPrDefault/w:rPr", NS))
        for style in styles.iter(f"{{{W}}}style"):
            key = style.get(f"{{{W}}}styleId")
            if not key:
                continue
            if style.get(f"{{{W}}}default") in {"1", "true", "on"}:
                default_styles[style.get(f"{{{W}}}type")] = key
            descendants.setdefault(_style_id(style, "w:basedOn"), []).append(key)
            if _hidden(style.find("w:rPr", NS)):
                hidden_styles.add(key)
            if document.extraction_profile != 18:
                for condition in style.findall("w:tblStylePr", NS):
                    if _hidden(condition.find("w:rPr", NS)) or _enabled(condition.find("w:trPr/w:hidden", NS)):
                        conditional_styles[key].add(condition.get(f"{{{W}}}type", "wholeTable"))
        pending = list(hidden_styles)
        while pending:
            for child in descendants.get(pending.pop(), ()):
                if child not in hidden_styles:
                    hidden_styles.add(child)
                    pending.append(child)
        pending = list(conditional_styles)
        while pending:
            key = pending.pop()
            for child in descendants.get(key, ()):
                if not conditional_styles[key] <= conditional_styles[child]:
                    conditional_styles[child].update(conditional_styles[key])
                    pending.append(child)
    result = set()
    conditional = set()
    for part in parts:
        nodes = document._tree(part).iter(f"{{{W}}}r", f"{{{W}}}p", f"{{{W}}}tr", f"{{{W}}}tbl")
        for index, node in enumerate(nodes):
            if index % 1024 == 0:
                document.check_cancel()
            if node.tag == f"{{{W}}}r":
                omitted = defaults or _hidden(node.find("w:rPr", NS))
                if hidden_styles:
                    style = _style_id(node, "w:rPr/w:rStyle") or default_styles.get("character")
                    omitted = omitted or style in hidden_styles
            elif node.tag == f"{{{W}}}p":
                if not hidden_styles:
                    continue
                style = _style_id(node, "w:pPr/w:pStyle") or default_styles.get("paragraph")
                omitted = style in hidden_styles
            elif node.tag == f"{{{W}}}tbl":
                style = _style_id(node, "w:tblPr/w:tblStyle") or default_styles.get("table")
                omitted = style in hidden_styles
                if not omitted and style in conditional_styles:
                    conditional.update(_conditional_text(node, conditional_styles[style]))
            else:
                omitted = _enabled(node.find("w:trPr/w:hidden", NS))
            if omitted:
                result.update(node.iter(*_TEXT))
    return result | conditional, bool(conditional - result)


def localize_numeric_cells(document, editable):
    """Change decimal separators only in standalone, untranslated table numbers."""
    translated = {node for target in document.targets.values() for node in target.nodes}
    for part, tree in document.trees.items():
        for cell in tree.iter(f"{{{W}}}tc"):
            paragraphs = cell.findall("w:p", NS)
            if len(paragraphs) != 1 or any(
                child.tag not in {f"{{{W}}}tcPr", f"{{{W}}}p"} for child in cell
            ):
                continue
            # Fields, changes, drawings, tabs and other controls cannot be
            # interpreted as a single number by looking only at text nodes.
            paragraph = paragraphs[0]
            if any(child.tag not in {f"{{{W}}}pPr", f"{{{W}}}r"} for child in paragraph):
                continue
            runs = paragraph.findall("w:r", NS)
            if any(item.tag not in {f"{{{W}}}rPr", f"{{{W}}}t"} for run in runs for item in run):
                continue
            nodes = paragraph.findall("w:r/w:t", NS)
            if any(node in translated or node in document.hidden_nodes for node in nodes):
                continue
            if _NUMERIC.fullmatch("".join(node.text or "" for node in nodes)):
                for node in nodes:
                    if "," in (node.text or ""):
                        editable(part, node).text = node.text.replace(",", ".")


def verify_word_xml(document, staged, parsed, archive):
    """Check approved runs against serialized ZIP bytes before linking the result."""
    expected = {}
    for segment in document.segments:
        target = document.targets[segment.id]
        if target.chart_key:
            for part, node in document.chart_labels.groups[target.chart_key].nodes:
                if part in staged:
                    expected.setdefault(part, {})[document._orders[part][node]] = (
                        node.tag, parsed[segment.id]["r0"],
                    )
            continue
        if target.part not in staged:
            continue
        values = expected.setdefault(target.part, {})
        for index, node in enumerate(target.nodes):
            values[document._orders[target.part][node]] = (node.tag, parsed[segment.id][f"r{index}"])
    for part, values in expected.items():
        document.check_cancel()
        tree = parse_xml(archive.read(part))
        for position, node in enumerate(tree.iter()):
            if position in values and (node.tag, node.text or "") != values.pop(position):
                raise FormaError("Записаний текст Word не відповідає перевіреному перекладу.")
        if values:
            raise FormaError("Записаний текст Word не відповідає перевіреному перекладу.")
