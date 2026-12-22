"""Stateless Responses API parsing for document and PDF requests."""

from __future__ import annotations


def response_text(data: dict) -> tuple[str, str]:
    """Extract one final assistant answer or an explicit non-success finish reason."""
    if not isinstance(data, dict):
        raise ValueError("Invalid response")
    status = data.get("status")
    details = data.get("incomplete_details")
    if status == "incomplete" and isinstance(details, dict):
        if details.get("reason") == "max_output_tokens":
            return "length", ""
        if details.get("reason") == "content_filter":
            return "content_filter", ""
    if status != "completed" or details is not None or data.get("error") is not None:
        raise ValueError("Unfinished response")
    output = data.get("output")
    if not isinstance(output, list):
        raise ValueError("Invalid output")
    final = None
    for item in output:
        if not isinstance(item, dict):
            raise ValueError("Invalid output item")
        if item.get("type") == "reasoning" and item.get("status") in (None, "completed"):
            continue
        if item.get("status", "completed") != "completed":
            raise ValueError("Unfinished output")
        if item.get("type", "message") != "message" or item.get("role", "assistant") != "assistant":
            raise ValueError("Unexpected output item")
        parts = item.get("content")
        if not isinstance(parts, list) or not parts:
            raise ValueError("Missing assistant content")
        texts = []
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError("Invalid content")
            if part.get("type") == "refusal":
                return "content_filter", ""
            if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                raise ValueError("Unexpected content")
            texts.append(part["text"])
        phase = item.get("phase")
        if phase == "commentary":
            continue
        if phase not in (None, "final_answer") or final is not None:
            raise ValueError("Ambiguous final answer")
        final = "".join(texts)
    if final is None:
        raise ValueError("Missing translation")
    return "stop", final
