"""Only text-sensitive dependency paths should suppress translated cells."""
from __future__ import annotations

import json
from zipfile import ZipFile

import pytest
from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.table import Table
from support import FakeProvider, local_settings

from forma.core.models import Options
from forma.documents.adapters import open_document
from forma.documents.editor import export_reviewed_copy
from forma.documents.ooxml import S
from forma.translation.engine import TranslationEngine


@pytest.mark.parametrize("extra_names", [0, 20])
def test_defined_names_literals_and_quoted_sheet_references_stay_distinct(tmp_path, extra_names):
    book = Workbook()
    codes = book.active
    codes.title = "Meter's list"
    codes.append(["Private code", "Private target", "Visible description"])
    summary = book.create_sheet("Summary")
    book.defined_names.add(DefinedName("DeviceCode", attr_text="'Meter''s list'!$A$1"))
    for index in range(extra_names):
        book.defined_names.add(DefinedName(f"Unused_{index}", attr_text="'Meter''s list'!C1"))
    summary["A1"] = '=IF(dEvIcEcOdE="C1",1,0)'
    summary["A2"] = """=IF(INDIRECT("'Meter''s list'!$B$1")="Unused_0",2,0)"""
    summary["A3"] = "=SUM('Meter''s list'!C1:C5)"
    source = tmp_path / "names.xlsx"
    book.save(source)
    document = open_document(source)
    assert [(s.location, s.plain) for s in document.segments] == [
        ("Meter's list!C1", "Visible description")
    ]
    assert "Private" not in document.segments[0].context


def test_whole_sheet_fallback_still_follows_dependencies_on_other_sheets(tmp_path):
    book = Workbook()
    outputs = book.active
    codes = book.create_sheet("Codes")
    codes["A1"] = "Protected by range limit"
    codes["A2"] = "=Sheet!A1"
    outputs["A1"] = "Protected by dependency"
    outputs["A2"] = "Free text"
    for row in range(1, 270):
        outputs[f"B{row}"] = f'=COUNTIF(Codes!B{row}:C{row},"yes")'
    # Crossing the range limit must also process the unvisited Codes!A2 formula.
    source = tmp_path / "covered.xlsx"
    book.save(source)
    assert [s.plain for s in open_document(source).segments] == ["Free text"]


