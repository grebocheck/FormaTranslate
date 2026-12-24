"""Exercise project-wide exact reuse through real Office files and an offline editor."""

from dataclasses import replace

import pytest
from docx import Document
from openpyxl import Workbook

from forma.core.models import FormaError, Options, TranslationFailure
from forma.documents.ooxml import OfficeDocument
from forma.memory.importing import prefer_review_segment
from forma.memory.store import TranslationMemory
from forma.settings.config import Settings
from forma.translation.engine import TranslationEngine

SOURCE = "Inspection period: 15 days."
REVIEWED = "Строк перевірки: 15 днів."


class OfflineEditor:
    def __init__(self, *, break_review=False):
        self.calls = []
        self.input_tokens = self.output_tokens = 0
        self.break_review = break_review

    def complete(self, instruction, payload, schema, **kwargs):
        review = "drafts" in payload
        self.calls.append(payload)
        self.input_tokens += 10
        self.output_tokens += 5
        label = "Строк" if review else "Термін"
        if review and kwargs.get("model") == "second-editor":
            label = "Період"
        if review and self.break_review:
            label = "Строк 999"
        items = []
        for item in payload["segments"]:
            text = (
                item["text"].replace("Inspection", label)
                .replace("period", "перевірки")
                .replace("days", "днів")
                .replace("North", "Північ")
                .replace("South", "Південь")
            )
            items.append({"id": item["id"], "text": text})
        return {"segments": items}

    def stages(self):
        return [
            "review" if "drafts" in call else "draft"
            for call in self.calls
            for item in call["segments"]
            if "Inspection" in item["text"]
        ]


def document(path, *, lead="North", text=SOURCE, repeat=False):
    if path.suffix == ".xlsx":
        book = Workbook()
        book.active.append([lead, text])
        if repeat:
            book.active.append(["South", text])
        book.save(path)
    else:
        doc = Document()
        doc.add_paragraph(lead)
        doc.add_paragraph(text)
        if repeat:
            doc.add_paragraph("South")
            doc.add_paragraph(text)
        doc.save(path)
    return path


@pytest.fixture
def settings():
    return Settings(
        base_url="http://127.0.0.1:1/v1", model="translator", review_model="editor",
        max_parallel_requests=1, parallel_documents=1,
    )


@pytest.fixture
def options():
    project = TranslationMemory().create_project("Facility inspections", "en", "uk")
    return Options("en", "uk", memory_project_id=project.id, review=True, auto_glossary=False)


def translate(source, settings, options, provider=None):
    provider = provider or OfflineEditor()
    result = TranslationEngine(settings, provider=provider).translate(
        source, source.parent / "out", options,
    )
    return result, provider


@pytest.mark.parametrize("suffix", [".docx", ".xlsx"])
def test_uniform_repeats_use_one_reviewed_entry_across_neighbors_and_files(
    tmp_path, settings, options, suffix,
):
    uniform = replace(options, uniform_repeats=True)
    source = document(tmp_path / ("first" + suffix), repeat=True)
    first, provider = translate(source, settings, uniform)
    assert provider.stages() == ["draft", "review"]
    assert first.repeated_segments == 1
    assert [s.plain for s in OfficeDocument(first.output).segments].count(REVIEWED) == 2
    for call in provider.calls:
        assert not call.get("document_context")
        for item in call["segments"]:
            assert not item.get("neighboring_context")

    other = document(tmp_path / ("second" + suffix), lead="South")
    second, fresh = translate(other, settings, uniform)
    assert not fresh.calls
    assert second.memory_segments == len(second.segments) == 2
    assert not second.cached_segments and not second.input_tokens and not second.output_tokens
    assert [s.plain for s in OfficeDocument(second.output).segments] == ["Південь", REVIEWED]
    entries = {
        result.memory_references[segment.id]["entry_id"]
        for result in (first, second)
        for segment in result.segments if segment.plain == SOURCE
    }
    assert len(entries) == 1


