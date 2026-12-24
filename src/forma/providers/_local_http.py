"""Fixed loopback requests for optional local setup. No provider settings or credentials."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from contextlib import closing, contextmanager, suppress

from forma.core.models import Cancelled, FormaError

OLLAMA_MODELS = ("qwen3:4b-instruct", "qwen2.5:7b")
_HOST = "127.0.0.1"
_CATALOGS = {"ollama": (11434, "/api/tags"), "lmstudio": (1234, "/api/v1/models")}
_CATALOG_LIMIT = 2 * 1024 * 1024
_LINE_LIMIT = 64 * 1024
_INSPECT_TIMEOUT = 3.0
_PULL_TIMEOUT = 6 * 60 * 60


class LocalSetupError(FormaError):
    """Only a fixed code may reach the UI, never a local server's error body."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def check_cancelled(closed, cancelled):
    if closed.is_set() or (cancelled is not None and cancelled.is_set()):
        raise Cancelled()


@contextmanager
def _interruptible(sock, closed, cancelled, timeout):
    # Closing HTTPConnection by itself doesn't wake a thread blocked in a
    # buffered readline. Shutdown works during both headers and streamed data.
    deadline = time.monotonic() + timeout
    finished = threading.Event()

    def monitor():
        while not finished.wait(0.05):
            if (closed.is_set() or (cancelled is not None and cancelled.is_set())
                    or time.monotonic() >= deadline):
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                return

    watcher = threading.Thread(target=monitor, name="forma-local-http", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        finished.set()
        watcher.join()
        check_cancelled(closed, cancelled)
        if time.monotonic() >= deadline:
            raise LocalSetupError("timeout")


@contextmanager
def _response(service, closed, cancelled, *, model=None):
    check_cancelled(closed, cancelled)
    if service not in _CATALOGS or (model is not None and service != "ollama"):
        raise LocalSetupError("unavailable")
    if model is not None and (type(model) is not str or model not in OLLAMA_MODELS):
        raise LocalSetupError("download")
    port, path = _CATALOGS[service]
    pulling = model is not None
    failure = "download" if pulling else "unavailable"
    # HTTPConnection uses a direct TCP connection, has no environment proxy or
    # netrc support, and never follows redirects. Never accept an arbitrary URL.
    with closing(http.client.HTTPConnection(_HOST, port, timeout=0.75)) as conn:
        try:
            conn.connect()
        except ConnectionRefusedError:
            if pulling:
                raise LocalSetupError("unavailable") from None
            yield None
            return
        except TimeoutError:
            raise LocalSetupError("timeout") from None
        except OSError:
            raise LocalSetupError("unavailable") from None
        try:
            conn.sock.settimeout(90 if pulling else _INSPECT_TIMEOUT)
            deadline = _PULL_TIMEOUT if pulling else _INSPECT_TIMEOUT
            with _interruptible(conn.sock, closed, cancelled, deadline):
                check_cancelled(closed, cancelled)
                headers = {"Connection": "close"}
                if pulling:
                    body = json.dumps({"model": model, "stream": True, "insecure": False}).encode()
                    headers["Content-Type"] = "application/json"
                    conn.request("POST", "/api/pull", body, headers)
                else:
                    conn.request("GET", path, headers=headers)
                with conn.getresponse() as response:
                    if response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity":
                        raise LocalSetupError(failure)
                    yield response
        except TimeoutError:
            raise LocalSetupError("timeout") from None
        except (OSError, http.client.HTTPException, ValueError, RecursionError, OverflowError):
            raise LocalSetupError(failure) from None


def catalog(service, closed, cancelled):
    with _response(service, closed, cancelled) as response:
        if response is None:
            return None
        if response.length is not None and response.length > _CATALOG_LIMIT:
            raise LocalSetupError("unavailable")
        data = response.read(_CATALOG_LIMIT + 1)
        if len(data) > _CATALOG_LIMIT or response.length:
            raise LocalSetupError("unavailable")
        body = json.loads(data)
        if not isinstance(body, dict) or "error" in body or not isinstance(body.get("models"), list):
            raise LocalSetupError("unavailable")
        return body["models"]


def pull(model, progress, closed, cancelled):
    last = 0
    success = False
    progress(0, "download")
    with _response("ollama", closed, cancelled, model=model) as response:
        while True:
            check_cancelled(closed, cancelled)
            line = response.readline(_LINE_LIMIT + 1)
            if not line:
                break
            if len(line) > _LINE_LIMIT:
                raise LocalSetupError("download")
            if not line.strip():
                continue
            event = json.loads(line)
            if (not isinstance(event, dict) or "error" in event or success
                    or not isinstance(event.get("status"), str)):
                raise LocalSetupError("download")
            status = event["status"]
            success = status == "success"
            total, completed = event.get("total", 0), event.get("completed", 0)
            if type(total) is not int or type(completed) is not int or not 0 <= completed <= total:
                raise LocalSetupError("download")
            # Totals describe layers. Reserve the final two steps for checksum
            # verification and confirmation in a newly fetched local catalog.
            if success or status.startswith(("verifying", "writing manifest")):
                percent = 99
            elif total:
                percent = min(98, completed * 100 // total)
            else:
                continue
            if percent > last:
                last = percent
                progress(percent, "verify" if percent == 99 else "download")
        if not success or response.length:
            raise LocalSetupError("download")
