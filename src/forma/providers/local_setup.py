"""Explicit, credential-free local setup. No probing or model downloads on import."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass

from forma.providers._local_http import (
    OLLAMA_MODELS,
    LocalSetupError,
    catalog,
    check_cancelled,
    pull,
)
from forma.providers._local_runtime import OwnedOllama, installed_ollama

_START_TIMEOUT = 25.0
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._@+/-]*(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)?")
_REMOTE = re.compile(r"(?:^|[-:/@.])(?:cloud|remote)(?:$|[-:/@.])", re.IGNORECASE)


@dataclass(frozen=True)
class LocalState:
    service: str
    running: bool
    installed: bool
    models: tuple[str, ...]
    managed: bool


def _known_remote(item: dict) -> bool:
    return (
        any(item.get(k) for k in ("remote_host", "remote_model", "remote", "is_remote", "cloud", "is_cloud"))
        or item.get("is_local") is False
        or item.get("source") in ("cloud", "remote", "lm-link", "lmlink")
    )


def _models(service: str, entries: list) -> tuple[str, ...]:
    # LM Link can transparently forward API calls. The catalog identifies what
    # the server exposes, not the physical location of every inference device.
    models = set()
    for item in entries:
        if not isinstance(item, dict) or _known_remote(item):
            continue
        if service == "ollama":
            name = item.get("name") or item.get("model")
            size = item.get("size")
            caps = item.get("capabilities")
            if (caps and (not isinstance(caps, list) or "completion" not in caps)
                    or item.get("type") in ("embedding", "rerank")):
                continue
            if item.get("model") and item["model"] != name:
                continue
        else:
            if item.get("type") != "llm":
                continue
            name, size = item.get("key"), item.get("size_bytes")
        if (type(size) is int and size > 0 and isinstance(name, str) and len(name) <= 256
                and _MODEL_ID.fullmatch(name) and not _REMOTE.search(name)
                and ".." not in name and "//" not in name):
            models.add(name)
    return tuple(sorted(models, key=lambda name: (name.casefold(), name)))


def _stop(server: OwnedOllama):
    with suppress(OSError, subprocess.SubprocessError):
        server.stop()


class LocalSetup:
    """Run inspect/start/pull in a worker. close() is safe on the UI thread."""

    def __init__(self):
        self._closed = threading.Event()
        self._operation = threading.Lock()
        self._lock = threading.Lock()
        self._server: OwnedOllama | None = None

    @contextmanager
    def _exclusive(self, cancelled):
        check_cancelled(self._closed, cancelled)
        if not self._operation.acquire(blocking=False):
            raise LocalSetupError("unavailable")
        try:
            yield
        finally:
            self._operation.release()

    def inspect(self, service: str) -> LocalState:
        return self._inspect(service, None)

    def _inspect(self, service, cancelled):
        if service not in ("ollama", "lmstudio"):
            raise LocalSetupError("unavailable")
        entries = catalog(service, self._closed, cancelled)
        check_cancelled(self._closed, cancelled)
        running = entries is not None
        installed = installed_ollama() is not None if service == "ollama" else running
        with self._lock:
            owned = self._server
        managed = service == "ollama" and running and owned is not None and owned.running()
        return LocalState(service, running, installed, _models(service, entries or []), managed)

    def start_ollama(self, cancelled: threading.Event | None = None) -> LocalState:
        with self._exclusive(cancelled):
            current = self._inspect("ollama", cancelled)
            if current.running:
                return current
            executable = installed_ollama()
            if executable is None:
                raise LocalSetupError("unavailable")
            with self._lock:
                previous = self._server
                if previous is not None and previous.running():
                    raise LocalSetupError("start")
                self._server = None
            if previous is not None:
                _stop(previous)
            check_cancelled(self._closed, cancelled)
            try:
                server = OwnedOllama(executable)
            except (OSError, KeyError, subprocess.SubprocessError):
                raise LocalSetupError("start") from None
            # Launching the process can race application shutdown. Keep cleanup
            # local until it has replied, then transfer ownership under the lock.
            try:
                deadline = time.monotonic() + _START_TIMEOUT
                while time.monotonic() < deadline:
                    check_cancelled(self._closed, cancelled)
                    if not server.running():
                        raise LocalSetupError("start")
                    try:
                        state = self._inspect("ollama", cancelled)
                    except LocalSetupError as exc:
                        if exc.code == "timeout":
                            continue
                        raise
                    if state.running and server.running():
                        with self._lock:
                            check_cancelled(self._closed, cancelled)
                            self._server = server
                        return LocalState("ollama", True, True, state.models, True)
                    self._closed.wait(0.15)
                raise LocalSetupError("timeout")
            except BaseException:
                _stop(server)
                raise

    def pull_ollama(
        self, model: str, progress: Callable[[int, str], None], cancelled: threading.Event,
    ) -> LocalState:
        if type(model) is not str or model not in OLLAMA_MODELS:
            raise LocalSetupError("download")
        with self._exclusive(cancelled):
            state = self._inspect("ollama", cancelled)
            if not state.running:
                raise LocalSetupError("unavailable")
            if model not in state.models:
                pull(model, progress, self._closed, cancelled)
                state = self._inspect("ollama", cancelled)
                if model not in state.models:
                    raise LocalSetupError("download")
            check_cancelled(self._closed, cancelled)
            progress(100, "verify")
            return state

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            server, self._server = self._server, None
        if server is not None:
            # Non-daemon so normal interpreter shutdown waits for the owned tree,
            # without blocking the GUI on process termination or disk cleanup.
            threading.Thread(target=_stop, args=(server,), name="forma-stop-ollama", daemon=False).start()
