"""Protected Office sources must remain local through review, recovery and memory."""
from __future__ import annotations

import json
from zipfile import ZipFile

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.worksheet.table import Table
from support import FakeProvider, local_settings

from forma.core.models import FormaError, Options, TranslationFailure
from forma.documents.adapters import open_document
from forma.documents.editor import export_reviewed_copy
from forma.documents.review import load_report
from forma.memory.importing import import_reference
from forma.memory.store import TranslationMemory
from forma.translation.engine import TranslationEngine
from forma.translation.recovery import load_failure_report, save_recovery_edits
from forma.translation.references import check_document_references, plan_reference_alignment


def test_decimal_conversion_preserves_model_run_changes_and_manual_edits(tmp_path):
    document = Document()
    row = document.add_table(1, 3).rows[0]
    for text in ("Вміст ", "21,6", " л"):
        row.cells[0].paragraphs[0].add_run(text)
    for text in ("11", ",", "6"):
        row.cells[1].paragraphs[0].add_run(text)
    row.cells[2].paragraphs[0].add_run("12,5").font.hidden = True
    source = tmp_path / "source.docx"
    document.save(source)

    class Provider(FakeProvider):
        def complete(self, instruction, payload, schema, **kwargs):
            response = super().complete(instruction, payload, schema, **kwargs)
            for item in response.get("segments", ()):
                item["text"] = "<r0>Capacity 21.6</r0><r1> </r1><r2>L</r2>"
            return response

    result = TranslationEngine(local_settings(), provider=Provider()).translate(
        source, tmp_path, Options("uk", "en"),
    )
    assert [c.text for c in Document(result.output).tables[0].rows[0].cells] == [
        "Capacity 21.6 L", "11.6", "12,5",
    ]
    sid = result.segments[0].id
    assert load_report(result.report)[0].translations[sid] == "<r0>Capacity 21.6</r0><r1> </r1><r2>L</r2>"
    edited = export_reviewed_copy(source, result.output, result.report,
                                  {sid: "<r0>Volume </r0><r1>21.6</r1><r2> L</r2>"})
    assert Document(edited.output).tables[0].cell(0, 0).text == "Volume 21.6 L"


def test_final_word_verification_rejects_a_late_change(tmp_path, monkeypatch):
    document = Document()
    document.add_paragraph("Heat meter")
    source, output = tmp_path / "source.docx", tmp_path / "result.docx"
    document.save(source)
    office = open_document(source)
    segment = office.segments[0]

    def change_after_validation(document, editable):
        target = document.targets[segment.id]
        editable(target.part, target.nodes[0]).text = "unverified"

    monkeypatch.setattr("forma.documents.word_protection.localize_numeric_cells", change_after_validation)
    with pytest.raises(FormaError, match="Записаний текст Word"):
        office.write({segment.id: "<r0>Лічильник тепла</r0>"}, output, decimal_comma_to_point=True)
    assert not output.exists()


def _make_docx(path):
    doc = Document()
    doc.add_heading("PRIVATE heading", level=1).runs[0].font.hidden = True
    style = doc.styles.add_style("Concealed", WD_STYLE_TYPE.CHARACTER)
    style.font.hidden = True
    child = doc.styles.add_style("Inherited", WD_STYLE_TYPE.CHARACTER)
    child.base_style = style
    row = doc.add_table(1, 2).rows[0]
    label = row.cells[0].paragraphs[0]
    label.add_run("Heat meter 25")
    label.add_run("PRIVATE run").font.hidden = True
    row.cells[1].paragraphs[0].add_run("PRIVATE style", style=child)
    table_style = doc.styles.add_style("Private table", WD_STYLE_TYPE.TABLE)
    table_style.font.hidden = True
    doc.add_table(1, 1, style=table_style).cell(0, 0).text = "PRIVATE table"
    doc.add_paragraph("Item")
    doc.save(path)


