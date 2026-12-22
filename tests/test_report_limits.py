"""The writer, review and manual exports must agree on the report bounds."""

import json

import pytest
from support import FakeProvider, local_settings

from forma.core.models import FormaError, Options
from forma.documents.editor import export_reviewed_copy
from forma.documents.review import load_report, parse_report_data
from forma.translation import report_schema
from forma.translation.engine import TranslationEngine


def test_shared_context_round_trip_preserves_text_and_manual_exports(tmp_path):
    source = tmp_path / "paragraph.html"
    source.write_text("<html><body><p>" + "<span>Heat meter</span>" * 80 + "</p></body></html>")
    result = TranslationEngine(local_settings(), provider=FakeProvider()).translate(
        source, tmp_path / "out", Options("en", "uk", review=False, auto_glossary=False),
    )
    data = json.loads(result.report.read_bytes())
    context = result.segments[0].context
    assert data["segment_contexts"] == {"version": 1, "values": [context]}
    assert all(item["context_index"] == 0 and "context" not in item for item in data["segments"])
    saved, _ = load_report(result.report)
    assert saved.segments == result.segments
    assert result.report.stat().st_size < len(context.encode()) * len(saved.segments)
    sid = saved.segments[0].id
    edited = export_reviewed_copy(
        source, result.output, result.report,
        {sid: saved.translations[sid].replace("Лічильник тепла", "Теплолічильник")},
    )
    assert load_report(edited.report)[0].segments == saved.segments
    for invalid in (True, -1, 1, "0"):
        data["segments"][0]["context_index"] = invalid
        with pytest.raises(FormaError):
            parse_report_data(data, result.report)
    for item in data["segments"]:
        item.pop("context_index")
        item["context"] = context
    del data["segment_contexts"]
    assert parse_report_data(data, result.report)[0].segments == saved.segments


def test_oversize_known_inputs_are_rejected_before_provider_work(tmp_path, monkeypatch):
    source = tmp_path / "two.txt"
    source.write_text("Heat meter\nsensor")
    monkeypatch.setattr(report_schema, "MAX_REPORT_ITEMS", 1)
    provider = FakeProvider()
    with pytest.raises(FormaError, match="Звіт завеликий"):
        TranslationEngine(local_settings(), provider=provider).translate(
            source, tmp_path / "out", Options(),
        )
    assert not provider.calls and not (tmp_path / "out").exists()


def test_oversize_completed_report_cannot_publish_any_artifact(tmp_path, monkeypatch):
    source = tmp_path / "one.txt"
    source.write_text("Heat meter")
    provider = FakeProvider()
    folder = tmp_path / "out"
    options = Options(review=False, auto_glossary=False)
    with monkeypatch.context() as patch:
        patch.setattr(report_schema, "MAX_REPORT_BYTES", 600)
        with pytest.raises(FormaError, match="Звіт завеликий"):
            TranslationEngine(local_settings(), provider=provider).translate(source, folder, options)
    assert len(provider.calls) == 1 and not list(folder.iterdir())
    result = TranslationEngine(local_settings(), provider=provider).translate(source, folder, options)
    assert len(provider.calls) == 1 and result.cached_segments == 1
    assert load_report(result.report)[0].translations == result.translations


@pytest.mark.parametrize("field,value", [("model", "m" * 257), ("review_model", "line\nbreak")])
def test_invalid_profile_metadata_cannot_trigger_provider_work(field, value, tmp_path):
    source = tmp_path / "one.txt"
    source.write_text("Heat meter")
    provider = FakeProvider()
    settings = local_settings().with_overrides(**{field: value})
    with pytest.raises(FormaError, match="256"):
        TranslationEngine(settings, provider=provider).translate(source, tmp_path / "out", Options())
    assert not provider.calls
