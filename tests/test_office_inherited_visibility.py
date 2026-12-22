"""Inherited formatting must be honored in requests, review and recovery."""
from __future__ import annotations

import json

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from support import FakeProvider, local_settings

from forma.core.models import FormaError, Options, TranslationFailure
from forma.documents.adapters import open_document
from forma.documents.editor import export_reviewed_copy
from forma.documents.review import load_report
from forma.memory.importing import import_reference
from forma.memory.store import TranslationMemory
from forma.translation.engine import TranslationEngine
from forma.translation.recovery import load_failure_report, save_recovery_edits


def _word(path):
    document = Document()
    document.add_paragraph("PRIVATE direct").runs[0].font.hidden = True
    base = document.styles.add_style("Confidential headings", WD_STYLE_TYPE.TABLE)
    condition = OxmlElement("w:tblStylePr")
    condition.set(qn("w:type"), "firstRow")
    properties = OxmlElement("w:rPr")
    properties.append(OxmlElement("w:vanish"))
    condition.append(properties)
    base.element.append(condition)
    derived = document.styles.add_style("Products", WD_STYLE_TYPE.TABLE)
    derived.base_style = base
    table = document.add_table(rows=2, cols=2, style=derived)
    table.cell(0, 0).text = "PRIVATE label"
    table.cell(0, 1).text = "PRIVATE heading"
    table.cell(1, 0).text = "Item"
    table.cell(1, 1).text = "Value"
    visible = document.add_table(rows=1, cols=1, style=derived)
    visible._tbl.tblPr.find(qn("w:tblLook")).set(qn("w:firstRow"), "0")
    visible.cell(0, 0).text = "sensor"
    document.save(path)


def _excel(path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Item", "Value"])
    sheet["C1"] = "PRIVATE direct"
    sheet["C1"].number_format = ";;;"
    for index, code in enumerate(
        ("0;[Red]-0;0;", '0;-0;0;""', '0;-0;0;"@"', r"0;-0;0;\@", '0;-0;0;"Masked"'), 2,
    ):
        cell = sheet[f"A{index}"]
        cell.value = f"PRIVATE hidden {index}"
        cell.number_format = code
    sheet["A7"] = "PRIVATE row default"
    sheet["A7"].comment = Comment("PRIVATE annotation", "QA")
    sheet.row_dimensions[7].number_format = ";;;"
    sheet["D2"] = "PRIVATE column default"
    sheet.column_dimensions["D"].number_format = '0;-0;0;""'
    sheet["B7"] = "sensor"
    sheet["B7"].number_format = '0;-0;0;"Visible: "@'
    sheet["B1"].number_format = '0";";-0;0'
    sheet["A1"].number_format = r"0\;;-0;0"
    book.save(path)


def test_first_column_condition_uses_the_column_toggle(tmp_path):
    document = Document()
    style = document.styles.add_style("Confidential column", WD_STYLE_TYPE.TABLE)
    condition = OxmlElement("w:tblStylePr")
    condition.set(qn("w:type"), "firstCol")
    properties = OxmlElement("w:rPr")
    properties.append(OxmlElement("w:vanish"))
    condition.append(properties)
    style.element.append(condition)
    table = document.add_table(rows=2, cols=2, style=style)
    table._tbl.tblPr.find(qn("w:tblLook")).set(qn("w:firstColumn"), "1")
    for index in range(2):
        table.cell(index, 0).text = "PRIVATE column"
        table.cell(index, 1).text = "Item"
    source = tmp_path / "columns.docx"
    document.save(source)
    assert [segment.plain for segment in open_document(source).segments] == ["Item", "Item"]


@pytest.fixture(params=[(".docx", _word, 18, 20), (".xlsx", _excel, 19, 21)])
def inherited_source(request, tmp_path):
    suffix, create, legacy, current = request.param
    path = tmp_path / ("source" + suffix)
    create(path)
    return path, legacy, current


@pytest.mark.parametrize("memory", [False, True])
def test_conditional_style_and_inherited_masks_stay_local(inherited_source, tmp_path, memory):
    source, _, profile = inherited_source
    original = source.read_bytes()
    project = TranslationMemory().create_project("QA", "en", "uk").id if memory else ""
    provider = FakeProvider()
    result = TranslationEngine(local_settings(), provider=provider).translate(
        source, tmp_path, Options("en", "uk", memory_project_id=project),
    )
    assert result.extraction_profile == profile
    assert {s.plain for s in result.segments} == {"Item", "Value", "sensor"}
    assert provider.calls and "PRIVATE" not in json.dumps(provider.calls)
    assert "PRIVATE" not in result.report.read_text()
    assert "PRIVATE" not in result.report.with_suffix(".html").read_text()
    label = next(s for s in result.segments if s.plain == "Item")
    edited = export_reviewed_copy(source, result.output, result.report, {label.id: "<r0>Назва</r0>"})
    assert load_report(edited.report)[0].extraction_profile == profile
    if source.suffix == ".docx":
        first, second = Document(edited.output).tables
        assert first.cell(0, 0).text == "PRIVATE label"
        assert first.cell(1, 0).text == "Назва"
        assert second.cell(0, 0).text == "датчик"
    else:
        sheet = load_workbook(edited.output).active
        assert sheet["A1"].value == "Назва"
        assert sheet["B7"].value == "датчик"
        assert sheet["A7"].comment.text == "PRIVATE annotation"
        assert sheet["D2"].value == "PRIVATE column default"
    assert source.read_bytes() == original


def test_old_projection_stays_editable_but_cannot_reenter_translation(
    inherited_source, tmp_path, monkeypatch,
):
    source, old_profile, current = inherited_source
    options = Options("en", "uk", review=False, auto_glossary=False)

    def old_open(path, *, check_cancel):
        return open_document(path, extraction_profile=old_profile, check_cancel=check_cancel)

    with monkeypatch.context() as patch:
        patch.setattr("forma.translation.engine.open_document", old_open)
        with pytest.raises(TranslationFailure) as failed:
            TranslationEngine(local_settings(), provider=FakeProvider(invalid=True)).translate(
                source, tmp_path, options,
            )
        old = TranslationEngine(local_settings(), provider=FakeProvider()).translate(
            source, tmp_path, options,
        )
    assert old.extraction_profile == old_profile
    assert any("PRIVATE" in s.plain for s in old.segments)
    item = next(s for s in old.segments if s.plain == "Item")
    edited = export_reviewed_copy(source, old.output, old.report, {item.id: "<r0>Назва</r0>"})
    assert load_report(edited.report)[0].extraction_profile == old_profile
    if source.suffix == ".docx":
        memory = TranslationMemory()
        project = memory.create_project("Old", "en", "uk")
        with pytest.raises(FormaError):
            import_reference(memory, project.id, source, old.output, old.report)
    report = failed.value.report
    previous, _, meta = load_failure_report(report)
    entry = previous.segments[0]
    with pytest.raises(FormaError):
        save_recovery_edits(report, {entry.id: entry.source}, expected_report_fingerprint=meta["report_fingerprint"])
    provider = FakeProvider()
    fresh = TranslationEngine(local_settings(), provider=provider).translate(source, tmp_path, options)
    assert fresh.extraction_profile == current and not fresh.cached_segments
    assert provider.calls and "PRIVATE" not in json.dumps(provider.calls)
