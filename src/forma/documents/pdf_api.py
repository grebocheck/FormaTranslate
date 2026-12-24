"""Private, short-lived Chat Completions adapter for the external PDF engine.

BabelDOC 0.7.1 has no CLI controls for the native Chat reasoning_effort field,
request timeout or completion budget. Keep its prompts and layout pipeline intact
while applying the same explicit provider settings as Forma's Office translator.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import hmac
import json
import math
import secrets
import socket
import threading
import time
from collections import Counter
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from forma.accounting.context import current_attribution, usage_context
from forma.accounting.usage import record_attempt, token_counts
from forma.core.models import FormaError, Options
from forma.documents.pdf_responses import responses_completion, responses_request
from forma.providers.client import JobControl, retry_delay
from forma.providers.protocol import (
    adapt_chat_request,
    api_base,
    native_retry_delay,
    normalize_response,
    rate_limit_key,
    request_headers,
    terminal_quota_error,
)
from forma.settings.connection import is_loopback_url
from forma.translation.quality import QUANTITY_UNIT_MESSAGE, quantity_units_conflict

MAX_BODY = 4 * 1024 * 1024
MAX_RESPONSE = 8 * 1024 * 1024
REASONING_MODELS = ("gpt-5", "gpt-6", "o1", "o3", "o4")
_INVALID_REQUEST = "API відхилив параметри PDF-запиту. Перевірте модель, ліміт відповіді та режим міркування."
_INVALID_RESPONSE = "API повернув некоректну відповідь PDF-перекладу. Перевірте модель і режим API."
_CLASSIC_SYSTEM = "You are a professional,authentic machine translation engine."
_CLASSIC_PREFIX = ";; Treat next line as plain text input and translate it into "
_CLASSIC_SUFFIX = (
    ", output translation ONLY. If translation is unnecessary (e.g. proper nouns, codes, "
    "{{1}}, etc. ), return the original text. NO explanations. NO notes. "
)


def provider_base(url):
    base = url.rstrip("/")
    for suffix in ("/chat/completions", "/responses"):
        base = base.removesuffix(suffix)
    return base


def completion_body(body: dict, settings) -> dict:
    body = {**body, "model": settings.model}
    reasoning_model = settings.model.startswith(REASONING_MODELS)
    if settings.reasoning_effort and reasoning_model:
        body["reasoning_effort"] = settings.reasoning_effort
    if settings.max_output_tokens:
        body.pop("max_tokens", None)
        body["max_completion_tokens"] = settings.max_output_tokens
    elif reasoning_model and "max_tokens" in body:
        # Preserve BabelDOC's limit, using the native reasoning-model spelling.
        body["max_completion_tokens"] = body.pop("max_tokens")
    return body


def completion_error(data: bytes) -> str:
    try:
        choices = json.loads(data).get("choices", [])
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            reason = choice.get("finish_reason")
            message = choice.get("message") or {}
            if reason == "length":
                return (
                    "Відповідь PDF-перекладача обірвалася через ліміт токенів. "
                    "Збільште ліміт відповіді або перевірте режим міркування моделі; "
                    "неповний переклад не збережено."
                )
            if reason == "content_filter" or (isinstance(message, dict) and message.get("refusal")):
                return "API відмовив у перекладі фрагмента PDF. Неповний переклад не збережено."
            if reason not in ("stop", None):
                return _INVALID_RESPONSE
            if isinstance(message, dict) and "content" in message:
                content = message["content"]
                if not isinstance(content, str) or not content.strip():
                    return "API повернув порожній переклад PDF. Перевірте модель і ліміт відповіді."
    except (ValueError, AttributeError, TypeError):
        pass
    return ""


def _classic_quantity_error(body: dict, data: bytes) -> str:
    """Only BabelDOC 0.7.1's exact classic prompt exposes a verified source span.

    Its arbitrary do_llm_translate prompts have no such contract and stay opaque.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or len(messages) != 2:
        return ""
    if messages[0] != {"role": "system", "content": _CLASSIC_SYSTEM}:
        return ""
    user = messages[1]
    if not isinstance(user, dict) or set(user) != {"role", "content"} or user["role"] != "user":
        return ""
    content = user["content"]
    if not isinstance(content, str):
        return ""
    header, delimiter, source = content.partition("Input:\n\n")
    if not delimiter or not header.startswith(_CLASSIC_PREFIX) or not header.endswith(_CLASSIC_SUFFIX):
        return ""
    language = header[len(_CLASSIC_PREFIX):-len(_CLASSIC_SUFFIX)]
    try:
        Options(target_language=language).validate()
        choices = json.loads(data).get("choices", [])
        translated = choices[0]["message"]["content"]
    except (FormaError, ValueError, TypeError, IndexError, KeyError, AttributeError):
        return ""
    return QUANTITY_UNIT_MESSAGE if isinstance(translated, str) and quantity_units_conflict(source, translated) else ""


