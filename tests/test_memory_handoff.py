"""A waiting document may take over untouched work after a validation failure."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from docx import Document
from support import FakeProvider, local_settings

from forma.core.models import FormaError, Options, TranslationFailure, plain_text
from forma.memory.session import MemoryRun
from forma.memory.store import TranslationMemory
from forma.translation.engine import PROTOCOL_VERSION, TranslationEngine


def document(path, numbers):
    doc = Document()
    for number in numbers:
        doc.add_paragraph(f"Item {number}")
    doc.save(path)
    return path


def run_pair(tmp_path, *, requested, network_error=False):
    settings = local_settings()  # One worker per document.
    project = TranslationMemory().create_project("Concurrent reports", "en", "uk")
    options = Options(
        "en", "uk", memory_project_id=project.id, uniform_repeats=True, review=True,
        auto_glossary=False,
    )
    run = MemoryRun(options, settings, protocol=PROTOCOL_VERSION)
    first = document(tmp_path / "owner.docx", range(1, 68))
    second = document(tmp_path / "waiter.docx", [requested])
    started, borrowed = threading.Event(), threading.Event()
    claim = run.claim

    def observe(key, **kwargs):
        owner, future = claim(key, **kwargs)
        if not owner:
            borrowed.set()
        return owner, future

    run.claim = observe

    class FailingOwner(FakeProvider):
        def complete(self, instruction, payload, schema, **kwargs):
            started.set()
            assert borrowed.wait(10), "The second document never joined the owner's request"
            response = super().complete(instruction, payload, schema, **kwargs)
            if network_error:
                raise FormaError("Synthetic network failure")
            if "drafts" in payload:
                # Fail every editor attempt, after valid drafts have been saved.
                for item in response["segments"]:
                    item["text"] = item["text"].replace("</r0>", " 999</r0>")
            return response

    failing, waiting = FailingOwner(), FakeProvider()
    owner_engine = TranslationEngine(settings, provider=failing, memory_run=run)
    waiter_engine = TranslationEngine(settings, provider=waiting, memory_run=run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(owner_engine.translate, first, tmp_path / "out", options)
        assert started.wait(10)
        waiter = pool.submit(waiter_engine.translate, second, tmp_path / "out", options)
        try:
            if network_error:
                with pytest.raises(FormaError, match="Synthetic network failure"):
                    owner.result(timeout=15)
            else:
                with pytest.raises(TranslationFailure) as caught:
                    owner.result(timeout=15)
                assert caught.value.stage == "review"
            assert borrowed.is_set()
            sent = [
                plain_text(item["text"])
                for _, payload in failing.calls for item in payload["segments"]
            ]
            assert set(sent) == {f"Item {n}" for n in range(1, 65)}
            if network_error or requested <= 64:
                with pytest.raises(FormaError):
                    waiter.result(timeout=15)
                assert not waiting.calls
                return
            result = waiter.result(timeout=15)
        finally:
            waiter_engine.control.cancelled.set()
    assert ["drafts" in payload for _, payload in waiting.calls] == [False, True]
    assert all(
        [plain_text(item["text"]) for item in payload["segments"]] == [f"Item {requested}"]
        for _, payload in waiting.calls
    )
    assert [p.text for p in Document(result.output).paragraphs] == [f"Елемент {requested}"]


def test_waiter_translates_and_reviews_only_its_own_unsent_segment(tmp_path):
    run_pair(tmp_path, requested=65)


def test_waiter_does_not_retry_a_submitted_segment(tmp_path):
    run_pair(tmp_path, requested=64)


def test_network_failure_does_not_transfer_even_an_unsent_segment(tmp_path):
    run_pair(tmp_path, requested=65, network_error=True)
