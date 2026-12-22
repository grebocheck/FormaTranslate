"""Offline HTTP checks for the Responses bridge used by BabelDOC."""

from __future__ import annotations

import tomllib
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_pdf_api import config, native_config, native_post, native_response, post
from test_pdf_api import upstream as upstream

from forma.accounting.context import usage_context
from forma.accounting.usage import UsageLedger
from forma.core.models import FormaError, Options
from forma.documents.pdf import translate_pdf
from forma.documents.pdf_api import PDFAPI
from forma.providers.client import JobControl


def _message(text, **overrides):
    return {
        "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": text}],
        **overrides,
    }


def _response(**overrides):
    return {
        "id": "resp_identifier",
        "status": "completed",
        "model": "gpt-6-test",
        "output": [_message("Переклад 123")],
        "usage": {
            "input_tokens": 41,
            "input_tokens_details": {"cached_tokens": 12},
            "output_tokens": 19,
            "output_tokens_details": {"reasoning_tokens": 7},
            "total_tokens": 60,
        },
        **overrides,
    }


@pytest.mark.parametrize("suffix", ["", "/responses/", "/chat/completions"])
def test_pdf_responses_preserves_prompts_and_billing(upstream, suffix):
    base = config(upstream, api_mode="responses", reasoning_effort="low", max_output_tokens=4096)
    settings = base.with_overrides(base_url=base.base_url + suffix)
    upstream.response = _response(output=[
        {"type": "reasoning", "status": None, "summary": [{"text": "private summary"}]},
        _message("progress note", phase="commentary"),
        _message("", phase="final_answer", content=[
            {"type": "output_text", "text": "Переклад "},
            {"type": "output_text", "text": "123"},
        ]),
    ])
    run_id, doc_id = uuid4().hex, uuid4().hex
    with usage_context(run_id=run_id, document_id=doc_id), PDFAPI(settings, 1) as bridge:
        response = native_post(bridge)
        assert response.status_code == 200
        path, headers, body = upstream.requests[0]
        assert path == "/v1/responses"
        assert headers["Authorization"] == "Bearer " + settings.api_key
        assert body == {
            "input": [
                {"role": "system", "content": "Translate into Ukrainian. Preserve numbers."},
                {"role": "user", "content": "Translate 123"},
            ],
            "model": settings.model,
            "reasoning": {"effort": "low"},
            "max_output_tokens": 4096,
            "store": False,
        }
        result = response.json()
        assert result["choices"][0]["message"]["content"] == "Переклад 123"
        assert result["choices"][0]["finish_reason"] == "stop"
        assert result["usage"] == {
            "prompt_tokens": 41, "completion_tokens": 19, "total_tokens": 60,
            "prompt_tokens_details": {"cached_tokens": 12},
            "completion_tokens_details": {"reasoning_tokens": 7},
        }
        assert not any(key in response.text for key in ("private", "progress", "resp_identifier"))
        assert bridge.summary()["input_tokens"] == 41
        assert bridge.summary()["output_tokens"] == 19
    summary = UsageLedger().operation_summary(settings, run_id, doc_id)
    assert summary["stages"][0]["stage"] == "pdf"
    assert summary["totals"]["requests"] == 1
    assert summary["totals"]["input"] == 41
    assert summary["totals"]["cached"] == 12
    assert summary["totals"]["output"] == 19


def test_pdf_responses_untrusted_options_and_separate_cache(upstream):
    settings = config(upstream, api_mode="responses", reasoning_effort="low").with_overrides(
        model="custom-model"
    )
    upstream.response = _response(output=[_message('{"translation":"OK"}')])
    with PDFAPI(settings, 1) as bridge:
        incoming = {
            "model": bridge.cache_model, "messages": [{"role": "user", "content": "Return JSON"}],
            "max_tokens": 2048, "response_format": {"type": "json_object"},
            "store": True, "previous_response_id": "untrusted", "reasoning": {"effort": "high"},
        }
        assert post(bridge, incoming).status_code == 200
        assert upstream.requests[0][2] == {
            "model": settings.model, "input": incoming["messages"], "store": False,
            "max_output_tokens": 2048, "text": {"format": {"type": "json_object"}},
        }
        cache_model = bridge.cache_model
    for mode in ("chat", "responses", "gemini", "anthropic"):
        with PDFAPI(settings.with_overrides(api_mode=mode), 1) as candidate:
            assert (candidate.cache_model == cache_model) == (mode == "responses")


