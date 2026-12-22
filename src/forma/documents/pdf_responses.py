"""Translate BabelDOC's two text-only Chat request shapes to OpenAI Responses."""

from __future__ import annotations

from forma.accounting.usage import token_counts
from forma.providers.responses import response_text


def responses_request(body: dict, settings, *, reasoning_model: bool) -> dict:
    """Build a stateless request without forwarding arbitrary worker options."""
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) not in (1, 2):
        raise ValueError("Expected a user prompt with optional instructions")
    if body.get("stream") or body.get("n", 1) != 1 or "tools" in body or "functions" in body:
        raise ValueError("Unsupported PDF request")
    inputs = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or set(message) != {"role", "content"}:
            raise ValueError("Invalid PDF message")
        roles = ("user",) if index == len(messages) - 1 else ("system", "developer")
        text = message["content"]
        if message["role"] not in roles or not isinstance(text, str) or not text.strip():
            raise ValueError("Expected a text prompt")
        inputs.append({"role": message["role"], "content": text})
    result = {"model": settings.model, "input": inputs, "store": False}
    maximum = settings.max_output_tokens or body.get("max_completion_tokens", body.get("max_tokens"))
    if maximum is not None:
        if type(maximum) is not int or maximum <= 0:
            raise ValueError("Invalid output limit")
        result["max_output_tokens"] = maximum
    if settings.reasoning_effort and reasoning_model:
        result["reasoning"] = {"effort": settings.reasoning_effort}
    response_format = body.get("response_format")
    if response_format == {"type": "json_object"}:
        result["text"] = {"format": {"type": "json_object"}}
    elif response_format not in (None, {"type": "text"}):
        raise ValueError("Unsupported PDF response format")
    return result


def responses_completion(data: dict, model: str) -> dict:
    """Construct a small Chat envelope, without IDs, reasoning or upstream errors."""
    finish, text = response_text(data)
    result = {
        "model": model,
        "choices": [{
            "index": 0,
            "finish_reason": finish,
            "message": {"role": "assistant", "content": text},
        }],
    }
    counts = token_counts("responses", data)
    if counts is not None:
        inputs, cached, outputs = counts
        result["usage"] = {
            "prompt_tokens": inputs,
            "completion_tokens": outputs,
            "total_tokens": inputs + outputs,
            "prompt_tokens_details": {"cached_tokens": cached},
        }
        details = data["usage"].get("output_tokens_details")
        reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
        if type(reasoning) is int and 0 <= reasoning <= outputs:
            result["usage"]["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return result
