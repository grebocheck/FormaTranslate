"""Inspection, eligibility and presentation agree before a paid run starts."""

from openpyxl import Workbook
from support import local_settings, pump

from forma.presentation.backend import Backend


def test_empty_text_is_skipped_until_reinspection(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(Backend, "_read_settings", lambda _: local_settings())
    source = tmp_path / "numbers.txt"
    source.write_text("12345")
    backend = Backend()
    backend.addFiles([str(source)])
    pump(qapp, lambda: not backend._threads)
    assert backend.selectedDocument["status"] == "empty"
    assert backend.selectedDocument["statusText"] == "Немає тексту для перекладу"
    assert not backend.pendingDocumentCount
    assert backend._library.load_queue()[0]["status"] == "loading"
    assert backend.selectedDocument["canRemove"]
    source.write_text("Now translate this line")
    restored = Backend()
    pump(qapp, lambda: restored.pendingDocumentCount == 1 and not restored._threads)
    assert restored.selectedDocument["status"] == "ready"


def test_protected_only_workbook_explains_scope_and_mixed_queue_still_works(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(Backend, "_read_settings", lambda _: local_settings())
    book = Workbook()
    book.active.append(["Heat meter", 18, '=IF(A1="Heat meter",B1,0)'])
    book.create_sheet("hidden")["A1"] = "Private note"
    book["hidden"].sheet_state = "veryHidden"
    source = tmp_path / "protected.xlsx"
    book.save(source)
    eligible = tmp_path / "normal.txt"
    eligible.write_text("Translate me")
    backend = Backend()
    backend.addFiles([str(source), str(eligible)])
    pump(qapp, lambda: not backend._threads)
    assert backend.pendingDocumentCount == 1
    selected = backend.selectedDocument
    assert selected["status"] == "empty" and not selected["segmentCount"]
    assert "формули XLSX" in selected["scopeText"] and "Прихований" in selected["scopeText"]
    assert "Private note" not in str(selected)
    backend.setUiLanguage("en")
    assert backend.selectedDocument["statusText"] == "No text to translate"
    assert "XLSX" in backend.selectedDocument["scopeText"]
    assert backend.selectedDocument["scopeText"] != selected["scopeText"]
    assert backend.documents[1]["status"] == "ready"