@pytest.mark.parametrize("changes", [
    {"tools": []}, {"n": 2}, {"max_tokens": True}, {"response_format": {"type": "audio"}},
    {"messages": []}, {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
    {"messages": [{"role": "tool", "content": "Do not run"}]},
])
def test_pdf_responses_unsupported_request_is_not_billed(upstream, changes):
    settings = config(upstream, api_mode="responses")
    with PDFAPI(settings, 1) as bridge:
        body = {"messages": [{"role": "user", "content": "Translate"}], **changes}
        assert post(bridge, body).status_code == 400
        with pytest.raises(FormaError, match="параметри"):
            bridge.check_error()
        assert not upstream.requests
        assert bridge.summary()["requests"] == 0
    assert UsageLedger().summary(settings)["today"]["requests"] == 0


@pytest.mark.parametrize("changes, expected_code, expected_error", [
    ({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}, 422, "обірвалася"),
    ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}, 422, "відмовив"),
    ({"output": [_message("", content=[
        {"type": "output_text", "text": "PARTIAL"}, {"type": "refusal", "refusal": "private"},
    ])]}, 422, "відмовив"),
    ({"output": [_message("   ")]}, 422, "порожній"),
    ({"error": {"message": "private"}}, 502, "некоректну"),
    ({"status": "failed"}, 502, "некоректну"),
    ({"output": []}, 502, "некоректну"),
    ({"output": [None]}, 502, "некоректну"),
    ({"output": [_message("PARTIAL", status="incomplete")]}, 502, "некоректну"),
    ({"output": [_message("PARTIAL", status=None)]}, 502, "некоректну"),
    ({"output": [_message("PARTIAL", phase="commentary")]}, 502, "некоректну"),
    ({"output": [_message("PARTIAL", role="user")]}, 502, "некоректну"),
    ({"output": [_message("PARTIAL"), {"type": "function_call"}]}, 502, "некоректну"),
    ({"output": [_message("PARTIAL"), _message("other")]}, 502, "некоректну"),
])
def test_pdf_responses_never_caches_partial_but_counts_usage(upstream, changes, expected_code, expected_error):
    settings = config(upstream, api_mode="responses")
    upstream.response = _response(**changes)
    with PDFAPI(settings, 1) as bridge:
        response = native_post(bridge)
        assert response.status_code == expected_code
        assert not any(key in response.text for key in ("private", "PARTIAL", "123"))
        with pytest.raises(FormaError, match=expected_error):
            bridge.check_error()
        assert native_post(bridge).status_code == 422
        assert len(upstream.requests) == 1
        assert bridge.summary()["input_tokens"] == 41
        assert bridge.summary()["output_tokens"] == 19
    totals = UsageLedger().summary(settings)["today"]
    assert (totals["requests"], totals["input"], totals["output"]) == (1, 41, 19)


@pytest.mark.parametrize("finish", ["pause_turn", "schema_enforcement_failed"])
def test_pdf_claude_rejects_unfinished_text(upstream, finish):
    upstream.response = native_response("anthropic", text="PARTIAL", finish=finish)
    with PDFAPI(native_config(upstream, "anthropic"), 1) as bridge:
        response = native_post(bridge)
        assert response.status_code == 422
        assert "PARTIAL" not in response.text
        assert bridge.summary()["output_tokens"] == 12
        with pytest.raises(FormaError, match="некоректну"):
            bridge.check_error()