def test_default_preserves_neighbor_context_and_has_separate_checkpoints(tmp_path, settings, options):
    assert options.uniform_repeats is False
    source = document(tmp_path / "north.docx")
    other = document(tmp_path / "south.docx", lead="South")
    default, _ = translate(source, settings, options)
    uniform, provider = translate(source, settings, replace(options, uniform_repeats=True))
    assert provider.stages() == ["draft", "review"]
    assert not uniform.cached_segments and not uniform.memory_segments
    changed, provider = translate(other, settings, options)
    assert provider.stages() == ["draft", "review"]
    assert not changed.memory_segments
    assert any(
        "South" in item.get("neighboring_context", "")
        for call in provider.calls for item in call["segments"] if "Inspection" in item["text"]
    )
    resumed, provider = translate(source, settings, options)
    assert not provider.calls and resumed.cached_segments == len(default.segments)


def test_same_text_in_a_workbook_is_not_a_word_paragraph(tmp_path, settings, options):
    uniform = replace(options, uniform_repeats=True)
    word, _ = translate(document(tmp_path / "note.docx"), settings, uniform)
    sheet, provider = translate(document(tmp_path / "note.xlsx"), settings, uniform)
    assert {s.plain for s in word.segments} == {s.plain for s in sheet.segments}
    assert provider.stages() == ["draft", "review"]
    assert not sheet.memory_segments


def test_role_and_markup_stay_distinct_even_when_plain_text_matches(tmp_path, settings, options):
    doc = Document()
    doc.add_paragraph(SOURCE)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = SOURCE
    styled = doc.add_paragraph()
    styled.add_run("Inspection").bold = True
    styled.add_run(" period: 15 days.")
    path = tmp_path / "roles.docx"
    doc.save(path)
    result, provider = translate(path, settings, replace(options, uniform_repeats=True))
    assert {s.plain for s in result.segments} == {SOURCE}
    assert len({s.source for s in result.segments}) == 2
    assert provider.stages() == ["draft"] * 3 + ["review"] * 3
    assert len({entry["entry_id"] for entry in result.memory_references.values()}) == 3
    output = Document(result.output)
    assert output.tables[0].cell(0, 0).text == REVIEWED
    assert output.paragraphs[-1].text == REVIEWED and output.paragraphs[-1].runs[0].bold


def test_new_number_requires_fresh_translation_and_review(tmp_path, settings, options):
    uniform = replace(options, uniform_repeats=True)
    translate(document(tmp_path / "first.docx"), settings, uniform)
    updated = document(tmp_path / "updated.docx", text=SOURCE.replace("15", "25"))
    result, provider = translate(updated, settings, uniform)
    assert provider.stages() == ["draft", "review"]
    assert result.memory_segments == 1 and result.adapted_segments == 0
    assert Document(result.output).paragraphs[1].text == REVIEWED.replace("15", "25")


def test_unreviewed_repeat_cannot_replace_a_reviewed_result(tmp_path, settings, options):
    source = document(tmp_path / "toggle.docx", repeat=True)
    uniform = replace(options, uniform_repeats=True)
    direct, provider = translate(source, settings, replace(uniform, review=False))
    assert provider.stages() == ["draft"]
    assert direct.repeated_segments == 1
    assert Document(direct.output).paragraphs[-1].text == REVIEWED.replace("Строк", "Термін")
    reviewed, provider = translate(source, settings, uniform)
    assert provider.stages() == ["draft", "review"]
    assert Document(reviewed.output).paragraphs[-1].text == REVIEWED


def test_local_batch_ids_survive_reordered_answers_and_retry_only_the_ambiguous_item(
    tmp_path, settings, options,
):
    class ReorderedEditor(OfflineEditor):
        failed_source = None

        def complete(self, instruction, payload, schema, **kwargs):
            items = payload["segments"]
            ids = {item["id"] for item in items}
            assert len(ids) == len(items)
            if "drafts" in payload:
                assert payload["drafts"].keys() == ids
            result = super().complete(instruction, payload, schema, **kwargs)
            responses = result["segments"]
            if "drafts" in payload and self.failed_source is None:
                self.failed_source = items[-1]["text"]
                responses.append(dict(responses[-1]))
            responses.reverse()
            return result

    source = tmp_path / "many.docx"
    doc = Document()
    numbers = [*range(100, 175), 100, 120]
    for number in numbers:
        doc.add_paragraph(SOURCE.replace("15", str(number)))
    doc.save(source)
    result, provider = translate(
        source, settings, replace(options, uniform_repeats=True), ReorderedEditor(),
    )
    assert provider.stages().count("draft") == 75
    assert provider.stages().count("review") == 76
    retried, = [call for call in provider.calls if call.get("validation_errors")]
    assert [s["text"] for s in retried["segments"]] == [provider.failed_source]
    assert result.memory_references.keys() == {s.id for s in result.segments}
    assert result.repeated_segments == 2
    assert [p.text for p in Document(result.output).paragraphs] == [
        REVIEWED.replace("15", str(number)) for number in numbers
    ]