def test_numeric_neighbors_exclude_hidden_and_cached_values_in_document_order(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Item", 10, "=B1+1", "Private column", 20, "Value"])
    sheet["A2"], sheet["A3"], sheet["A4"] = 7, "Private row", 9
    sheet.column_dimensions["D"].hidden = True
    sheet.row_dimensions[3].hidden = True
    raw = tmp_path / "raw.xlsx"
    book.save(raw)
    source = tmp_path / "context.xlsx"
    with ZipFile(raw) as before, ZipFile(source, "w") as after:
        for part in before.namelist():
            data = before.read(part)
            if part == "xl/worksheets/sheet1.xml":
                sheet_xml = etree.fromstring(data)
                cell = sheet_xml.find(f'.//{{{S}}}c[@r="C1"]')
                cell.find(f"{{{S}}}v").text = "11"
                cell.insert(0, etree.Comment("preserve nonstandard prefix"))
                data = etree.tostring(sheet_xml)
            after.writestr(part, data)
    document = open_document(source)
    assert [(s.location, s.context) for s in document.segments] == [
        ("Sheet!A1", "Worksheet: Sheet; cell A1\nSame row: B1=10 | E1=20\nSame column: A2=7 | A4=9"),
        ("Sheet!F1", "Worksheet: Sheet; cell F1\nSame row: A1=Item | B1=10 | E1=20"),
    ]
    legacy = open_document(source, extraction_profile=2)
    assert legacy.segments[0].context == (
        "Worksheet: Sheet; cell A1\nSame row: B1=10 | C1=11\nSame column: A2=7 | A3=Private row"
    )


def test_conditional_inputs_survive_indirect_formulas_names_and_review(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "Details"
    for number, expression in enumerate(
        ("INDEX(A1:A1,1)", "CONCATENATE(A2)", "CHOOSE(1,A3)", "(A4)", "NestedAlias"), 1
    ):
        sheet.append(["Heat meter", f"={expression}", f'=IF(B{number}="Heat meter",18,0)'])
    book.defined_names.add(DefinedName("NestedAlias", attr_text="OriginalCode"))
    book.defined_names.add(DefinedName("OriginalCode", attr_text="Details!$A$5"))
    # An INDEX/alias with no downstream text test can still display translated text.
    sheet.append(["Item", "=INDEX(A6:A6,1)", "=SUM(B6:B6)"])
    source = tmp_path / "inputs.xlsx"
    book.save(source)
    original = source.read_bytes()
    provider = FakeProvider()
    options = Options("en", "uk")
    result = TranslationEngine(local_settings(), provider=provider).translate(source, tmp_path, options)
    assert "Heat meter" not in json.dumps(provider.calls)
    assert "Heat meter" not in result.report.read_text()
    assert [s.plain for s in result.segments] == ["Item"]
    edited = export_reviewed_copy(
        source, result.output, result.report, {result.segments[0].id: "<r0>Назва</r0>"},
    )
    repeated = FakeProvider()
    warm = TranslationEngine(local_settings(), provider=repeated).translate(source, tmp_path, options)
    assert warm.cached_segments == 1 and not repeated.calls
    for item, label in ((result, "Елемент"), (warm, "Елемент"), (edited, "Назва")):
        reopened = load_workbook(item.output)
        assert list(reopened.active.values)[:5] == list(sheet.values)[:5]
        assert reopened.active["A6"].value == label
    assert source.read_bytes() == original


def test_formula_dependencies_use_sheet_scope_and_ignore_defined_name_cycles(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "Outputs"
    other = book.create_sheet("Price list")
    other.append(["Heat meter", "Item", "Value"])
    book.defined_names.add(DefinedName("ProductCode", attr_text="'Price list'!$B$1"))
    other.defined_names.add(DefinedName("ProductCode", attr_text="'Price list'!$A$1"))
    book.defined_names.add(DefinedName("CycleOne", attr_text="CycleTwo"))
    book.defined_names.add(DefinedName("CycleTwo", attr_text="CycleOne"))
    sheet["A1"] = '=IF(\'Price list\'!ProductCode="Heat meter",18,0)'
    sheet["A2"] = '=IF(CycleOne="Heat meter",1,0)'
    source = tmp_path / "named.xlsx"
    book.save(source)
    assert [s.plain for s in open_document(source).segments] == ["Item", "Value"]


def test_large_sparse_cross_sheet_ranges_and_long_cycles(tmp_path):
    book = Workbook()
    outputs = book.active
    codes = book.create_sheet("Price list")
    outputs.append(['=COUNTIF(\'Price list\'!B:B,"Heat meter")', '=MATCH("sensor",\'Price list\'!5:5,0)'])
    codes["A1"] = "Heat meter"
    codes["B1000000"] = "=INDEX(C1200,1)"
    codes["C1"] = "=A1"
    for row in range(2, 1201):
        codes[f"C{row}"] = f"=(C{row - 1})"
    codes["B2"] = "=INDEX(C2,1)"
    codes["B3"] = "=INDEX(D3,1)"
    codes["D3"] = "=CHOOSE(1,B3)"
    codes["XFD5"] = "=INDEX(D7,1)"
    codes["D7"] = "sensor"
    codes["A9"] = "Item"
    codes["D9"] = "=INDEX(A9,1)"
    source = tmp_path / "large.xlsx"
    book.save(source)
    assert [s.plain for s in open_document(source).segments] == ["Item"]


def test_shared_formula_follower_protects_its_relative_input(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Heat meter", "=INDEX(A1,1)"])
    sheet.append(["sensor", "=INDEX(A2,1)", '=IF(B2="sensor",1,0)'])
    sheet.append(["Item"])
    sheet["A4"] = "Value"
    sheet["B4"] = '=IF(NestedAlias="Value",1,0)'
    book.defined_names.add(DefinedName("NestedAlias", attr_text="OriginalCode"))
    book.defined_names.add(DefinedName("OriginalCode", attr_text="Sheet!$A$4"))
    sheet["A5"] = "Heat meter"
    sheet["B5"] = '=IF(DirectCode="Heat meter",1,0)'
    book.defined_names.add(DefinedName("DirectCode", attr_text="Sheet!$A$5"))
    raw = tmp_path / "raw.xlsx"
    book.save(raw)
    source = tmp_path / "shared.xlsx"
    with ZipFile(raw) as before, ZipFile(source, "w") as after:
        for part in before.namelist():
            data = before.read(part)
            if part == "xl/worksheets/sheet1.xml":
                root = etree.fromstring(data)
                first, second, *_ = root.iter(f"{{{S}}}f")
                first.attrib.update({"t": "shared", "si": "0", "ref": "B1:B2"})
                second.attrib.update({"t": "shared", "si": "0"})
                second.text = None
                data = etree.tostring(root)
            after.writestr(part, data)
    # Profile 19 remains the exact legacy surface for local review only.
    old = open_document(source, extraction_profile=19)
    assert [s.plain for s in old.segments] == ["Heat meter", "sensor", "Item", "Value"]
    current = open_document(source)
    assert current.extraction_profile == 21
    assert [s.plain for s in current.segments] == ["Item"]


def test_unqualified_structured_reference_applies_to_host_table_only(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Status", "Count", "Names"])
    sheet.append(["Heat meter", '=COUNTIF([Status],"Heat meter")', "Item"])
    sheet.add_table(Table(displayName="Temperatures", ref="A1:B2"))
    sheet.add_table(Table(displayName="Catalogue", ref="C1:C2"))
    source = tmp_path / "tables.xlsx"
    book.save(source)
    assert [s.plain for s in open_document(source).segments] == ["Item"]
