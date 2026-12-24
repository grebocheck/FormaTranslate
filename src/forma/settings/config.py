from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values
from platformdirs import user_data_path

from forma.core.models import FormaError, valid_profile_text, validate_instructions
from forma.persistence.files import atomic_json
from forma.providers.presets import PRESET_IDS, preset_settings
from forma.settings.connection import same_connection
from forma.settings.defaults import OPENAI_BASE_URL, official_openai_profile

STRING_PREFERENCES = {
    "base_url",
    "model",
    "api_mode",
    "response_format",
    "review_model",
    "babeldoc_path",
    "scan_converter_path",
    "scan_provider",
    "abbyy_path",
    "ui_theme",
    "reasoning_effort",
    "credential_mode",
    "output_folder",
    "ui_language",
    "provider_preset",
    "translation_instructions",
    "memory_project_id",
    "connection_identity",
    "legacy_connection_base",
    "legacy_connection_mode",
}
NUMBER_PREFERENCES = {
    "max_output_tokens",
    "timeout",
    "max_parallel_requests",
    "parallel_documents",
    "requests_per_minute",
}
BOOL_PREFERENCES = {"abbyy_extended_cli_confirmed", "remember_key"}
_preferences_lock = threading.RLock()
ENV_FIELDS = {
    "base_url": "OPENAI_BASE_URL",
    "model": "OPENAI_MODEL",
    "api_mode": "FORMA_API_MODE",
    "response_format": "FORMA_RESPONSE_FORMAT",
    "review_model": "FORMA_REVIEW_MODEL",
    "reasoning_effort": "FORMA_REASONING_EFFORT",
    "max_output_tokens": "FORMA_MAX_OUTPUT_TOKENS",
    "timeout": "FORMA_REQUEST_TIMEOUT",
    "babeldoc_path": "FORMA_BABELDOC_PATH",
    "scan_converter_path": "FORMA_SCAN_CONVERTER_PATH",
    "scan_provider": "FORMA_SCAN_PROVIDER",
    "abbyy_path": "FORMA_ABBYY_PATH",
    "max_parallel_requests": "FORMA_MAX_PARALLEL_REQUESTS",
    "parallel_documents": "FORMA_PARALLEL_DOCUMENTS",
    "provider_preset": "FORMA_PROVIDER_PRESET",
    "requests_per_minute": "FORMA_REQUESTS_PER_MINUTE",
}


def _environment_connection(values) -> tuple[str, str, str]:
    """Resolve a named CLI profile without moving any key to a new service."""
    preset = preset_settings(values.get("FORMA_PROVIDER_PRESET", ""))
    mode = values.get("FORMA_API_MODE") or preset.get("api_mode", "chat")
    base = values.get("OPENAI_BASE_URL")
    if not base:
        route = preset if preset.get("api_mode") == mode else preset_settings(mode)
        base = route.get("base_url", OPENAI_BASE_URL)

    # The legacy generic key belongs to the explicitly configured route or
    # OpenAI. Only a provider-specific key can follow a matching named preset.
    original_mode = values.get("FORMA_API_MODE") or "chat"
    original_base = values.get("OPENAI_BASE_URL") or preset_settings(original_mode).get(
        "base_url", OPENAI_BASE_URL
    )
    original = same_connection(base, mode, original_base, original_mode)
    native = {
        "gemini": values.get("GEMINI_API_KEY") or values.get("GOOGLE_API_KEY"),
        "anthropic": values.get("ANTHROPIC_API_KEY"),
    }.get(mode)
    if native and (original or (preset and same_connection(base, mode, preset["base_url"], preset["api_mode"]))):
        return base, mode, native
    return base, mode, (values.get("OPENAI_API_KEY") or "") if original else ""


