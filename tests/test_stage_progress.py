"""Translation and review share the 5–93% interval, including on resume."""

import pytest
from docx import Document
from support import FakeProvider, local_settings

from forma.core.models import Cancelled, Options
from forma.memory.store import TranslationMemory
from forma.translation.engine import TranslationEngine


def document(path, numbers):
    doc = Document()
    for n in numbers:
        doc.add_paragraph(f"Item {n}")
    doc.save(path)
    return path


@pytest.fixture(params=[False, True], ids=["ordinary", "project"])
def options(request):
    project_id = ""
    if request.param:
        project_id = TranslationMemory().create_project("Test series", "en", "uk").id
    return Options("en", "uk", auto_glossary=False, memory_project_id=project_id)


def translate(source, options, provider, events):
    return TranslationEngine(local_settings(), provider=provider).translate(
        source, source.parent / "out", options,
        progress=lambda percent, message: events.append((percent, message)),
    )


def stage_values(events):
    values = [n for n, _ in events]
    assert values == sorted(values)
    return list(dict.fromkeys(n for n in values if 5 <= n < 96))


def test_partial_review_and_resume_count_only_unfinished_drafts(tmp_path, options):
    class PartialEditor(FakeProvider):
        def complete(self, instruction, payload, schema, **kwargs):
            response = super().complete(instruction, payload, schema, **kwargs)
            if "drafts" in payload:
                response["segments"] = response["segments"][:2]
            return response

    source = document(tmp_path / "resume.docx", range(4))
    events = []
    with pytest.raises(Cancelled):
        translate(source, options, PartialEditor(interrupt_after=2), events)

    # All four drafts are ready at 49%. Two finals plus two drafts reach 71%.
    assert stage_values(events) == [5, 49, 71]
    assert any(n == 49 and text.startswith("Редакторська перевірка") for n, text in events)
    resumed = []
    provider = FakeProvider()
    result = translate(source, options, provider, resumed)
    assert len(provider.calls) == 1
    assert len(provider.calls[0][1]["drafts"]) == 2
    assert stage_values(resumed) == [71, 93]
    assert [n for n, _ in resumed[-2:]] == [96, 100]
    assert len(result.translations) == 4


def test_direct_translation_counts_each_finished_segment_in_full(tmp_path, options):
    options.review = False
    source = document(tmp_path / "direct.docx", range(12))
    events = []
    translate(source, options, FakeProvider(), events)
    # The first ordinary batch completes 8 of 12 segments in one pass.
    assert stage_values(events) == [5, 63, 93]
    assert events[-1][0] == 100


def test_uniform_review_counts_cached_finals_and_every_repeated_draft(tmp_path):
    project = TranslationMemory().create_project("Repeated rows", "en", "uk")
    options = Options(
        "en", "uk", memory_project_id=project.id, uniform_repeats=True, auto_glossary=False,
    )
    translate(document(tmp_path / "seed.docx", [1]), options, FakeProvider(), [])
    source = document(tmp_path / "mixed.docx", [1, 2, 2, 2, 2])
    events = []
    result = translate(source, options, FakeProvider(), events)
    assert result.memory_segments == 1 and result.repeated_segments == 3
    assert stage_values(events) == [22, 57, 93]
