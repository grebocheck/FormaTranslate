"""Offline local setup with synthetic loopback services and fake process handles."""

import json
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from forma.core.models import Cancelled
from forma.providers import _local_http as transport
from forma.providers import _local_runtime as runtime
from forma.providers import local_setup
from forma.providers.local_setup import OLLAMA_MODELS, LocalSetup, LocalSetupError

MODEL = OLLAMA_MODELS[0]
INSTALLED = {"name": MODEL, "model": MODEL, "size": 12345, "capabilities": ["completion"]}


@pytest.fixture
def server(monkeypatch):
    state = SimpleNamespace(
        requests=[], catalog={"models": []}, status=200, lines=[], stall=None, chunked=False,
        waiting=threading.Event(), release=threading.Event(), install=True,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state.requests.append(("GET", self.path, self.headers, None))
            self.send_response(state.status)
            if state.status == 302:
                self.send_header("Location", "/unexpected")
            self.end_headers()
            self.wfile.write(json.dumps(state.catalog).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append(("POST", self.path, self.headers, body))
            if state.stall == "headers":
                state.waiting.set()
                state.release.wait(5)
                return
            self.send_response(200)
            if state.chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for row in state.lines:
                data = (json.dumps(row) + "\n").encode()
                if state.chunked:
                    for part in (data[:8], data[8:]):
                        self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                else:
                    self.wfile.write(data)
            if state.stall == "body":
                self.wfile.write(b'{"status":')
                self.wfile.flush()
                state.waiting.set()
                state.release.wait(5)
            if state.install:
                state.catalog = {"models": [INSTALLED]}
            if state.chunked:
                self.wfile.write(b"0\r\n\r\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        for service, (_, path) in transport._CATALOGS.items():
            monkeypatch.setitem(transport._CATALOGS, service, (http.server_port, path))
        monkeypatch.setattr(local_setup, "installed_ollama", lambda: None)
        try:
            yield state
        finally:
            state.release.set()
            http.shutdown()
            thread.join(2)


def test_setup_is_opt_in_and_uses_only_fixed_loopback_services(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Unrequested I/O")

    monkeypatch.setattr(transport.http.client, "HTTPConnection", unexpected)
    monkeypatch.setattr(local_setup, "installed_ollama", unexpected)
    assert transport._HOST == "127.0.0.1"
    assert transport._CATALOGS == {
        "ollama": (11434, "/api/tags"), "lmstudio": (1234, "/api/v1/models"),
    }
    setup = LocalSetup()
    with pytest.raises(LocalSetupError):
        setup.inspect("http://localhost:4321")
    for name in ("any-model", "qwen3:4b-instruct-cloud", "../model", "Qwen3:4b-instruct", ""):
        with pytest.raises(LocalSetupError, match="download"):
            setup.pull_ollama(name, lambda *_: None, threading.Event())
    setup.close()


def test_catalog_skips_remote_models_and_ignores_credentials_and_proxies(server, monkeypatch):
    for key in ("HTTP_PROXY", "ALL_PROXY", "http_proxy", "all_proxy", "OLLAMA_HOST"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("OLLAMA_API_KEY", "test-only")
    server.catalog["models"] = [
        INSTALLED, INSTALLED, {"name": "large:cloud", "size": 100},
        {"name": "remote-alias", "remote_host": "hidden", "size": 100},
        {"name": "alias", "remote_model": "external", "size": 100},
        {"name": "embedding", "capabilities": ["embedding"], "size": 100},
        {"name": "invalid\nname", "size": 100}, {"name": "empty", "size": 0},
        {"name": "misleading", "model": "secret:cloud", "size": 100},
    ]
    state = LocalSetup().inspect("ollama")
    assert state.running and not state.managed and state.models == (MODEL,)
    (method, path, headers, _), = server.requests
    assert (method, path) == ("GET", "/api/tags")
    assert headers["Host"].startswith("127.0.0.1:")
    assert not {"authorization", "proxy-authorization", "cookie", "x-api-key"} & {
        name.lower() for name in headers
    }


def test_lmstudio_native_catalog_keeps_downloaded_unloaded_llms_only(server):
    model = {"key": "vendor/model", "type": "llm", "size_bytes": 1234, "loaded_instances": []}
    server.catalog["models"] = [
        model, dict(model, key="embedding", type="embedding"),
        dict(model, key="linked", is_remote=True), dict(model, key="no-files", size_bytes=0),
    ]
    state = LocalSetup().inspect("lmstudio")
    assert state.models == ("vendor/model",)
    assert state.running and state.installed and not state.managed
    assert [request[:2] for request in server.requests] == [("GET", "/api/v1/models")]


@pytest.mark.parametrize("status", [302, 401, 404])
def test_foreign_or_protected_server_is_not_followed_or_replaced(server, status, monkeypatch):
    server.status = status
    monkeypatch.setattr(local_setup, "OwnedOllama", lambda *_: pytest.fail("Must not start"))
    with pytest.raises(LocalSetupError) as caught:
        LocalSetup().start_ollama()
    assert caught.value.code == "unavailable"
    assert len(server.requests) == 1


@pytest.mark.parametrize("chunked", [False, True])
def test_explicit_pull_reports_monotone_progress_and_confirms_installation(server, chunked):
    server.chunked = chunked
    server.lines = [
        {"status": "pulling manifest"},
        {"status": "pulling layer", "total": 200, "completed": 100},
        {"status": "pulling another layer", "total": 10, "completed": 1},
        {"status": "verifying sha256 digest"}, {"status": "success"},
    ]
    progress = []
    state = LocalSetup().pull_ollama(MODEL, lambda *args: progress.append(args), threading.Event())
    assert state.models == (MODEL,)
    assert progress == [(0, "download"), (50, "download"), (99, "verify"), (100, "verify")]
    assert [r[:2] for r in server.requests] == [
        ("GET", "/api/tags"), ("POST", "/api/pull"), ("GET", "/api/tags"),
    ]
    assert server.requests[1][3] == {"model": MODEL, "stream": True, "insecure": False}


def test_existing_server_and_model_are_reused_without_spawn_or_download(server, monkeypatch):
    server.catalog = {"models": [INSTALLED]}
    monkeypatch.setattr(local_setup, "OwnedOllama", lambda *_: pytest.fail("Must not start"))
    setup = LocalSetup()
    assert not setup.start_ollama().managed
    setup.pull_ollama(MODEL, lambda *_: None, threading.Event())
    setup.close()
    assert [r[0] for r in server.requests] == ["GET", "GET"]


@pytest.mark.parametrize("lines", [
    [{"status": "pulling layer"}], [{"status": "success"}],
    [{"error": "sensitive upstream text"}], [{"status": "success"}, {"error": "late failure"}],
    [{"status": "pulling", "total": 10, "completed": 20}], [{"status": "x" * 70000}],
])
def test_partial_or_unconfirmed_download_fails_without_leaking_details(server, lines):
    server.lines, server.install = lines, False
    progress = []
    with pytest.raises(LocalSetupError) as caught:
        LocalSetup().pull_ollama(MODEL, lambda n, _: progress.append(n), threading.Event())
    assert caught.value.code == "download"
    assert "sensitive" not in str(caught.value)
    assert 100 not in progress


@pytest.mark.parametrize("stall", ["headers", "body"])
@pytest.mark.parametrize("close", [False, True])
def test_cancel_interrupts_stalled_http_without_waiting_for_server(server, stall, close):
    server.stall = stall
    setup, cancel = LocalSetup(), threading.Event()
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(setup.pull_ollama, MODEL, lambda *_: None, cancel)
        try:
            assert server.waiting.wait(2)
            if close:
                setup.close()
            else:
                cancel.set()
            with pytest.raises(Cancelled):
                task.result(timeout=2)
            assert not server.release.is_set()
        finally:
            server.release.set()


def test_stalled_pull_has_a_deadline_without_cancellation(server, monkeypatch):
    monkeypatch.setattr(transport, "_PULL_TIMEOUT", 0.15)
    server.stall = "body"
    with pytest.raises(LocalSetupError, match="timeout"):
        LocalSetup().pull_ollama(MODEL, lambda *_: None, threading.Event())
    assert server.waiting.is_set() and not server.release.is_set()


def test_refused_connection_is_not_a_running_service(monkeypatch):
    def refuse(*args):
        raise ConnectionRefusedError()

    monkeypatch.setattr(transport.http.client.HTTPConnection, "connect", refuse)
    monkeypatch.setattr(local_setup, "installed_ollama", lambda: None)
    setup = LocalSetup()
    for service in ("ollama", "lmstudio"):
        state = setup.inspect(service)
        assert not state.models and not state.running and not state.installed
    with pytest.raises(LocalSetupError, match="unavailable"):
        setup.start_ollama()


def test_executable_discovery_ignores_path_and_cwd(tmp_path, monkeypatch):
    impostor = tmp_path / ("ollama.exe" if os.name == "nt" else "ollama")
    impostor.write_bytes(b"not an executable")
    impostor.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert impostor not in tuple(runtime._installations())
    assert not runtime._trusted(Path(impostor.name))


def test_app_server_uses_own_profile_and_stops_only_its_process_tree(tmp_path, monkeypatch):
    exe = tmp_path / "ollama"
    process = SimpleNamespace(poll=lambda: None)
    calls, stopped = [], []
    stopping, release, done = threading.Event(), threading.Event(), threading.Event()

    def start(launcher, args, **kwargs):
        calls.append((launcher, args, kwargs))
        return process

    def stop(handle):
        stopped.append(handle)
        stopping.set()
        release.wait(5)
        done.set()

    monkeypatch.setenv("OPENAI_API_KEY", "must-not-pass")
    monkeypatch.setenv("HTTPS_PROXY", "must-not-pass")
    monkeypatch.setenv("LD_LIBRARY_PATH", "must-not-pass")
    monkeypatch.setenv("OLLAMA_HOST", "must-not-pass")
    monkeypatch.setattr(runtime, "_home", lambda: tmp_path)
    monkeypatch.setattr(runtime, "start_worker_tree", start)
    monkeypatch.setattr(runtime, "stop_worker_tree", stop)
    monkeypatch.setattr(local_setup, "installed_ollama", lambda: exe)
    monkeypatch.setattr(local_setup, "catalog", lambda *_: [] if calls else None)
    setup = LocalSetup()
    assert setup.inspect("ollama").installed and not calls
    assert setup.start_ollama().managed
    assert setup.start_ollama().managed
    (launcher, command, options), = calls
    assert launcher is runtime.start_worker and command == [str(exe), "serve"]
    assert options["shell"] is False and options["cwd"] == str(exe.parent)
    assert all(options[k] == subprocess.DEVNULL for k in ("stdin", "stdout", "stderr"))
    env = options["env"]
    assert "must-not-pass" not in env.values()
    assert env["OLLAMA_HOST"] == "127.0.0.1:11434"
    assert env["OLLAMA_NO_CLOUD"] == env["OLLAMA_NOPRUNE"] == "1"
    assert env["OLLAMA_MODELS"] == str(tmp_path / ".ollama" / "models")
    assert Path(env["HOME"]) != tmp_path
    try:
        setup.close()
        setup.close()
        assert stopping.wait(2) and not done.is_set()
        assert stopped == [process]
    finally:
        release.set()
    assert done.wait(2)


def test_cancelled_start_cleans_up_only_the_new_server(monkeypatch, tmp_path):
    cancel = threading.Event()
    stopped = []

    class Starting:
        def __init__(self, path):
            cancel.set()

        def stop(self):
            stopped.append(self)

    monkeypatch.setattr(local_setup, "catalog", lambda *_: None)
    monkeypatch.setattr(local_setup, "installed_ollama", lambda: tmp_path / "ollama")
    monkeypatch.setattr(local_setup, "OwnedOllama", Starting)
    setup = LocalSetup()
    with pytest.raises(Cancelled):
        setup.start_ollama(cancel)
    setup.close()
    assert len(stopped) == 1


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_local_translation_catalog_and_pdf_bypass_environment_proxy(server, monkeypatch, host):
    from forma.documents.pdf_api import PDFAPI
    from forma.providers.catalog import list_models
    from forma.providers.client import Provider
    from forma.settings.config import Settings
    from forma.settings.connection import is_loopback_url

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    server.catalog = {"data": [{"id": "example"}]}
    port, _ = transport._CATALOGS["ollama"]
    settings = Settings(base_url=f"http://{host}:{port}/v1", model="example")
    assert list_models(settings) == ["example"]
    provider = Provider(settings)
    try:
        assert not provider.client.trust_env
    finally:
        provider.close()
    with PDFAPI(settings, 1) as bridge:
        assert not bridge.client.trust_env
    assert is_loopback_url("http://[::1]/v1")
    assert not is_loopback_url("https://localhost.example.org/v1")