def _apply_connection_defaults(fields, preferences, values):
    # A saved/explicit model (including a blank) describes an existing setup.
    # Never add a different editor or an effort level to a user-selected model.
    if "model" in preferences or ("OPENAI_MODEL" in values and not values.get("FORMA_PROVIDER_PRESET")):
        return
    identifier = fields["provider_preset"]
    if "provider_preset" not in preferences and "FORMA_PROVIDER_PRESET" not in values:
        mode = fields["api_mode"]
        if mode in {"gemini", "anthropic"} and "api_mode" in preferences:
            # Don't turn an incomplete legacy native profile into a billable one.
            return
        identifier = mode if mode in {"gemini", "anthropic"} else "openai"
    preset = preset_settings(identifier)
    if not preset or not same_connection(
        fields["base_url"], fields["api_mode"], preset["base_url"], preset["api_mode"]
    ):
        return
    fields["provider_preset"] = identifier
    for name, default in preset.items():
        if "OPENAI_MODEL" in values and name not in {
            "timeout", "max_parallel_requests", "parallel_documents", "requests_per_minute"
        }:
            continue
        if name not in preferences and ENV_FIELDS[name] not in values:
            fields[name] = default


def data_directory(*, create: bool = True) -> Path:
    path = Path(os.environ.get("FORMA_DATA_DIR") or user_data_path("Forma", "Forma"))
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def default_env_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / ".env"
    return Path.cwd() / ".env"


