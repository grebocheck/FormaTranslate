"""Discover an installed Ollama without PATH or the current working directory."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

from forma.documents.bundled_runtime import start_worker
from forma.documents.worker_process import start_worker_tree, stop_worker_tree


def _windows_folder(folder: int) -> Path:
    import ctypes

    value = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, folder, None, 0, value):
        raise OSError("Windows folder unavailable")
    path = Path(value.value)
    if not path.is_absolute() or len(path.drive) != 2:
        raise OSError("Expected a local drive")
    return path


def _installations():
    if sys.platform == "win32":
        # CSIDL_LOCAL_APPDATA, CSIDL_PROGRAM_FILES. Ignore environment overrides.
        for folder, subpath in ((0x1C, "Programs/Ollama/ollama.exe"), (0x26, "Ollama/ollama.exe")):
            with suppress(OSError):
                yield _windows_folder(folder) / subpath
    elif sys.platform == "darwin":
        yield Path("/Applications/Ollama.app/Contents/Resources/ollama")
    elif sys.platform.startswith("linux"):
        yield Path("/usr/local/bin/ollama")
        yield Path("/usr/bin/ollama")


def _trusted(path: Path) -> bool:
    if not path.is_absolute() or ".." in path.parts:
        return False
    for entry in (*reversed(path.parents), path):
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        if sys.platform.startswith("linux") and (info.st_uid != 0 or info.st_mode & 0o022):
            return False
    return stat.S_ISREG(info.st_mode) and os.access(path, os.X_OK)


def installed_ollama() -> Path | None:
    for candidate in _installations():
        with suppress(OSError):
            if _trusted(candidate):
                return candidate
    return None


def _home() -> Path:
    if sys.platform == "win32":
        return _windows_folder(0x28)  # CSIDL_PROFILE
    import pwd

    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _environment(private: str) -> dict[str, str]:
    # Only reuse the user's model directory. Keep the server's own configuration,
    # authentication keys, logs and temporary files separate from existing profiles.
    home = _home()
    if not home.is_absolute():
        raise OSError("Expected an absolute user directory")
    env = {
        "HOME": private,
        "TMPDIR": private,
        "OLLAMA_HOST": "127.0.0.1:11434",
        "OLLAMA_NO_CLOUD": "1",
        "OLLAMA_NOPRUNE": "1",
        "OLLAMA_MODELS": str(home / ".ollama" / "models"),
    }
    if sys.platform == "win32":
        windows = _windows_folder(0x24)  # CSIDL_WINDOWS
        env.update(
            USERPROFILE=private, APPDATA=private, LOCALAPPDATA=private, TEMP=private, TMP=private,
            SystemRoot=str(windows), WINDIR=str(windows), PATH=str(windows / "System32"),
        )
    else:
        env["PATH"] = "/usr/bin:/bin"
    return env


class OwnedOllama:
    """A private process tree, never a handle discovered by port or process name."""

    def __init__(self, executable: Path):
        parent = _windows_folder(0x1C) / "Temp" if sys.platform == "win32" else Path("/tmp")
        self._private = tempfile.TemporaryDirectory(prefix="forma-ollama-", dir=parent)
        try:
            self.process = start_worker_tree(
                start_worker, [str(executable), "serve"],
                shell=False, cwd=str(executable.parent), env=_environment(self._private.name),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except BaseException:
            self._private.cleanup()
            raise

    def running(self) -> bool:
        return self.process.poll() is None

    def stop(self):
        try:
            stop_worker_tree(self.process)
        finally:
            self._private.cleanup()
