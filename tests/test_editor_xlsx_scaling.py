import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from lxml import etree

from forma.core.models import FormaError, Options, TranslationResult
from forma.documents.editor import _shape, export_reviewed_copy
from forma.documents.ooxml import OfficeDocument, R, S
from forma.translation.reports import write_translation_report

SHEET = "xl/worksheets/sheet1.xml"
STRINGS = "xl/sharedStrings.xml"
ROWS = 64


def test_worksheet_paths_ignore_prefixed_style_siblings_without_xpath_scans():
    def signatures(style):
        root = etree.fromstring(
            f'<s:worksheet xmlns:s="{S}"><s:sheetData><s:row r="1">'
            f'<s:c r="A1" t="inlineStr"><s:is><s:r>{style}<s:t>Flow</s:t></s:r></s:is></s:c>'
            '</s:row></s:sheetData></s:worksheet>'
        )
        # A tree with traversal only. getpath(cell) would rescan preceding rows.
        tree = SimpleNamespace(getroot=lambda: root, iter=root.iter)
        document = SimpleNamespace(_tree=lambda _: tree, extraction_profile=2)
        return _shape(document, SHEET)

    original = signatures("")
    assert len(original) == 5
    assert original == signatures("<s:rPr><s:b/></s:rPr>")


@pytest.fixture
def translated(tmp_path):
    source = tmp_path / "source.xlsx"
    rows = "".join(
        f'<row r="{i}"><c r="A{i}" t="s"><v>0</v></c>'
        f'<c r="B{i}" t="inlineStr"><is><r><t>Потужність</t></r></is></c>'
        f'<c r="C{i}" t="s"><f>A{i}</f><v>0</v></c></row>'
        for i in range(1, ROWS + 1)
    )
    unused = "".join(f"<si><t>Unused {i}</t></si>" for i in range(ROWS))
    with ZipFile(source, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets>'
            '<sheet name="Data" sheetId="1" r:id="r1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="r1" Type="{R}/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>',
        )
        archive.writestr(SHEET, f'<worksheet xmlns="{S}"><sheetData>{rows}</sheetData></worksheet>')
        archive.writestr(STRINGS, f'<sst xmlns="{S}"><si><t>Витрата</t></si>{unused}</sst>')
    office = OfficeDocument(source)
    translations = {
        seg.id: seg.source.replace("Витрата", "Flow").replace("Потужність", "Power")
        for seg in office.segments
    }
    output = tmp_path / "translated.xlsx"
    office.write(translations, output, decimal_comma_to_point=True)
    result = TranslationResult(
        source, output, office.segments, translations, office.issues,
        extraction_profile=office.extraction_profile,
    )
    options = Options("uk", "en", memory_project_id="a" * 32, uniform_repeats=True)
    write_translation_report(result, options, "test")
    edits = {
        seg.id: translations[seg.id].replace("Flow", "Flow rate").replace("Power", "Pump power")
        for seg in office.segments if seg.location in {f"Data!A{ROWS}", "Data!B1"}
    }
    assert len(edits) == 2
    return source, output, result.report, edits


def test_review_reuses_shared_strings_across_cells(translated, monkeypatch):
    calls = 0
    text_nodes = OfficeDocument._spreadsheet_text_nodes

    def tracked(item):
        nonlocal calls
        calls += 1
        return text_nodes(item)

    monkeypatch.setattr(OfficeDocument, "_spreadsheet_text_nodes", staticmethod(tracked))
    result = export_reviewed_copy(*translated)
    # Allow both document reads and per-cell checks, never an SST scan per target.
    assert calls < 10 * ROWS
    assert json.loads(result.report.read_text(encoding="utf-8"))["options"]["uniform_repeats"]
    with ZipFile(result.output) as archive:
        items = [item.findtext(f"{{{S}}}t") for item in etree.fromstring(archive.read(STRINGS))]
        sheet = etree.fromstring(archive.read(SHEET))
    cells = {cell.get("r"): cell for cell in sheet.iter(f"{{{S}}}c")}
    for i in range(1, ROWS + 1):
        index = int(cells[f"A{i}"].findtext(f"{{{S}}}v"))
        assert items[index] == ("Flow rate" if i == ROWS else "Flow")
        assert cells[f"B{i}"].findtext(f".//{{{S}}}t") == ("Pump power" if i == 1 else "Power")
        assert cells[f"C{i}"].findtext(f"{{{S}}}v") == "0"


@pytest.mark.parametrize("change", ["extra_row", "missing_row", "formula_reference", "rich_runs"])
def test_review_rejects_structural_drift_even_after_last_edit(translated, change):
    _, output, _, _ = translated
    with ZipFile(output) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    sheet = etree.fromstring(parts[SHEET])
    rows = sheet.find(f"{{{S}}}sheetData")
    if change == "extra_row":
        etree.SubElement(rows, f"{{{S}}}row", r=str(ROWS + 1))
    elif change == "missing_row":
        rows.remove(rows[-1])
    elif change == "formula_reference":
        rows[-1][-1].find(f"{{{S}}}v").text = "1"
    else:
        strings = etree.fromstring(parts[STRINGS])
        index = int(rows[-1][0].findtext(f"{{{S}}}v"))
        item = strings[index]
        etree.SubElement(item, f"{{{S}}}r").append(item[0])
        parts[STRINGS] = etree.tostring(strings)
    parts[SHEET] = etree.tostring(sheet)
    with ZipFile(output, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    before = set(output.parent.iterdir())
    with pytest.raises(FormaError, match="Структура перекладеного документа"):
        export_reviewed_copy(*translated)
    assert set(output.parent.iterdir()) == before
