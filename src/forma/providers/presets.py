"""Editable connection defaults; a preset never enables billing or sends a request."""

from __future__ import annotations

from forma.settings.defaults import OPENAI_BASE_URL, OPENAI_REVIEW_MODEL, OPENAI_TRANSLATION_MODEL

# Defaults remain editable. Availability and quotas belong to the provider's
# project/account; RPM here is a local pacing choice, never a promised free quota.
_LOCAL_DEFAULTS = {
    "description": "Мовний сервер на цьому ПК. Запустіть його окремо та виберіть встановлену модель.",
    "apiMode": "chat",
    "model": "",
    "reviewModel": "",
    "responseFormat": "auto",
    "reasoningEffort": "",
    "maxOutputTokens": 0,
    "timeout": 300,
    "maxParallelRequests": 1,
    "parallelDocuments": 1,
    "requestsPerMinute": 0,
}

PRESETS = (
    {
        "id": "custom",
        "label": "Власне підключення",
        "description": "Вкажіть адресу, модель і параметри свого API.",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "description": "Для перекладу й перевірки потрібен ключ OpenAI API. Використання API оплачується окремо від підписки ChatGPT.",
        "baseUrl": OPENAI_BASE_URL,
        "apiMode": "responses",
        "model": OPENAI_TRANSLATION_MODEL,
        "reviewModel": OPENAI_REVIEW_MODEL,
        "responseFormat": "auto",
        "reasoningEffort": "low",
        "maxOutputTokens": 32768,
        "timeout": 180,
        "maxParallelRequests": 4,
        "parallelDocuments": 2,
        "requestsPerMinute": 0,
    },
    {
        **_LOCAL_DEFAULTS,
        "id": "lmstudio",
        "label": "LM Studio (локально)",
        "baseUrl": "http://localhost:1234/v1",
    },
    {
        **_LOCAL_DEFAULTS,
        "id": "ollama",
        "label": "Ollama (локально)",
        "baseUrl": "http://localhost:11434/v1",
    },
    {
        "id": "gemini-free",
        "label": "Google Gemini — Free Tier",
        "description": "Для проєкту Free Tier у Google AI Studio: 1 запит одночасно, до 5 за хвилину. Квоти й оплату визначає Google; пресет не вимикає білінг. Безплатні запити можуть використовуватися Google для покращення продуктів.",
        "baseUrl": "https://generativelanguage.googleapis.com/v1beta",
        "apiMode": "gemini",
        "model": "gemini-3.5-flash-lite",
        "reviewModel": "",
        "responseFormat": "auto",
        "reasoningEffort": "",
        "maxOutputTokens": 16384,
        "timeout": 180,
        "maxParallelRequests": 1,
        "parallelDocuments": 1,
        "requestsPerMinute": 5,
    },
    {
        "id": "gemini",
        "label": "Google Gemini",
        "description": "Пряме підключення до Gemini API. Модель і ліміти можна змінити під свій проєкт Google AI Studio.",
        "baseUrl": "https://generativelanguage.googleapis.com/v1beta",
        "apiMode": "gemini",
        "model": "gemini-3.5-flash-lite",
        "reviewModel": "gemini-helium",
        "responseFormat": "auto",
        "reasoningEffort": "",
        "maxOutputTokens": 32768,
        "timeout": 180,
        "maxParallelRequests": 4,
        "parallelDocuments": 2,
        "requestsPerMinute": 0,
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude",
        "description": "Пряме підключення до Claude API. Потрібен API-ключ Anthropic; доступ і оплату визначає ваш обліковий запис API.",
        "baseUrl": "https://api.anthropic.com/v1",
        "apiMode": "anthropic",
        "model": "claude-sonnet-5-6",
        "reviewModel": "",
        "responseFormat": "auto",
        "reasoningEffort": "",
        "maxOutputTokens": 32768,
        "timeout": 180,
        "maxParallelRequests": 4,
        "parallelDocuments": 2,
        "requestsPerMinute": 0,
    },
)
PRESET_IDS = frozenset(preset["id"] for preset in PRESETS)
PRESET_FIELDS = {
    "base_url": "baseUrl", "api_mode": "apiMode", "model": "model",
    "review_model": "reviewModel", "response_format": "responseFormat",
    "reasoning_effort": "reasoningEffort", "max_output_tokens": "maxOutputTokens",
    "timeout": "timeout", "max_parallel_requests": "maxParallelRequests",
    "parallel_documents": "parallelDocuments", "requests_per_minute": "requestsPerMinute",
}


def preset_settings(identifier: str) -> dict:
    """Use the same editable defaults for desktop, first launch and CLI."""
    for preset in PRESETS:
        if preset["id"] == identifier and identifier != "custom":
            return {field: preset[key] for field, key in PRESET_FIELDS.items()}
    return {}


def provider_presets() -> list[dict]:
    from forma.localization.catalog import translate

    return [
        {
            **preset,
            "label": translate(preset["label"]),
            "description": translate(preset["description"]),
        }
        for preset in PRESETS
    ]