def _redact(data, secret):
    if not secret:
        return data

    def clean(value):
        if isinstance(value, str):
            return value.replace(secret, "[REDACTED]")
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {clean(key): clean(item) for key, item in value.items()}
        return value

    try:
        return json.dumps(clean(json.loads(data)), ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        # Non-JSON error pages may echo arbitrary escaped authentication data.
        return b'{"error":{"message":"Invalid response from PDF provider"}}'


def _retry_headers(headers):
    """Only valid retry durations/dates may reach the local engine or its logs."""
    result = {}
    for key in ("retry-after", "retry-after-ms"):
        value = headers.get(key)
        if not value or len(value) > 128 or "\n" in value or "\r" in value:
            continue
        try:
            numeric = float(value)
            valid = math.isfinite(numeric) and numeric >= 0
        except ValueError:
            try:
                valid = key == "retry-after" and math.isfinite(
                    parsedate_to_datetime(value).timestamp()
                )
            except (ValueError, TypeError, OverflowError):
                valid = False
        if valid:
            result[key] = value
    return result


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, bridge):
        self.bridge = bridge
        self.connections = set()
        self.workers = set()
        self.connections_lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _Handler)

    def process_request(self, request, client_address):
        with self.connections_lock:
            self.connections.add(request)
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        with self.connections_lock:
            self.workers.add(threading.current_thread())
        request.settimeout(10)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.connections_lock:
                self.connections.discard(request)
                self.workers.discard(threading.current_thread())

    def close_connections(self):
        with self.connections_lock:
            connections = list(self.connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()

    def join_workers(self):
        deadline = time.monotonic() + 1
        with self.connections_lock:
            workers = list(self.workers)
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))