@pytest.mark.parametrize("change", ["review_model", "model", "instructions", "project"])
def test_uniform_repeats_respect_generation_and_policy(tmp_path, settings, options, change):
    uniform = replace(options, uniform_repeats=True)
    source = document(tmp_path / "scope.docx")
    translate(source, settings, uniform)
    if change == "project":
        project = TranslationMemory().create_project("Separate inspections", "en", "uk")
        uniform = replace(uniform, memory_project_id=project.id)
    elif change == "instructions":
        uniform = replace(uniform, instructions="Use concise technical wording.")
    else:
        settings = settings.with_overrides(**{change: "second-editor" if change == "review_model" else "other"})
    result, provider = translate(source, settings, uniform)
    assert provider.stages() == ["draft", "review"]
    assert not result.cached_segments and not result.memory_segments
    if change == "review_model":
        assert Document(result.output).paragraphs[1].text == REVIEWED.replace("Строк", "Період")


def test_failed_uniform_review_resumes_draft_without_exporting_or_reusing_bad_numbers(
    tmp_path, settings, options,
):
    uniform = replace(options, uniform_repeats=True)
    source = document(tmp_path / "resume.docx", repeat=True)
    broken = OfflineEditor(break_review=True)
    with pytest.raises(TranslationFailure):
        translate(source, settings, uniform, broken)
    assert broken.stages().count("draft") == 1
    assert not list((tmp_path / "out").glob("*.docx"))
    resumed, provider = translate(source, settings, uniform)
    assert provider.stages() == ["review"]
    assert [p.text for p in Document(resumed.output).paragraphs].count(REVIEWED) == 2
    other = document(tmp_path / "copy.docx", lead="South")
    reused, provider = translate(other, settings, uniform)
    assert not provider.calls
    assert Document(reused.output).paragraphs[-1].text == REVIEWED


def test_preferred_uniform_edit_applies_only_in_that_mode(tmp_path, settings, options):
    uniform = replace(options, uniform_repeats=True)
    source = document(tmp_path / "approved.docx")
    first, _ = translate(source, settings, uniform)
    sid = next(s.id for s in first.segments if s.plain == SOURCE)
    preferred = "Тривалість перевірки: 15 днів."
    approval = prefer_review_segment(
        TranslationMemory(), uniform.memory_project_id, source, first.output, first.report,
        sid, translation_override=f"<r0>{preferred}</r0>",
    )
    assert approval["approved"] == 1
    other = document(tmp_path / "another.docx", lead="South")
    edited, provider = translate(other, settings, uniform)
    assert provider.stages() == []
    assert Document(edited.output).paragraphs[-1].text == preferred
    scoped, provider = translate(other, settings, options)
    assert provider.stages() == ["draft", "review"]
    assert Document(scoped.output).paragraphs[-1].text == REVIEWED


def test_uniform_without_project_is_rejected_before_provider_call(tmp_path, settings, options):
    source = document(tmp_path / "unscoped.docx")
    provider = OfflineEditor()
    with pytest.raises(FormaError):
        translate(source, settings, replace(options, uniform_repeats=True, memory_project_id=""), provider)
    assert not provider.calls


def test_non_office_project_files_keep_neighbor_context(tmp_path, settings, options):
    uniform = replace(options, uniform_repeats=True)
    for lead in ("North", "South"):
        source = tmp_path / f"{lead}.txt"
        source.write_text(f"{lead}\n{SOURCE}\n", encoding="utf-8")
        result, provider = translate(source, settings, uniform)
        assert provider.stages() == ["draft", "review"]
        assert not result.memory_segments
        assert any(
            lead in item.get("neighboring_context", "")
            for call in provider.calls for item in call["segments"] if "Inspection" in item["text"]
        )
