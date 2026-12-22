"""Exercise real drafts, review and DOCX export across the built-in HTTP profiles."""

import json

import httpx
import pytest
from docx import Document

from forma.core.models import FormaError, Options
from forma.providers.client import TRANSLATION_SCHEMA, Provider
from forma.providers.presets import preset_settings
from forma.settings.config import Settings
from forma.translation.engine import TranslationEngine


def _message(text, **properties):
    return {
        "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": text}], **properties,
    }


def _translations(payload):
    return json.dumps({"segments": [
        {"id": segment["id"], "text": segment["text"].replace("Energy", "Енергія")}
        for segment in json.loads(payload)["segments"]
    ]})


@pytest.mark.parametrize("identifier", ["openai", "gemini", "gemini-free", "anthropic", "lmstudio", "ollama"])
def test_document_translation_and_review_use_the_configured_models(identifier, tmp_path):
    defaults = preset_settings(identifier)
    # Only bypass scheduling for the synthetic free-tier calls.
    settings = Settings(**defaults, provider_preset=identifier)
    settings = settings.with_overrides(
        api_key="synthetic" if settings.model else "", model=settings.model or "installed-local",
        requests_per_minute=0,
    )
    calls = []

    def handler(request):
        body = json.loads(request.content)
        expected_model = settings.review_model if calls and settings.review_model else settings.model
        calls.append(expected_model)
        assert "synthetic" not in str(request.url) and "synthetic" not in request.content.decode()
        if settings.api_mode == "responses":
            assert str(request.url) == "https://api.openai.com/v1/responses"
            assert body["model"] == expected_model
            assert body["store"] is False and body["reasoning"] == {"effort": "low"}
            assert body["max_output_tokens"] == 32768 and body["text"]["format"]["strict"] is True
            answer = _translations(body["input"][-1]["content"])
            data = {"status": "completed", "output": [
                {"type": "reasoning", "status": None},
                _message("In progress", phase="commentary"),
                _message(answer, phase="final_answer"),
            ]}
        elif settings.api_mode == "gemini":
            assert str(request.url) == f"{settings.base_url}/models/{expected_model}:generateContent"
            config = body["generationConfig"]
            assert config["maxOutputTokens"] == settings.max_output_tokens
            assert config["responseMimeType"] == "application/json" and "responseJsonSchema" in config
            answer = _translations(body["contents"][0]["parts"][0]["text"])
            data = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": answer}]}}]}
        elif settings.api_mode == "anthropic":
            assert str(request.url) == "https://api.anthropic.com/v1/messages"
            assert body["model"] == expected_model and body["max_tokens"] == 32768
            assert body["output_config"]["format"]["type"] == "json_schema"
            answer = _translations(body["messages"][0]["content"][0]["text"])
            data = {"stop_reason": "end_turn", "content": [{"type": "text", "text": answer}]}
        else:
            assert str(request.url) == settings.base_url + "/chat/completions"
            assert body["model"] == "installed-local" and "authorization" not in request.headers
            assert "reasoning_effort" not in body and "max_completion_tokens" not in body
            answer = _translations(body["messages"][-1]["content"])
            data = {"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=data)

    source = tmp_path / "energy.docx"
    document = Document()
    document.add_paragraph("Energy 15 kW")
    document.save(source)
    provider = Provider(settings, transport=httpx.MockTransport(handler))
    try:
        result = TranslationEngine(settings, provider=provider).translate(
            source, tmp_path / "out", Options(source_language="en", target_language="uk", auto_glossary=False)
        )
    finally:
        provider.close()
    assert calls == [settings.model, settings.review_model or settings.model]
    assert Document(result.output).paragraphs[0].text == "Енергія 15 kW"


@pytest.mark.parametrize("output", [
    [_message("{}", status="incomplete")],
    [_message("{}", phase="commentary")],
    [_message("{}", role="user")],
    [_message("{}"), _message("{}")],
    [{"type": "function_call"}, _message("{}")],
    [{"content": [{"type": "refusal", "refusal": "private"}]}],
])
def test_responses_rejects_non_final_output_even_when_it_contains_valid_json(output):
    data = {"status": "completed", "output": output}
    settings = Settings(api_key="fixture", **preset_settings("openai"))
    provider = Provider(settings, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data)))
    try:
        with pytest.raises(FormaError) as error:
            provider.complete("Translate", {}, TRANSLATION_SCHEMA)
        assert "private" not in str(error.value)
    finally:
        provider.close()


def test_claude_schema_failure_preserves_usage_and_rejects_partial_content():
    body = {"stop_reason": "schema_enforcement_failed", "content": [],
            "usage": {"input_tokens": 45, "output_tokens": 13}}
    settings = Settings(api_key="fixture", **preset_settings("anthropic"))
    provider = Provider(settings, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)))
    try:
        with pytest.raises(FormaError):
            provider.complete("Translate", {}, TRANSLATION_SCHEMA)
        assert (provider.input_tokens, provider.output_tokens) == (45, 13)
        assert len(provider.usage_records) == 1
    finally:
        provider.close()