class _Handler(BaseHTTPRequestHandler):
    # Closing after each response bounds idle local connections during teardown.
    protocol_version = "HTTP/1.0"

    def log_message(self, *_):
        pass

    def _reply(self, status, data, headers=None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            for key in ("retry-after", "retry-after-ms"):
                if headers and key in headers:
                    self.send_header(key, headers[key])
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass
        self.close_connection = True

    def do_POST(self):
        bridge = self.server.bridge
        if not hmac.compare_digest(
            self.headers.get("Authorization", "").encode("utf-8"),
            f"Bearer {bridge.token}".encode(),
        ):
            self._reply(401, b'{"error":{"message":"Local PDF authorization required"}}')
            return
        if self.path != "/v1/chat/completions":
            self._reply(404, b'{"error":{"message":"Unsupported PDF API path"}}')
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
            if self.headers.get("Transfer-Encoding") or not 0 < length <= MAX_BODY:
                self._reply(413, b'{"error":{"message":"Invalid PDF request size"}}')
                return
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            body = json.loads(raw)
            if not isinstance(body, dict) or body.get("stream"):
                raise ValueError
        except (ValueError, OSError):
            self._reply(400, b'{"error":{"message":"Invalid PDF API request"}}')
            return
        if bridge.closing:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(bridge._forward(body), bridge.loop)
            status, data, headers = future.result()
        except (concurrent.futures.CancelledError, RuntimeError):
            return
        except Exception:
            # Exceptions may contain URLs or echoed credentials; never return them.
            self._reply(502, b'{"error":{"message":"PDF provider request failed"}}')
            return
        self._reply(status, data, headers)


class PDFAPI:
    def __init__(self, settings, workers, *, control=None):
        self.settings, self.workers = settings, workers
        self.usage_attribution = current_attribution()
        self.control = control if control is not None else JobControl(workers)
        self.native = settings.api_mode in ("gemini", "anthropic")
        self.responses = settings.api_mode == "responses"
        self.closing = False
        self.fatal_error = ""
        self.upstream_base = api_base(settings) if self.native else provider_base(settings.base_url)
        self.rate_limit_key = rate_limit_key(settings)
        self.token = secrets.token_urlsafe(32)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.tasks = set()
        self.lock = threading.Lock()
        self.calls = self.active = self.peak = self.input_tokens = self.output_tokens = 0
        self.elapsed = 0.0
        self.statuses = Counter()
        # BabelDOC's cache does not include the upstream URL or our request
        # overrides. Partition it without sending this synthetic ID upstream.
        identity = {
            "protocol": 1,
            "base_url": self.upstream_base,
            "model": settings.model,
            "reasoning_effort": settings.reasoning_effort,
            "max_output_tokens": settings.max_output_tokens,
        }
        if settings.translation_instructions.strip():
            identity["instructions_sha256"] = hashlib.sha256(
                settings.translation_instructions.encode()
            ).hexdigest()
        if self.native or self.responses:
            identity.update(protocol=2, api_mode=settings.api_mode)
        # Keep previous Chat cache identities: pacing and the new provider UI
        # do not change those translations or justify paying to recreate them.
        fingerprint = hashlib.sha256(
            json.dumps(
                identity,
                sort_keys=True,
            ).encode()
        ).hexdigest()[:16]
        self.cache_model = f"{settings.model}-forma-{fingerprint}"

    def __enter__(self):
        self.thread.start()
        try:
            asyncio.run_coroutine_threadsafe(self._open(), self.loop).result(timeout=5)
            self.server = _Server(self)
            self.server_thread = threading.Thread(
                target=lambda: self.server.serve_forever(poll_interval=0.1), daemon=True
            )
            self.server_thread.start()
        except Exception:
            self._close_loop()
            raise
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        return self

    async def _open(self):
        self.semaphore = asyncio.Semaphore(self.workers)
        self.client = httpx.AsyncClient(
            timeout=self.settings.timeout,
            trust_env=not is_loopback_url(self.upstream_base),
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=self.workers, max_keepalive_connections=self.workers
            ),
        )

    async def _forward(self, original):
        if self.closing:
            raise asyncio.CancelledError
        if self.responses:
            # Reject unsupported worker requests before taking a rate slot or
            # recording an upstream attempt that never happened.
            try:
                body = responses_request(
                    original, self.settings,
                    reasoning_model=self.settings.model.startswith(REASONING_MODELS),
                )
            except ValueError:
                with self.lock:
                    self.fatal_error = _INVALID_REQUEST
                return 400, b'{"error":{"message":"Unsupported PDF API request"}}', {}
        else:
            body = completion_body(original, self.settings)
        task = asyncio.current_task()
        with self.lock:
            self.tasks.add(task)
        try:
            async with self.semaphore:
                if not await self._wait_for_request():
                    return 422, b'{"error":{"message":"PDF translation stopped"}}', {}
                started = time.monotonic()
                with self.lock:
                    self.calls += 1
                    self.active += 1
                    self.peak = max(self.peak, self.active)
                status, data, headers = (
                    502,
                    b'{"error":{"message":"PDF provider request failed"}}',
                    {},
                )
                accounted = False
                try:
                    if self.native:
                        endpoint, body = adapt_chat_request(self.settings, body)
                    else:
                        endpoint = self.upstream_base + ("/responses" if self.responses else "/chat/completions")
                    async with self.client.stream(
                        "POST",
                        endpoint,
                        json=body,
                        headers=request_headers(self.settings),
                    ) as response:
                        content = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(content) + len(chunk) > MAX_RESPONSE:
                                raise ValueError("Response limit exceeded")
                            content.extend(chunk)
                        status, data = response.status_code, bytes(content)
                        headers = _retry_headers(response.headers)
                    accounted = True
                    await asyncio.to_thread(self._record_attempt, data, status=status)
                    self._usage(data)
                    if status == 429:
                        try:
                            error = json.loads(data)
                        except (ValueError, UnicodeError):
                            error = {}
                        if terminal_quota_error(self.settings, error):
                            with self.lock:
                                self.fatal_error = (
                                    "Вичерпано квоту API для PDF-перекладу. "
                                    "Перевірте ліміти проєкту та повторіть пізніше."
                                )
                        else:
                            hint = native_retry_delay(error) if self.native else None
                            delay = retry_delay(httpx.Headers(headers), 0, fallback=hint)
                            if hint is not None and not headers:
                                headers["retry-after"] = str(hint)
                            self.control.defer_requests(self.rate_limit_key, delay)
                    fatal = {
                        400: _INVALID_REQUEST,
                        401: "API відхилив ключ для PDF-перекладу. Перевірте ключ у налаштуваннях.",
                        403: "API заборонив PDF-переклад. Перевірте доступ до вибраної моделі.",
                        404: "API не знайшов модель або адресу PDF-перекладу. Перевірте налаштування.",
                    }.get(status)
                    if fatal:
                        with self.lock:
                            self.fatal_error = fatal
                    if self.native or self.responses:
                        if 200 <= status < 300:
                            try:
                                decoded = json.loads(data)
                                normalized = (
                                    responses_completion(decoded, self.settings.model)
                                    if self.responses else normalize_response(self.settings, decoded)
                                )
                                data = json.dumps(normalized, ensure_ascii=False).encode()
                            except (ValueError, TypeError, RecursionError, FormaError):
                                with self.lock:
                                    self.fatal_error = _INVALID_RESPONSE
                                status, data = (
                                    502,
                                    b'{"error":{"message":"Invalid response from PDF provider"}}',
                                )
                        else:
                            # Native error objects can contain echoed headers, text
                            # or URLs. BabelDOC only needs an OpenAI-shaped error.
                            data = b'{"error":{"message":"PDF provider request failed"}}'
                    data = _redact(data, self.settings.api_key)
                    incomplete = (
                        completion_error(data) or _classic_quantity_error(original, data)
                        if 200 <= status < 300 else ""
                    )
                    if incomplete:
                        with self.lock:
                            self.fatal_error = incomplete
                        # Do not let BabelDOC cache a partial/refused paragraph.
                        status, data = (
                            422,
                            b'{"error":{"message":"Incomplete PDF translation response"}}',
                        )
                except httpx.TimeoutException:
                    status, data = 504, b'{"error":{"message":"PDF provider request timed out"}}'
                except (httpx.HTTPError, ValueError, FormaError):
                    status, data = 502, b'{"error":{"message":"PDF provider request failed"}}'
                finally:
                    if not accounted:
                        # Cancelled/truncated streams may still have incurred a charge.
                        self._record_attempt()
                    with self.lock:
                        self.active -= 1
                        self.elapsed += time.monotonic() - started
                        self.statuses[str(status)] += 1
                return status, data, headers
        finally:
            with self.lock:
                self.tasks.discard(task)

    def _record_attempt(self, data=None, *, status=0):
        # HTTP handlers and the asyncio loop live in separate threads. Bind the
        # operation captured when this document's bridge was created explicitly.
        # BabelDOC owns retry scheduling, so its attempt ordinal is unknown.
        with usage_context(run_id=self.usage_attribution["run_id"],
                           document_id=self.usage_attribution["document_id"], stage="pdf",
                           reason="unknown"):
            record_attempt(self.settings, data, status=status, attempt=0)

    async def _wait_for_request(self):
        # The external pool already owns weighted concurrency slots. Reserve
        # only the shared start-rate gate here, without acquiring those again.
        while True:
            if self.closing or self.control.cancelled.is_set():
                raise asyncio.CancelledError
            with self.lock:
                if self.fatal_error:
                    return False
            if self.control.paused.is_set():
                await asyncio.sleep(0.1)
                continue
            delay = self.control.request_delay(
                self.rate_limit_key, self.settings.requests_per_minute
            )
            if delay <= 0:
                return True
            await asyncio.sleep(min(delay, 0.1))

    def _usage(self, data):
        # Count the upstream envelope before conversion. Rejected translations
        # can still be billed, and output already includes reasoning tokens.
        try:
            decoded = json.loads(data)
            if not isinstance(decoded, dict):
                return
            counts = token_counts(self.settings.api_mode, decoded)
        except (ValueError, RecursionError):
            return
        if counts is not None:
            inputs, _, outputs = counts
            with self.lock:
                self.input_tokens += inputs
                self.output_tokens += outputs

    def summary(self):
        with self.lock:
            return {
                "requests": self.calls,
                "peak_concurrent_requests": self.peak,
                "mean_request_seconds": round(self.elapsed / max(1, self.calls), 3),
                "statuses": dict(self.statuses),
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
            }

    def activity(self):
        """Include queued/cooldown requests so the runner honors intentional waits."""
        with self.lock:
            return self.calls, len(self.tasks)

    def check_error(self):
        with self.lock:
            message = self.fatal_error
        if message:
            raise FormaError(message)

    async def _shutdown(self):
        with self.lock:
            pending = list(self.tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if hasattr(self, "client"):
            await self.client.aclose()

    def _close_loop(self):
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop).result(timeout=3)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=3)
            if not self.thread.is_alive():
                self.loop.close()

    def __exit__(self, *_):
        self.closing = True
        self.server.shutdown()
        self.server.close_connections()
        self.server.server_close()
        self.server_thread.join(timeout=1)
        self._close_loop()
        self.server.join_workers()
