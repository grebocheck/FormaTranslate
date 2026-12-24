"""Explicit desktop setup actions. No discovery or downloads during startup."""

from __future__ import annotations

import sys
from threading import Event

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from forma.core.models import Cancelled
from forma.providers.local_setup import OLLAMA_MODELS, LocalSetup, LocalSetupError

# Never turn server messages, user input or a model name into a URL.
_OLLAMA_PLATFORM = {"win32": "windows", "darwin": "mac"}.get(sys.platform, "linux")
_URLS = {
    "ollama": f"https://ollama.com/download/{_OLLAMA_PLATFORM}",
    "lmstudio": "https://lmstudio.ai/download",
    "lmstudio-server": "https://lmstudio.ai/docs/developer/core/server",
    "openai": "https://platform.openai.com/api-keys",
    "gemini": "https://aistudio.google.com/apikey",
    "gemini-free": "https://aistudio.google.com/apikey",
    "anthropic": "https://platform.claude.com/keys/api-keys",
}


def open_setup_link(backend, name):
    url = _URLS.get(name)
    if not url or backend._closing:
        return
    if not QDesktopServices.openUrl(QUrl(url)):
        backend._notice("Не вдалося відкрити сторінку в браузері.", "warning")


class SetupWorkflow:
    """Keep a single owner for local service lifetime and cancellation."""

    def __init__(self, backend):
        self.backend = backend
        self.service = LocalSetup()
        self.cancel = Event()
        self.state = {
            "service": "", "operation": "", "progress": -1, "phase": "", "error": "",
            "models": [], "running": False, "installed": False, "managed": False,
            "downloads": list(OLLAMA_MODELS), "selected": "", "checked": False,
        }

    def run(self, service, operation, model):
        backend = self.backend
        if backend.busy or backend._closing or self.state["operation"] or backend._models_busy:
            return
        if service not in ("ollama", "lmstudio") or operation not in ("inspect", "start", "pull"):
            return
        if operation != "inspect" and (service != "ollama" or self.state["service"] != service):
            return
        if operation == "start" and (not self.state["installed"] or self.state["running"]):
            return
        if operation == "pull" and (
            model not in OLLAMA_MODELS or not self.state["running"] or model in self.state["models"]
        ):
            return
        cancelled = self.cancel = Event()
        if operation == "inspect":
            self.state.update(checked=False, models=[], installed=False, managed=False, running=False)
        self.state.update(service=service, operation=operation, error="", phase="", progress=-1, selected="")

        def task(emit):
            previous = None

            def report(percent, phase):
                nonlocal previous
                current = (percent, phase)
                if current != previous and not cancelled.is_set():
                    emit("progress", current)
                    previous = current

            try:
                if operation == "inspect":
                    result = self.service.inspect(service)
                elif operation == "start":
                    result = self.service.start_ollama(cancelled)
                else:
                    result = self.service.pull_ollama(model, report, cancelled)
                emit("result", result)
            except Cancelled:
                emit("failed", "cancelled")
            except LocalSetupError as exc:
                emit("failed", exc.code)

        def receive(kind, value):
            if backend._closing:
                return
            if kind == "result":
                self.state.update(
                    running=value.running, installed=value.installed, models=list(value.models),
                    managed=value.managed, selected=model if model in value.models else "", checked=True,
                )
            elif kind == "progress":
                self.state.update(progress=value[0], phase=value[1])
            else:
                # Do not expose raw provider, process or network failures.
                self.state.update(error=value if kind == "failed" else "unavailable")
            backend.localSetupChanged.emit()

        def finish():
            self.state["operation"] = ""
            backend.localSetupChanged.emit()

        backend._launch(task, handler=receive, done=finish)
        backend.localSetupChanged.emit()

    def close(self):
        self.cancel.set()
        self.service.close()