@dataclass(frozen=True)
class Settings:
    api_key: str = field(default="", repr=False)
    base_url: str = OPENAI_BASE_URL
    # Keep direct custom/native Settings construction neutral. New OpenAI
    # profile defaults are applied by load(), with explicit blanks preserved.
    model: str = ""
    api_mode: str = "chat"
    response_format: str = "auto"
    review_model: str = ""
    translation_instructions: str = ""
    memory_project_id: str = ""
    reasoning_effort: str = ""
    max_output_tokens: int = 0
    timeout: float = 180
    max_parallel_requests: int = 8
    parallel_documents: int = 2
    provider_preset: str = "custom"
    requests_per_minute: int = 0
    babeldoc_path: str = ""
    scan_converter_path: str = ""
    scan_provider: str = "auto"
    abbyy_path: str = ""
    abbyy_extended_cli_confirmed: bool = False
    env_path: Path = field(default_factory=default_env_path)
    key_source: str = ""
    key_stored: bool = False
    remember_key: bool = True
    credential_status: str = ""
    legacy_connection: tuple[str, str] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def load(cls, env_path: Path | None = None, *, load_credentials: bool = True) -> Settings:
        from forma.settings.connection import legacy_connection_urls
        from forma.settings.credentials import CredentialError, load_api_key

        path = env_path or default_env_path()
        values = {**dotenv_values(path), **os.environ}
        # An explicit CLI --env is a reproducible override; the default GUI/CLI
        # path instead respects parameters saved by the user in the application.
        preferences = load_preferences() if env_path is None else {}
        defaults = cls()
        environment_base, environment_mode, environment_key = _environment_connection(values)
        fields = {
            name: preferences.get(name, values.get(env_name) or getattr(defaults, name))
            for name, env_name in ENV_FIELDS.items()
        }
        fields["base_url"] = preferences.get("base_url", environment_base)
        fields["api_mode"] = preferences.get("api_mode", environment_mode)
        _apply_connection_defaults(fields, preferences, values)
        fields["translation_instructions"] = preferences.get("translation_instructions", "")
        fields["memory_project_id"] = preferences.get("memory_project_id", "")
        fields["abbyy_extended_cli_confirmed"] = preferences.get("abbyy_extended_cli_confirmed", False)
        legacy = None
        legacy_base = preferences.get("legacy_connection_base")
        legacy_mode = preferences.get("legacy_connection_mode")
        if isinstance(legacy_base, str) and legacy_mode in {"chat", "responses", "gemini", "anthropic"}:
            legacy = (legacy_mode, legacy_base)
        elif not preferences.get("connection_identity") and preferences.get("base_url"):
            # An old saved profile proves its selected protocol. A newly chosen
            # protocol at the same host must not adopt an untyped old vault key.
            saved_mode = preferences.get("api_mode", "chat")
            if saved_mode == fields["api_mode"]:
                legacy = (saved_mode, preferences["base_url"])
        fields["legacy_connection"] = legacy
        try:
            timeout = float(fields["timeout"])
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise FormaError("Час очікування API має бути додатним скінченним числом.") from None
        try:
            raw_tokens = fields["max_output_tokens"]
            max_tokens = int(raw_tokens)
            if (
                isinstance(raw_tokens, bool)
                or str(max_tokens) != str(raw_tokens).strip()
                or max_tokens < 0
            ):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise FormaError("Ліміт вихідних токенів має бути цілим невід’ємним числом.") from None
        fields.update(timeout=timeout, max_output_tokens=max_tokens)
        try:
            raw_rpm = fields["requests_per_minute"]
            rpm = int(raw_rpm)
            if (
                isinstance(raw_rpm, bool)
                or str(rpm) != str(raw_rpm).strip()
                or not 0 <= rpm <= 6000
            ):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise FormaError("Запити за хвилину: вкажіть ціле число від 0 до 6000.") from None
        fields["requests_per_minute"] = rpm
        for name, limit, label in (
            ("max_parallel_requests", 16, "Паралельні запити"),
            ("parallel_documents", 4, "Паралельні документи"),
        ):
            raw = fields[name]
            try:
                value = int(raw)
                if (
                    isinstance(raw, bool)
                    or str(value) != str(raw).strip()
                    or not 1 <= value <= limit
                ):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise FormaError(f"{label}: вкажіть ціле число від 1 до {limit}.") from None
            fields[name] = value
        key, source, stored, status = "", "", False, "Ключ ще не задано"
        mode = preferences.get("credential_mode")
        fields["remember_key"] = mode == "keyring" or (
            mode != "session" and preferences.get("remember_key", mode != "none")
        )
        if mode == "keyring":
            if not load_credentials:
                return cls(**fields, env_path=path, key_source="pending_keyring",
                           credential_status="Ключ збережено в системному сховищі")
            try:
                proof = cls(base_url=fields["base_url"], api_mode=fields["api_mode"], legacy_connection=legacy)
                key = load_api_key(fields["base_url"], fields["api_mode"], legacy_urls=legacy_connection_urls(proof))
                stored = bool(key)
                source = "keyring" if key else ""
                status = (
                    "Ключ збережено в системному сховищі"
                    if key
                    else "У системному сховищі немає ключа для цієї адреси API"
                )
            except CredentialError as exc:
                status = str(exc)
        elif mode == "session":
            status = "Ключ попередньої сесії не зберігався; введіть його знову"
        elif mode != "none":
            if same_connection(fields["base_url"], fields["api_mode"], environment_base, environment_mode):
                key = environment_key
                source = "environment" if key else ""
                status = "Ключ завантажено зі змінних середовища або .env" if key else status
        return cls(
            **fields,
            api_key=key,
            env_path=path,
            key_source=source,
            key_stored=stored,
            credential_status=status,
        )

    def validate_model_effort(self, model: str) -> None:
        if (
            self.reasoning_effort == "none"
            and re.fullmatch(r"gpt-6\.2-sol(?:-\d{4}-\d{2}-\d{2})?", model)
            and official_openai_profile(self.base_url, self.api_mode)
        ):
            raise FormaError(
                "GPT-6.2 Sol не дозволяє вимкнути міркування (none). Виберіть «Низький» (low) або «За замовчуванням»."
            )

    def validate(self, *, require_connection: bool = True, review: bool = False) -> None:
        from forma.settings.credentials import canonical_endpoint

        validate_instructions(self.translation_instructions)
        if self.scan_provider not in {"auto", "forma", "abbyy", "abbyy_extended"}:
            raise FormaError("Оберіть спосіб розпізнавання PDF у налаштуваннях OCR.")
        if type(self.abbyy_extended_cli_confirmed) is not bool:
            raise FormaError("Підтвердження ліцензії ABBYY має бути явним вибором.")
        if self.scan_provider == "abbyy_extended" and not self.abbyy_extended_cli_confirmed:
            raise FormaError("Автоматичне збереження DOCX потребує окремої ліцензії ABBYY Extended CLI. Використайте звичайний режим ABBYY або підтвердьте її наявність.")
        if self.provider_preset not in PRESET_IDS:
            raise FormaError("Невідомий пресет провайдера. Оберіть його знову в налаштуваннях.")
        if (
            isinstance(self.requests_per_minute, bool)
            or not isinstance(self.requests_per_minute, int)
            or not 0 <= self.requests_per_minute <= 6000
        ):
            raise FormaError("Запити за хвилину: вкажіть ціле число від 0 до 6000.")

        for value, limit, label in (
            (self.max_parallel_requests, 16, "Паралельні запити"),
            (self.parallel_documents, 4, "Паралельні документи"),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= limit:
                raise FormaError(f"{label}: вкажіть ціле число від 1 до {limit}.")

        canonical_endpoint(self.base_url, self.api_mode)
        parsed = urlparse(self.base_url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username:
            raise FormaError("Вкажіть коректну адресу API, наприклад https://api.openai.com/v1.")
        if parsed.query or parsed.fragment:
            raise FormaError("Адреса API не має містити query-параметрів або фрагментів.")
        if not all(valid_profile_text(value) for value in (self.model, self.review_model)):
            raise FormaError("Назва моделі має містити до 256 символів без керівних знаків.")
        if require_connection and not self.model.strip():
            raise FormaError("Вкажіть модель у налаштуваннях застосунку.")
        if (
            require_connection
            and parsed.hostname
            in {
                "api.openai.com",
                "api.anthropic.com",
                "generativelanguage.googleapis.com",
            }
            and not self.api_key
        ):
            raise FormaError("Введіть API-ключ у налаштуваннях підключення.")
        if self.api_mode not in ("chat", "responses", "gemini", "anthropic"):
            raise FormaError("Режим API має бути chat, responses, gemini або anthropic.")
        if self.response_format not in ("auto", "strict", "json", "plain"):
            raise FormaError("Формат відповіді має бути auto, strict, json або plain.")
        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, (int, float))
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            raise FormaError("Час очікування API має бути додатним скінченним числом.")
        if self.reasoning_effort not in (
            "",
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ):
            raise FormaError("Некоректний рівень міркування моделі.")
        if require_connection:
            self.validate_model_effort(self.model)
            if review:
                self.validate_model_effort(self.review_model)
        if (
            isinstance(self.max_output_tokens, bool)
            or not isinstance(self.max_output_tokens, int)
            or self.max_output_tokens < 0
        ):
            raise FormaError("Ліміт вихідних токенів має бути цілим невід’ємним числом.")

    def with_overrides(self, **kwargs) -> Settings:
        return replace(self, **kwargs)


def save_preferences(values: dict) -> None:
    with _preferences_lock:
        safe = _safe_preferences(values)
        path = data_directory() / "preferences.json"
        atomic_json(path, safe)


def update_preferences(values: dict) -> None:
    """Merge a preference delta atomically with other application writers."""
    with _preferences_lock:
        save_preferences({**load_preferences(), **values})


def _safe_preferences(values: dict) -> dict:
    safe = {}
    for key, value in values.items():
        if key in BOOL_PREFERENCES and type(value) is bool:
            safe[key] = value
        elif key in STRING_PREFERENCES and isinstance(value, str):
            if key != "credential_mode" or value in {"keyring", "session", "none"}:
                safe[key] = value
        elif (
            key in NUMBER_PREFERENCES
            and isinstance(value, (int, float, str))
            and not isinstance(value, bool)
        ):
            if not isinstance(value, float) or math.isfinite(value):
                safe[key] = value
    return safe


def load_preferences() -> dict:
    path = data_directory() / "preferences.json"
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
        return _safe_preferences(values) if isinstance(values, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}