def _make_xlsx(path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Heat meter 25", "PRIVATE column"])
    sheet.append(["PRIVATE row"])
    sheet["A2"].comment = Comment("PRIVATE comment", "QA")
    sheet.row_dimensions[2].hidden = True
    sheet.column_dimensions["B"].hidden = True
    other = book.create_sheet("PRIVATE sheet")
    other.sheet_state = "veryHidden"
    other["A1"] = "PRIVATE worksheet value"
    other["A1"].comment = Comment("PRIVATE sheet comment", "QA")
    sheet["A3"] = "Item"
    sheet["A4"] = "='PRIVATE sheet'!A1"
    sheet["A5"] = "PRIVATE format"
    sheet["A5"].number_format = ";;;"
    book.save(path)


@pytest.fixture(params=[(".docx", _make_docx, 1, 18), (".xlsx", _make_xlsx, 2, 19)])
def hidden_source(request, tmp_path):
    suffix, create, legacy, current = request.param
    path = tmp_path / ("source" + suffix)
    create(path)
    return path, legacy, current


@pytest.mark.parametrize("memory", [False, True])
def test_hidden_content_excluded_from_all_requests_and_review(hidden_source, tmp_path, memory):
    source, _, profile = hidden_source
    original = source.read_bytes()
    project = TranslationMemory().create_project("Office", "en", "uk").id if memory else ""
    provider = FakeProvider()
    result = TranslationEngine(local_settings(), provider=provider).translate(
        source, tmp_path, Options("en", "uk", memory_project_id=project),
    )
    assert result.extraction_profile == profile and provider.calls
    assert "PRIVATE" not in json.dumps(provider.calls)
    assert "PRIVATE" not in result.report.read_text()
    assert "PRIVATE" not in result.report.with_suffix(".html").read_text()
    assert "office_hidden_preserved" in {issue.code for issue in result.issues}
    assert any("drafts" in payload for _, payload in provider.calls)
    assert any("segments" not in payload for _, payload in provider.calls) is not memory
    item = next(segment for segment in result.segments if segment.plain == "Item")
    edited = export_reviewed_copy(source, result.output, result.report, {item.id: "<r0>Назва</r0>"})
    assert load_report(edited.report)[0].extraction_profile == profile
    if source.suffix == ".docx":
        doc = Document(edited.output)
        assert doc.paragraphs[-1].text == "Назва"
        assert doc.tables[0].cell(0, 0).text == "Лічильник тепла 25PRIVATE run"
        assert doc.tables[0].cell(0, 1).text == "PRIVATE style"
    else:
        book = load_workbook(edited.output)
        assert book.active["A3"].value == "Назва"
        assert book.active["A2"].comment.text == "PRIVATE comment"
        assert book.active["B1"].value == "PRIVATE column"
        assert book["PRIVATE sheet"]["A1"].value == "PRIVATE worksheet value"
    assert source.read_bytes() == original


def test_legacy_hidden_reports_local_only(hidden_source, tmp_path, monkeypatch):
    source, legacy, current = hidden_source
    options = Options("en", "uk", review=False, auto_glossary=False)

    def legacy_open(path, *, check_cancel):
        return open_document(path, check_cancel=check_cancel, extraction_profile=legacy)

    with monkeypatch.context() as patch:
        patch.setattr("forma.translation.engine.open_document", legacy_open)
        with pytest.raises(TranslationFailure) as caught:
            TranslationEngine(local_settings(), provider=FakeProvider(invalid=True)).translate(
                source, tmp_path, options,
            )
        old = TranslationEngine(local_settings(), provider=FakeProvider()).translate(
            source, tmp_path, options,
        )
    assert old.extraction_profile == legacy
    assert any("PRIVATE" in segment.plain for segment in old.segments)
    fragment = next(segment for segment in old.segments if segment.plain == "Item")
    edited = export_reviewed_copy(source, old.output, old.report, {fragment.id: "<r0>Назва</r0>"})
    assert load_report(edited.report)[0].extraction_profile == legacy
    if source.suffix == ".docx":
        memory = TranslationMemory()
        project = memory.create_project("Private", "en", "uk")
        with pytest.raises(FormaError):
            import_reference(memory, project.id, source, old.output, old.report)
    failure = caught.value.report
    loaded, _, meta = load_failure_report(failure)
    segment = loaded.segments[0]
    with pytest.raises(FormaError):
        save_recovery_edits(failure, {segment.id: segment.source},
                            expected_report_fingerprint=meta["report_fingerprint"])
    provider = FakeProvider()
    result = TranslationEngine(local_settings(), provider=provider).translate(source, tmp_path, options)
    assert result.extraction_profile == current and not result.cached_segments
    assert provider.calls and "PRIVATE" not in json.dumps(provider.calls)


def test_xlsx_text_operands_and_structured_headers_remain_source_owned(tmp_path):
    source = tmp_path / "book.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["Heat meter", 18, '=IF(A1="Heat meter",B1,0)'])
    sheet.append(["Item", "=SUM(Costs[Volume])"])
    sheet.append(["Value", "Volume"])
    sheet.append(["sensor", 7])
    sheet.add_table(Table(displayName="Costs", ref="A3:B4"))
    catalogue = book.create_sheet("Price list")
    catalogue.append(["Heat meter", 18])
    catalogue.append(["sensor", 12])
    sheet["C2"] = "=VLOOKUP($A$1,'Price list'!$A$1:$B$2,2,FALSE)"
    book.save(source)
    provider = FakeProvider()
    result = TranslationEngine(local_settings(), provider=provider).translate(
        source, tmp_path, Options("en", "uk"),
    )
    assert result.extraction_profile == 19
    assert {"xlsx_formula_inputs_preserved", "xlsx_table_headers_preserved"} <= {
        issue.code for issue in result.issues
    }
    assert "Heat meter" not in json.dumps(provider.calls)
    reopened = load_workbook(result.output)
    assert reopened.active["A1"].value == "Heat meter" and reopened.active["B1"].value == 18
    assert reopened.active["C1"].value == sheet["C1"].value
    assert reopened.active["C2"].value == sheet["C2"].value
    assert reopened.active["A2"].value == "Елемент"
    assert reopened.active["A4"].value == "датчик"
    assert reopened["Price list"]["A2"].value == "sensor"
    assert [cell.value for cell in reopened.active[3]] == ["Value", "Volume", None]
    assert reopened.active.tables["Costs"].column_names == ["Value", "Volume"]
    with ZipFile(source) as before, ZipFile(result.output) as after:
        assert before.read("xl/tables/table1.xml") == after.read("xl/tables/table1.xml")


def test_named_and_indirect_lookup_inputs_are_not_translated(tmp_path):
    from openpyxl.workbook.defined_name import DefinedName

    book = Workbook()
    sheet = book.active
    sheet.append(["Heat meter", 18, '=IF(INDIRECT("A1")="Heat meter",B1,0)'])
    sheet.append(["sensor", 10, '=VLOOKUP("sensor",Parts,2,FALSE)'])
    sheet.append(["Item"])
    book.defined_names.add(DefinedName("Parts", attr_text="'Sheet'!$A$2:$B$2"))
    source = tmp_path / "references.xlsx"
    book.save(source)
    document = open_document(source)
    assert [item.plain for item in document.segments] == ["Item"]
    assert "xlsx_formula_inputs_preserved" in {issue.code for issue in document.issues}


def test_protected_only_workbook_does_not_start_provider_requests(tmp_path):
    book = Workbook()
    book.active.append(["Heat meter", 18, '=IF(A1="Heat meter",B1,0)'])
    source = tmp_path / "references.xlsx"
    book.save(source)
    provider = FakeProvider()
    with pytest.raises(FormaError):
        TranslationEngine(local_settings(), provider=provider).translate(
            source, tmp_path, Options("en", "uk"),
        )
    assert not provider.calls


def test_hidden_word_profile_preserves_visible_appendix_checks(tmp_path):
    doc = Document()
    doc.add_paragraph().add_run("PRIVATE").font.hidden = True
    doc.add_paragraph("Додаток Д. Дані")
    doc.add_paragraph("Додаток Д. Таблиці")
    source = tmp_path / "appendices.docx"
    doc.save(source)
    segments = open_document(source).segments
    first, second = segments
    translations = {
        first.id: "<r0>Appendix E. Data</r0>",
        second.id: "<r0>Appendix D. Tables</r0>",
    }
    issues = check_document_references(segments, translations)
    assert [issue.code for issue in issues] == ["reference_consistency"]
    assert plan_reference_alignment(segments, translations, first.id) == {
        second.id: "Appendix E. Tables",
    }


def test_formula_dependencies_follow_aliases_without_looping(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Heat meter", "=A1", "=B1", '=IF(C1="Heat meter",18,0)'])
    sheet.append(["Item", "=C2", "=B2", '=IF(C2="sensor",1,0)'])
    source = tmp_path / "chain.xlsx"
    book.save(source)
    document = open_document(source)
    assert [segment.plain for segment in document.segments] == ["Item"]


@pytest.mark.parametrize("formula", ['INDIRECT("A"&1)', "OFFSET(A2,-1,0)"])
def test_computed_addresses_protect_local_worksheet_text(tmp_path, formula):
    book = Workbook()
    book.active.append(["Heat meter", f'=IF({formula}="Heat meter",18,0)'])
    book.create_sheet("Other")["A1"] = "Item"
    path = tmp_path / "dynamic.xlsx"
    book.save(path)
    document = open_document(path)
    assert [segment.plain for segment in document.segments] == ["Item"]
    assert "xlsx_formula_inputs_preserved" in {issue.code for issue in document.issues}