def test_pdf_responses_does_not_expose_error_payload(upstream):
    settings = config(upstream, api_mode="responses")
    upstream.status = 401
    upstream.response = {"error": {"message": "upstream-test-secret private"}}
    with PDFAPI(settings, 1) as bridge:
        response = native_post(bridge)
        assert response.status_code == 401
        assert "private" not in response.text and settings.api_key not in response.text
        with pytest.raises(FormaError, match="відхилив ключ"):
            bridge.check_error()


@pytest.mark.parametrize("mode", ["chat", "responses"])
@pytest.mark.parametrize("field", ["code", "type", "message"])
def test_pdf_openai_quota_distinguishes_temporary_rate_limits(upstream, mode, field):
    upstream.status = 429
    upstream.response = {"error": {field: "insufficient_quota"}}
    upstream.response_headers = {"Retry-After": "0"}
    with PDFAPI(config(upstream, api_mode=mode), 1) as bridge:
        assert native_post(bridge).status_code == 429
        upstream.status = 200
        upstream.response = _response() if mode == "responses" else {
            "choices": [{"message": {"content": "Переклад"}, "finish_reason": "stop"}]
        }
        if field == "message":
            assert native_post(bridge).status_code == 200
            assert len(upstream.requests) == 2
        else:
            with pytest.raises(FormaError, match="квоту API"):
                bridge.check_error()
            assert native_post(bridge).status_code == 422
            assert len(upstream.requests) == 1


def test_pdf_responses_still_checks_classic_babeldoc_units(upstream):
    upstream.response = _response(output=[_message("Потужність 5 МВт.")])
    with PDFAPI(config(upstream, api_mode="responses"), 1) as bridge:
        response = post(bridge, {"messages": [
            {"role": "system", "content": "You are a professional,authentic machine translation engine."},
            {"role": "user", "content": (
                ";; Treat next line as plain text input and translate it into uk, "
                "output translation ONLY. If translation is unnecessary (e.g. proper nouns, codes, "
                "{{1}}, etc. ), return the original text. NO explanations. NO notes. Input:\n\n"
                "Power 5 kW."
            )},
        ]})
        assert response.status_code == 422
        with pytest.raises(FormaError, match="одиниці вимірювання"):
            bridge.check_error()
        assert "max_output_tokens" not in upstream.requests[0][2]


@pytest.mark.parametrize("incomplete", [False, True])
def test_pdf_responses_worker_can_only_export_complete_results(
    upstream, tmp_path, pdf_file, monkeypatch, incomplete
):
    settings = config(upstream, api_mode="responses")
    upstream.response = _response(status="failed" if incomplete else "completed")
    monkeypatch.setattr("forma.documents.pdf.find_babeldoc", lambda _: "babeldoc-test")

    class Worker:
        returncode = 0

        def poll(self):
            return 0

    def start_worker(_start, arguments, **kwargs):
        path = Path(arguments[arguments.index("--config") + 1])
        raw = path.read_text()
        assert settings.api_key not in raw and settings.api_key not in str(arguments)
        values = tomllib.loads(raw)["babeldoc"]
        response = httpx.post(
            values["openai-base-url"] + "/chat/completions",
            headers={"Authorization": "Bearer " + values["openai-api-key"]},
            json={"model": values["openai-model"], "messages": [{"role": "user", "content": "Translate"}]},
        )
        assert response.status_code == (502 if incomplete else 200)
        (Path(values["output"]) / "draft.mono.pdf").write_bytes(pdf_file.read_bytes())
        return Worker()

    monkeypatch.setattr("forma.documents.pdf.start_worker_tree", start_worker)
    monkeypatch.setattr("forma.documents.pdf.stop_worker_tree", lambda process: None)
    folder = tmp_path / "out"
    args = (pdf_file, folder, Options(source_language="en", target_language="en"),
            settings, JobControl(), lambda *_: None)
    if incomplete:
        with pytest.raises(FormaError, match="некоректну"):
            translate_pdf(*args)
        assert not folder.exists()
    else:
        result = translate_pdf(*args)
        assert result.output.exists()
        assert (result.input_tokens, result.output_tokens) == (41, 19)
