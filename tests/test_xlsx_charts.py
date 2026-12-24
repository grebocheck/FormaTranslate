"""Only attached visible chart labels and verified cell mirrors may change."""
from __future__ import annotations

from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.series import SeriesLabel
from support import FakeProvider, local_settings

from forma.core.models import Options
from forma.documents.comparison import office_signature
from forma.documents.editor import export_reviewed_copy
from forma.documents.ooxml import C15, A, C, OfficeDocument
from forma.documents.review import load_report
from forma.translation.engine import TranslationEngine

CHART = "xl/charts/chart1.xml"
DRAWING = "xl/drawings/drawing1.xml"
X = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
REF = "'Bob''s floor'!$A$1:$A$3"


def _chart(path, *, visibility="visible", formula=REF, points=3, literal=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "Bob's floor"
    for row in (("Heat meter", 2), ("Item", 7), ("PRIVATE cell", 3)):
        sheet.append(row)
    sheet["C1"] = "=B1+B2"
    sheet.row_dimensions[3].hidden = True
    if visibility == "sheet":
        sheet.sheet_state = "hidden"
        book.create_sheet("Other")["A1"] = "Public"
    if visibility in {"collapsed", "partial"}:
        sheet.column_dimensions.group("D", "G", hidden=True)
    chart = BarChart()
    chart.title = "Value"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=3))
    chart.series[0].tx = SeriesLabel(v="sensor")
    sheet.add_chart(chart, "D1")
    book.save(path)
    with ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    drawing = etree.fromstring(parts[DRAWING])
    anchor = drawing[0]
    if visibility == "shape":
        anchor.find(".//" + X + "cNvPr").set("hidden", "1")
    if visibility in {"collapsed", "partial"}:
        anchor.tag = X + "twoCellAnchor"
        anchor.remove(anchor.find(X + "ext"))
        end = etree.fromstring(etree.tostring(anchor.find(X + "from")))
        end.tag = X + "to"
        end.find(X + "col").text = "7" if visibility == "collapsed" else "8"
        end.find(X + "row").text = "5"
        anchor.insert(1, end)
    parts[DRAWING] = etree.tostring(drawing)
    tree = etree.fromstring(parts[CHART])
    series = tree.find(f".//{{{C}}}ser")
    cat = etree.Element(f"{{{C}}}cat")
    series.find(f"{{{C}}}val").addprevious(cat)
    if literal:
        data = etree.SubElement(cat, f"{{{C}}}strLit")
        values = ["Current clause", "Static", "Other"]
    else:
        ref = etree.SubElement(cat, f"{{{C}}}strRef")
        etree.SubElement(ref, f"{{{C}}}f").text = formula
        data = etree.SubElement(ref, f"{{{C}}}strCache")
        values = ["Heat meter", "PRIVATE stale", "PRIVATE cell"]
    etree.SubElement(data, f"{{{C}}}ptCount", val=str(points))
    for i, text in enumerate(values):
        point = etree.SubElement(data, f"{{{C}}}pt", idx=str(i))
        etree.SubElement(point, f"{{{C}}}v").text = text
    ext = etree.SubElement(etree.SubElement(tree, f"{{{C}}}extLst"), f"{{{C}}}ext", uri="test")
    entry = etree.SubElement(ext, f"{{{C15}}}dlblFTEntry")
    etree.SubElement(entry, f"{{{C15}}}f").text = "'Bob''s floor'!A2"
    fields = etree.SubElement(entry, f"{{{C15}}}dlblFieldTableCache")
    field = etree.SubElement(fields, f"{{{C}}}pt", idx="0")
    etree.SubElement(field, f"{{{C}}}v").text = "Item"
    parts[CHART] = etree.tostring(tree)
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        for name, raw in parts.items():
            archive.writestr(name, raw)


def _values(path):
    with ZipFile(path) as archive:
        root = etree.fromstring(archive.read(CHART))
    return [node.text for node in root.iter(f"{{{C}}}v")]


def test_chart_labels_references_context_and_review(tmp_path):
    source = tmp_path / "book.xlsx"
    _chart(source, visibility="partial")
    provider = FakeProvider()
    result = TranslationEngine(local_settings(), provider=provider).translate(
        source, tmp_path, Options("en", "uk")
    )
    assert load_report(result.report)[0].extraction_profile == 22
    assert "PRIVATE" not in str(provider.calls)
    assert sorted(segment.plain for segment in result.segments) == ["Heat meter", "Item", "Value", "sensor"]
    assert _values(result.output) == [
        "датчик", "Лічильник тепла", "PRIVATE stale", "PRIVATE cell", "Елемент",
    ]
    chart = load_workbook(result.output).active._charts[0]
    assert chart.title.tx.rich.p[0].r[0].t == "Значення"
    assert chart.series[0].cat.strRef.f == REF
    assert office_signature(source)["parts"] == office_signature(result.output)["parts"]
    segment = next(item for item in result.segments if item.plain == "Heat meter")
    edited = export_reviewed_copy(source, result.output, result.report, {segment.id: "<r0>Облік тепла</r0>"})
    assert _values(edited.output)[1] == load_workbook(edited.output).active["A1"].value == "Облік тепла"
    assert _values(result.output)[1] == "Лічильник тепла"


@pytest.mark.parametrize("visibility", ["shape", "sheet", "collapsed"])
def test_hidden_charts_never_enter_requests(tmp_path, visibility):
    source = tmp_path / "book.xlsx"
    _chart(source, visibility=visibility)
    document = OfficeDocument(source)
    assert not any(CHART in segment.id for segment in document.segments)
    assert all("sensor" not in segment.context for segment in document.segments)
    output = tmp_path / "out.xlsx"
    document.write({s.id: s.source.replace("Heat meter", "Meter") for s in document.segments}, output)
    with ZipFile(source) as original, ZipFile(output) as saved:
        assert original.read(CHART) == saved.read(CHART)


def test_explicit_legacy_projection_and_literal_categories(tmp_path):
    source = tmp_path / "book.xlsx"
    _chart(source, literal=True)
    current = OfficeDocument(source)
    for version in (1, 2, 19, 21):
        old = OfficeDocument(source, extraction_profile=version)
        assert old.extraction_profile == version
        assert not {"sensor", "Current clause"} & {s.plain for s in old.segments}
    result = tmp_path / "out.xlsx"
    current.write({s.id: s.source.replace("Current clause", "Clause") for s in current.segments}, result)
    assert _values(result)[1] == "Clause"
    assert OfficeDocument(result).extraction_profile == 22


@pytest.mark.parametrize(("formula", "points"), [
    ("'[1]Bob''s floor'!A1:A3", 3), ("name", 3), ("'Bob''s floor'!A1:B2", 4),
    ("'Bob''s floor'!A1:A1048576", 3), (REF, 2),
])
def test_uncertain_cache_is_never_rewritten_or_translated(tmp_path, formula, points):
    source = tmp_path / "book.xlsx"
    _chart(source, formula=formula, points=points)
    document = OfficeDocument(source)
    output = tmp_path / "out.xlsx"
    document.write({s.id: s.source.replace("Heat meter", "Meter") for s in document.segments}, output)
    assert _values(output) == _values(source)
    assert load_workbook(output).active["A1"].value == "Meter"
    with ZipFile(source) as original, ZipFile(output) as saved:
        tree = etree.fromstring(original.read(CHART))
        assert tree.find(f".//{{{A}}}t").text == "Value"
        assert saved.read(CHART) == original.read(CHART)
