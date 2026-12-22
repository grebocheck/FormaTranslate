"""Build a portable application folder and ZIP on the target OS."""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import plistlib
import re
import shutil
import ssl
import stat
import subprocess
import sys
import sysconfig
import tomllib
import zipfile
from datetime import UTC, datetime
from pathlib import Path

_runtime_spec = importlib.util.spec_from_file_location(
    "_forma_windows_runtime", Path(__file__).with_name("windows_runtime.py")
)
if _runtime_spec is None or _runtime_spec.loader is None:
    raise RuntimeError("Missing Windows runtime packaging helper")
_runtime_tools = importlib.util.module_from_spec(_runtime_spec)
_runtime_spec.loader.exec_module(_runtime_tools)
digest = _runtime_tools.digest
validate_bundle = _runtime_tools.validate_bundle
_macos_spec = importlib.util.spec_from_file_location(
    "_forma_macos_runtime", Path(__file__).with_name("macos_runtime.py")
)
if _macos_spec is None or _macos_spec.loader is None:
    raise RuntimeError("Missing macOS runtime packaging helper")
_macos_tools = importlib.util.module_from_spec(_macos_spec)
_macos_spec.loader.exec_module(_macos_tools)
validate_macos_bundle = _macos_tools.validate_bundle

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_QT = (
    "QtCharts", "QtGraphs", "QtGraphsWidgets", "QtDataVisualization", "QtQuick3D",
    "QtQuick3DAssetImport", "QtQuick3DUtils", "QtQuickTimeline", "QtLocation",
    "QtVirtualKeyboard", "QtWebEngineCore", "QtWebEngineWidgets", "QtWebEngineQuick",
    "QtWebView", "QtPdfWidgets",
)


def release_version(root: Path = ROOT) -> str:
    tree = ast.parse((root / "src/forma/__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets
        ):
            return str(ast.literal_eval(node.value))
    raise ValueError("Missing Forma release version")


def _dependency_names(root: Path) -> list[str]:
    from packaging.requirements import Requirement

    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    pending = [Requirement(value) for value in project["project"]["dependencies"]]
    pending.append(Requirement("pyinstaller"))
    # Hooks discover optional image, test and highlighting imports when these
    # packages are installed. Collect their notices before freezing, including
    # Pillow's complete bundled image/font library notices, without requiring
    # optional packages in a clean application build environment.
    for optional in ("Pillow", "pytest", "Pygments"):
        try:
            importlib.metadata.distribution(optional)
        except importlib.metadata.PackageNotFoundError:
            continue
        pending.append(Requirement(optional))
    names = {}
    while pending:
        requirement = pending.pop()
        if requirement.marker and not requirement.marker.evaluate({"extra": ""}):
            continue
        distribution = importlib.metadata.distribution(requirement.name)
        name = distribution.metadata["Name"]
        normalized = name.lower().replace("_", "-")
        if normalized in names:
            continue
        names[normalized] = name
        pending.extend(Requirement(value) for value in distribution.requires or [])
    return sorted(names.values(), key=str.lower)


def prepare_release_materials(
    root: Path, artifact: Path, *, system_legal: Path | None = None,
    runtime_bundle: Path | None = None, runtime_candidate: bool = False,
) -> Path:
    """Only repository notices and installed package licenses enter this folder."""
    sources = json.loads((root / "third_party/SOURCES.json").read_text(encoding="utf-8"))
    versions = {entry["component"]: entry["version"] for entry in sources["sources"]}
    installed = importlib.metadata.version("PySide6")
    if versions.get("PySide6") != installed or versions.get("Qt") != installed:
        raise ValueError("Update third_party/SOURCES.json and the corresponding source archives for this PySide6/Qt version")
    # Qt PDF is built from Qt WebEngine, whose release version is independent
    # of Qt/PySide. The Qt-everywhere archive no longer contains these sources.
    from PySide6.QtWebEngineCore import qWebEngineVersion

    if versions.get("QtPDF") != qWebEngineVersion():
        raise ValueError("Update third_party/SOURCES.json and the corresponding Qt PDF source archive")
    payload = root / "build" / "release" / artifact.stem / "legal"
    if payload.exists():
        shutil.rmtree(payload)
    payload.mkdir(parents=True)
    for source, name in ((root / "LICENSE", "LICENSE.txt"),
                         (root / "THIRD_PARTY_NOTICES.md", "THIRD_PARTY_NOTICES.md"),
                         (root / "docs/BUILDING.md", "BUILDING.md")):
        shutil.copy2(source, payload / name)
    public_docs = ["README.md", "CHANGELOG.md", "CONTRIBUTING.md", "CODE_OF_CONDUCT.md", "SECURITY.md", "LICENSE"]
    public_docs += [path.relative_to(root).as_posix() for path in (root / "docs").glob("*.md")]
    public_docs += ["docs/interface.png", "docs/review.png", "docs/quick-translate.png"]
    for name in public_docs:
        source = root / name
        if source.is_file():
            destination = payload / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    shutil.copytree(root / "third_party", payload / "third_party")
    if runtime_bundle is not None:
        validator = validate_macos_bundle if macos_app_bundle(artifact) is not None else validate_bundle
        validator(runtime_bundle, require_validation=not runtime_candidate)
        shutil.copytree(runtime_bundle / "legal", payload / "runtimes")
        shutil.copy2(runtime_bundle / "BUNDLE.json", payload / "runtimes/BUNDLE.json")
        if (runtime_bundle / "VALIDATION.json").is_file():
            shutil.copy2(runtime_bundle / "VALIDATION.json", payload / "runtimes/VALIDATION.json")
        runtime_sources = payload.parent / "runtime-sources"
        if runtime_sources.exists():
            shutil.rmtree(runtime_sources)
        shutil.copytree(runtime_bundle / "sources", runtime_sources)
    if system_legal is not None:
        destination = payload / "third_party" / "linux-system"
        destination.mkdir(parents=True)
        shutil.copy2(system_legal / "SOURCES.json", destination / "SOURCES.json")
        shutil.copytree(system_legal / "licenses", destination / "licenses")
    inventory = []
    font_assets = root / "src/forma/ui/fonts"
    if (font_assets / "OFL.txt").is_file():
        destination = payload / "licenses/Inter"
        destination.mkdir(parents=True)
        shutil.copy2(font_assets / "OFL.txt", destination / "OFL.txt")
        if (font_assets / "SOURCE.json").is_file():
            shutil.copy2(font_assets / "SOURCE.json", destination / "SOURCE.json")
        font_source = json.loads((font_assets / "SOURCE.json").read_text(encoding="utf-8")) if (font_assets / "SOURCE.json").is_file() else {}
        inventory.append({"name": "Inter font", "version": font_source.get("version", "See pinned font source"), "license": "OFL-1.1",
                          "license_files": ["licenses/Inter/OFL.txt"]})
    for name in _dependency_names(root):
        distribution = importlib.metadata.distribution(name)
        licenses = []
        for entry in distribution.files or []:
            leaf = Path(str(entry)).name.lower()
            if not any(word in leaf for word in ("license", "copying", "copyright", "notice")):
                continue
            # Distribution RECORDs can refer outside site-packages. Never walk them.
            source = Path(distribution.locate_file(entry))
            if not source.is_file() or source.suffix.lower() in {".py", ".pyc", ".so", ".dll"}:
                continue
            destination = payload / "licenses" / name / Path(str(entry)).name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() and destination.read_bytes() != source.read_bytes():
                digest = hashlib.sha256(str(entry).encode()).hexdigest()[:8]
                destination = destination.with_name(digest + "-" + destination.name)
            shutil.copy2(source, destination)
            licenses.append(destination.relative_to(payload).as_posix())
        inventory.append({"name": name, "version": distribution.version,
                          "license": distribution.metadata.get("License-Expression")
                          or distribution.metadata.get("License") or "See third_party/licenses",
                          "license_files": sorted(set(licenses))})
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if not python_license.is_file():
        python_license = Path(sysconfig.get_path("stdlib")) / "LICENSE.txt"
    if python_license.is_file():
        destination = payload / "licenses" / "Python"
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copy2(python_license, destination / "LICENSE.txt")
    (payload / "DEPENDENCIES.json").write_text(
        json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    version = release_version(root)
    (payload / "third_party/SOURCES.json").write_text(
        json.dumps({**sources, "release": version}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    parts = tuple(int(part) for part in version.split(".")) + (0,)
    version_text = (
        "VSVersionInfo(ffi=FixedFileInfo(filevers=" + repr(parts) + ", prodvers=" + repr(parts)
        + ", mask=0x3f, flags=0, OS=0x40004, fileType=0x1, subtype=0, date=(0,0)), kids=["
        "StringFileInfo([StringTable('040904B0', ["
        "StringStruct('FileDescription', 'FormaTranslate'),"
        "StringStruct('ProductName', 'FormaTranslate'),"
        f"StringStruct('FileVersion', {version!r}),StringStruct('ProductVersion', {version!r}),"
        "StringStruct('LegalCopyright', 'FormaTranslate contributors; MIT; third-party licenses apply')"
        "])]),VarFileInfo([VarStruct('Translation', [1033,1200])])])\n"
    )
    (payload.parent / "windows-version.txt").write_text(version_text, encoding="utf-8")
    return payload


def build_command(
    root: Path = ROOT, *, system: str | None = None, machine: str | None = None,
    runtime_bundle: Path | None = None, desktop_only: bool = False,
    runtime_candidate: bool = False,
) -> tuple[list[str], Path]:
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    backends = {
        "windows": "keyring.backends.Windows",
        "linux": "keyring.backends.SecretService",
        "darwin": "keyring.backends.macOS",
    }
    if system not in backends:
        raise SystemExit("Portable builds are supported on Windows, Linux and macOS arm64.")
    if system == "darwin" and machine != "arm64":
        raise ValueError("macOS release builds currently support Apple Silicon arm64 only")
    if runtime_candidate and (system != "windows" or desktop_only):
        raise ValueError("Runtime candidates require a complete Windows build")
    if system == "darwin":
        if desktop_only:
            raise ValueError("macOS application builds require the complete embedded runtime bundle")
        runtime_bundle = Path(runtime_bundle or root / "build/macos-runtime").expanduser().resolve()
        validate_macos_bundle(runtime_bundle)
    name = f"Forma-{'macos' if system == 'darwin' else system}-{machine}"
    if system == "windows":
        if desktop_only:
            name += "-desktop-only"
        else:
            if machine != "x86_64":
                raise ValueError("Complete Windows runtime bundles currently support x86-64 only")
            runtime_bundle = Path(runtime_bundle or root / "build/windows-runtime").expanduser().resolve()
            validate_bundle(runtime_bundle, require_validation=not runtime_candidate)
            if runtime_candidate:
                name += "-candidate"
    artifact = root / "dist" / name / (name + (".exe" if system == "windows" else ""))
    if system == "darwin":
        artifact = root / "dist" / (name + ".app") / "Contents/MacOS" / name
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onedir",
        "--contents-directory",
        "_internal",
        "--noupx",
        "--name",
        name,
        "--distpath",
        str(root / "dist"),
        "--workpath",
        str(root / "build" / "onedir" / name),
        "--specpath",
        str(root / "build" / "specs"),
        "--paths",
        str(root / "src"),
        "--additional-hooks-dir",
        str(root / "scripts/pyinstaller_hooks"),
        "--add-data",
        f"{root / 'src/forma/ui'}:forma/ui",
        "--add-data",
        f"{root / 'src/forma/locales'}:forma/locales",
        "--add-data",
        f"{root / 'build/release' / name / 'legal'}:legal",
        # Native credential backends are selected dynamically at runtime.
        "--hidden-import",
        backends[system],
        "--copy-metadata",
        "keyring",
        str(root / "scripts/desktop.py"),
    ]
    for module in EXCLUDED_QT:
        command[-1:-1] = ["--exclude-module", "PySide6." + module]
    if system == "windows":
        if not desktop_only:
            command[-1:-1] = [
                "--add-data", f"{runtime_bundle / 'BUNDLE.json'}:runtimes-meta",
            ]
        command[-1:-1] = ["--icon", str(root / "src/forma/ui/forma.ico"), "--version-file",
                         str(root / "build/release" / name / "windows-version.txt")]
    elif system == "darwin":
        command[-1:-1] = [
            "--target-architecture", "arm64",
            "--osx-bundle-identifier", "io.github.grebocheck.FormaTranslate",
            "--icon", str(root / "build/release" / name / "forma.icns"),
        ]
    return command, artifact


def macos_build_command(command: list[str], root: Path = ROOT) -> list[str]:
    """Set native app metadata before PyInstaller signs the finished bundle."""
    from PyInstaller.__main__ import generate_parser, run_makespec

    options = vars(generate_parser().parse_args(command[3:]))
    icon = Path(options["icon_file"][0])
    icon.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["sips", "-s", "format", "icns", str(root / "src/forma/ui/forma.png"),
                    "--out", str(icon)], check=True, capture_output=True)
    scripts = options.pop("filenames")
    spec = Path(run_makespec(scripts, **options))
    source = spec.read_text(encoding="utf-8")
    boundary = "    bundle_identifier="
    bundle_boundary = "\napp = BUNDLE(\n"
    if source.count(boundary) != 1 or source.count(bundle_boundary) != 1:
        raise RuntimeError("Unexpected PyInstaller spec layout; macOS bundle metadata was not added")
    version = release_version(root)
    metadata = {
        "CFBundleName": "FormaTranslate", "CFBundleDisplayName": "FormaTranslate",
        "CFBundleShortVersionString": version, "CFBundleVersion": version,
        "NSHighResolutionCapable": True,
    }
    # COLLECT has already selected and thinned the actual runtime libraries.
    # Wheel tags can understate the deployment target of their native code.
    source = source.replace(
        bundle_boundary,
        "\nfrom runpy import run_path\n"
        f"_minimum_macos = run_path({str(Path(__file__).resolve())!r})"
        "['macos_minimum_version'](coll.name)\napp = BUNDLE(\n",
    )
    plist = repr(metadata)[:-1] + ", 'LSMinimumSystemVersion': _minimum_macos}"
    spec.write_text(source.replace(boundary, "    info_plist=" + plist + ",\n" + boundary), encoding="utf-8")
    return [*command[:3], "--noconfirm", "--clean", "--distpath", options["distpath"],
            "--workpath", options["workpath"], str(spec)]


def macos_minimum_version(directory: str | Path) -> str:
    """Measure the deployment target of the collected Apple Silicon runtime."""
    from macholib.mach_o import LC_BUILD_VERSION, LC_VERSION_MIN_MACOSX
    from macholib.MachO import MachO

    versions = []
    for path in Path(directory).rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            if stream.read(4) not in {b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"}:
                continue
        for header in MachO(str(path)).headers:
            if header.header.cputype != 0x0100000C:  # CPU_TYPE_ARM64
                continue
            for command, data, _ in header.commands:
                if command.cmd == LC_BUILD_VERSION:
                    versions.append(data.minos)
                elif command.cmd == LC_VERSION_MIN_MACOSX:
                    versions.append(data.version)
    if not versions:
        raise ValueError("No macOS arm64 deployment targets found in the collected runtime")
    version = max(versions)
    return f"{version >> 16}.{version >> 8 & 0xff}.{version & 0xff}"


def runtime_build_command(command: list[str], runtime_bundle: Path) -> list[str]:
    """Add isolated worker files after dependency analysis, preserving their DLL scope."""
    from PyInstaller.__main__ import generate_parser, run_makespec

    options = vars(generate_parser().parse_args(command[3:]))
    scripts = options.pop("filenames")
    spec = Path(run_makespec(scripts, **options))
    source = spec.read_text(encoding="utf-8")
    boundary = "\npyz = PYZ("
    if source.count(boundary) != 1:
        raise RuntimeError("Unexpected PyInstaller spec layout; isolated runtime payload was not added")
    # Analysis reclassifies --add-data DLLs as BINARY and scans their imports.
    # That copies worker dependencies into the desktop's root DLL directory,
    # where independent OCR/PDF versions can override Qt/Python dependencies.
    insertion = (
        "\nfrom PyInstaller.building.datastruct import Tree\n"
        f"a.datas += Tree({str((runtime_bundle / 'runtime').resolve())!r}, "
        "prefix='runtimes', typecode='DATA')\n"
    )
    spec.write_text(source.replace(boundary, insertion + boundary), encoding="utf-8")
    return [*command[:3], "--noconfirm", "--clean", "--distpath", options["distpath"],
            "--workpath", options["workpath"], str(spec)]


def macos_app_bundle(artifact: Path) -> Path | None:
    if (artifact.parent.name == "MacOS" and artifact.parent.parent.name == "Contents"
            and artifact.parents[2].suffix == ".app"):
        return artifact.parents[2]
    return None


def distribution_directory(artifact: Path) -> Path:
    app = macos_app_bundle(artifact)
    return app.parent if app is not None else artifact.parent


def install_macos_runtime(artifact: Path, runtime_bundle: Path) -> None:
    """Copy workers after desktop freezing, preserving their independent dylibs/signatures."""
    app = macos_app_bundle(artifact)
    if app is None:
        raise ValueError("A native macOS app bundle is required")
    validate_macos_bundle(runtime_bundle)
    resources = app / "Contents/Resources"
    destination = resources / "runtimes"
    link = app / "Contents/Frameworks/runtimes"
    if destination.exists() or link.exists() or link.is_symlink():
        raise ValueError("The macOS app already contains a runtime payload")
    shutil.copytree(runtime_bundle / "runtime", destination, symlinks=True)
    link.symlink_to("../Resources/runtimes", target_is_directory=True)
    manifests = resources / "runtimes-meta"
    manifests.mkdir()
    for name in ("BUNDLE.json", "VALIDATION.json"):
        shutil.copy2(runtime_bundle / name, manifests / name)
    plist_path = app / "Contents/Info.plist"
    with plist_path.open("rb") as stream:
        plist = plistlib.load(stream)
    plist["LSMinimumSystemVersion"] = macos_minimum_version(app)
    with plist_path.open("wb") as stream:
        plistlib.dump(plist, stream)
    # Resource contents are sealed by the outer signature. Never use --deep
    # here: independently frozen workers retain their own binary signatures.
    subprocess.run(["codesign", "--force", "--sign", "-", str(app)], check=True,
                   capture_output=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True,
                   capture_output=True)


def distribution_files(artifact: Path) -> dict[str, dict]:
    """Inventory the collected folder, retaining only portable in-bundle links."""
    app = macos_app_bundle(artifact)
    directory = distribution_directory(artifact).resolve()
    windows = artifact.suffix.lower() == ".exe"
    if app is not None:
        if (not artifact.is_file() or not (app / "Contents/Frameworks").is_dir()
                or not (app / "Contents/Resources").is_dir()):
            raise ValueError("A complete macOS application bundle is required")
        with (app / "Contents/Info.plist").open("rb") as stream:
            metadata = plistlib.load(stream)
        if metadata.get("CFBundleExecutable") != artifact.name:
            raise ValueError("The macOS bundle does not identify its executable")
        paths = [app, *sorted(app.rglob("*"))]
        boundary = app.resolve()
    else:
        if not artifact.is_file() or not (directory / "_internal").is_dir():
            raise ValueError("A complete portable application folder with _internal is required")
        paths = sorted(directory.rglob("*"))
        boundary = directory
    files = {}
    for path in paths:
        name = path.relative_to(directory).as_posix()
        if path.is_symlink():
            target = os.readlink(path)
            try:
                portable = not Path(target).is_absolute() and path.resolve(strict=True).is_relative_to(boundary)
            except (OSError, RuntimeError):
                portable = False
            if not portable:
                raise ValueError(f"Non-portable or broken application symlink: {name}")
            files[name] = {"symlink": target}
        elif path.is_file():
            files[name] = {"bytes": path.stat().st_size, "sha256": digest(path)}
            if app is not None:
                files[name]["mode"] = stat.S_IMODE(path.stat().st_mode)
        elif path.is_dir():
            # Wine/Windows and POSIX audit hosts expose different synthetic
            # directory permissions for the same Windows application tree.
            mode = 0o755 if windows else stat.S_IMODE(path.stat().st_mode)
            files[name] = {"directory": True, "mode": mode}
        else:
            raise ValueError(f"Unsupported application file: {name}")
    return files


def distribution_digest(files: dict[str, dict]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_application_assets(root: Path, artifact: Path) -> dict[str, int]:
    """Bind frozen QML, fonts and catalogs to the source being packaged.

    A complete launcher/dependency inventory does not prove that a previous
    freeze collected the current resources. Native app resource directories
    may be aliases into Frameworks, so compare their logical file contents
    while retaining the application's existing symlink/containment policy.
    """
    app = macos_app_bundle(artifact)
    boundary = (app if app is not None else artifact.parent).resolve()
    resources = app / "Contents/Resources/forma" if app is not None else artifact.parent / "_internal/forma"

    def inventory(directory: Path, allowed: Path) -> dict[str, str]:
        if not directory.is_dir():
            raise ValueError(f"Missing application assets directory: {directory.name}")
        result = {}

        def visit(folder: Path, ancestors: frozenset[Path]) -> None:
            try:
                resolved = folder.resolve(strict=True)
                if resolved in ancestors or not resolved.is_relative_to(allowed):
                    raise ValueError
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError(f"Non-portable application asset directory: {folder.name}") from exc
            for path in sorted(folder.iterdir()):
                name = path.relative_to(directory).as_posix()
                if path.is_dir():
                    visit(path, ancestors | {resolved})
                elif path.is_file():
                    try:
                        if not path.resolve(strict=True).is_relative_to(allowed):
                            raise ValueError
                    except (OSError, RuntimeError, ValueError) as exc:
                        raise ValueError(f"Non-portable application asset: {name}") from exc
                    result[name] = digest(path)
                else:
                    raise ValueError(f"Missing or unsupported application asset: {name}")

        visit(directory, frozenset())
        return result

    counts = {}
    source = root / "src/forma"
    for name in ("ui", "locales"):
        expected = inventory(source / name, source.resolve())
        actual = inventory(resources / name, boundary)
        if not expected:
            raise ValueError(f"Missing source application assets: {name}")
        missing, unexpected = sorted(expected.keys() - actual.keys()), sorted(actual.keys() - expected.keys())
        changed = sorted(path for path in expected.keys() & actual.keys() if expected[path] != actual[path])
        if missing or unexpected or changed:
            details = "; ".join(f"{label}: {', '.join(paths)}" for label, paths in (
                ("missing", missing), ("unexpected", unexpected), ("changed", changed),
            ) if paths)
            raise ValueError(f"Application assets do not match current source ({name}; {details})")
        counts[name] = len(expected)
    return counts


def _write_application(bundle: zipfile.ZipFile, artifact: Path, files: dict[str, dict]) -> None:
    for name, entry in files.items():
        if entry.get("directory"):
            info = zipfile.ZipInfo(name + "/")
            info.create_system = 3
            info.external_attr = (stat.S_IFDIR | entry["mode"]) << 16 | 0x10
            bundle.writestr(info, b"")
        elif "symlink" in entry:
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            bundle.writestr(info, os.fsencode(entry["symlink"]))
        else:
            # ZipFile retains the source file's Unix executable permissions.
            bundle.write(distribution_directory(artifact) / name, name)


def _validate_release_paths(files: dict[str, dict], extra_files: list[str]) -> None:
    """Reject overlapping files or file/link ancestors across delivered archives."""
    entries = {name: bool(entry.get("directory")) for name, entry in files.items()}
    for name in extra_files:
        if name in entries:
            raise ValueError(f"Application files collide with release materials: {name}")
        entries[name] = False
    for name in entries:
        for parent in Path(name).parents:
            parent_name = parent.as_posix()
            if parent_name in entries and not entries[parent_name]:
                raise ValueError(f"Application files collide with release materials: {parent_name}")


def package_release(
    root: Path, artifact: Path, payload: Path, *, validation: dict | None = None,
    runtime_bundle: Path | None = None, runtime_candidate: bool = False,
    separate_runtime_sources: bool = False,
) -> Path:
    version = release_version(root)
    target = artifact.stem.removeprefix("Forma-")
    if target.startswith("windows-") and "desktop-only" not in target and runtime_bundle is None:
        raise ValueError("Windows release packages require the complete embedded runtime bundle")
    if target.startswith("macos-") and runtime_bundle is None:
        raise ValueError("macOS release packages require the complete embedded runtime bundle")
    if target.startswith("macos-") and runtime_candidate:
        raise ValueError("macOS releases require native validation of the complete runtime bundle")
    if separate_runtime_sources and runtime_bundle is None:
        raise ValueError("Separate runtime sources require an embedded runtime bundle")
    files = distribution_files(artifact)
    application_assets = validate_application_assets(root, artifact)
    payload_files = {path.relative_to(payload).as_posix(): path for path in sorted(payload.rglob("*")) if path.is_file()}
    sources_directory = payload.parent / "runtime-sources"
    runtime_sources = {
        "runtime-sources/" + path.relative_to(sources_directory).as_posix(): path
        for path in sorted(sources_directory.rglob("*")) if path.is_file()
    } if runtime_bundle is not None else {}
    # Sources may be delivered in a companion ZIP, but users extract both into
    # the same directory. Validate their shared namespace before writing either.
    _validate_release_paths(files, ["RELEASE.json", "SOURCE.json", *payload_files, *runtime_sources])
    members = sorted(files)
    forbidden = ("qt6charts", "qt6graphs", "qt6datavisualization", "qt6quick3d",
                 "qt6virtualkeyboard", "qt6quicktimeline", "qt6location", "qt6webengine")
    bad = [name for name in members if any(value in name.lower() for value in forbidden)]
    if bad:
        raise RuntimeError("Unexpected optional Qt libraries: " + ", ".join(bad))
    metadata = {
        "name": "FormaTranslate", "version": version, "platform": target,
        "python": platform.python_version(), "system": platform.platform(),
        "openssl": ssl.OPENSSL_VERSION,
        "built_at_utc": datetime.now(UTC).isoformat(),
        "pyside6": importlib.metadata.version("PySide6"),
        "pyinstaller": importlib.metadata.version("pyinstaller"),
        "executable": artifact.relative_to(distribution_directory(artifact)).as_posix(), "bytes": artifact.stat().st_size,
        "sha256": digest(artifact),
        "layout": "onedir", "contents_directory": "_internal",
        "distribution_files": files,
        "distribution_sha256": distribution_digest(files),
        "distribution_bytes": sum(entry.get("bytes", 0) for entry in files.values()),
        "application_assets": application_assets,
        "runtime_members": members,
        "native_windows_validation": "Required separately; a build does not certify GUI behavior",
        "validation": validation or {"runtime": "Not tested by the packaging script"},
    }
    app = macos_app_bundle(artifact)
    if app is not None:
        metadata.update({"layout": "macos-app", "contents_directory": "Contents",
                         "bundle": app.name, "signing": "ad-hoc", "notarized": False})
        with (app / "Contents/Info.plist").open("rb") as stream:
            minimum = plistlib.load(stream).get("LSMinimumSystemVersion")
        metadata["minimum_macos"] = minimum or "unknown"
        metadata.pop("native_windows_validation")
    if runtime_bundle is not None:
        validator = validate_macos_bundle if app is not None else validate_bundle
        runtime = validator(runtime_bundle, require_validation=not runtime_candidate)
        prefix = app.name + "/Contents/Resources/runtimes/" if app is not None else "_internal/runtimes/"
        expected = {
            prefix + path.removeprefix("runtime/"): entry
            for path, entry in runtime["files"].items() if path.startswith("runtime/")
        }
        collected_runtime = {name: entry for name, entry in files.items()
                             if name.startswith(prefix) and (app is not None or not entry.get("directory"))}
        if collected_runtime != expected:
            raise RuntimeError("The application folder has missing or changed prepared runtime payload files, or unexpected additions")
        manifest = ((app / "Contents/Resources/runtimes-meta/BUNDLE.json") if app is not None
                    else artifact.parent / "_internal/runtimes-meta/BUNDLE.json")
        if not manifest.is_file() or manifest.read_bytes() != (runtime_bundle / "BUNDLE.json").read_bytes():
            raise RuntimeError("The application folder is missing the matching runtime manifest")
        metadata["runtime_mode"] = "complete-embedded-candidate" if runtime_candidate else "complete-embedded"
        metadata["publication_ready"] = not runtime_candidate
        metadata["runtime_sha256"] = runtime["runtime_sha256"]
        validation_path = runtime_bundle / "VALIDATION.json"
        metadata["runtime_validation"] = json.loads(validation_path.read_text(encoding="utf-8")) if validation_path.is_file() else None
        if separate_runtime_sources:
            sources_archive = root / "dist" / f"FormaTranslate-{version}-{target}-runtime-sources.zip"
            # Upstream source archives are already compressed. Storing them
            # avoids a second expensive compression pass and keeps each
            # downloadable artifact below hosting size limits.
            with zipfile.ZipFile(sources_archive, "w", compression=zipfile.ZIP_STORED) as bundle:
                for name, path in runtime_sources.items():
                    bundle.write(path, name)
            metadata["runtime_sources"] = {
                "delivery": "separate-archive", "archive": sources_archive.name,
                "bytes": sources_archive.stat().st_size, "sha256": digest(sources_archive),
                "instructions": "Publish this corresponding-source archive alongside the application archive. Extract both into the same directory to restore the runtime-sources paths in runtimes/SOURCES.json.",
            }
        else:
            metadata["runtime_sources"] = {"delivery": "included", "directory": "runtime-sources"}
    else:
        metadata["runtime_mode"] = "desktop-only-development" if "desktop-only" in target else "external-tools"
        if target.startswith("windows-"):
            metadata["publication_ready"] = False
    if target.startswith("linux-"):
        glibc_versions = set()
        for name, entry in files.items():
            if "symlink" in entry or entry.get("directory"):
                continue
            path = artifact.parent / name
            with path.open("rb") as stream:
                if stream.read(4) != b"\x7fELF":
                    continue
                data = stream.read()
            glibc_versions.update(tuple(map(int, match)) for match in
                                  re.findall(rb"GLIBC_(\d+)\.(\d+)", data))
        metadata["minimum_glibc"] = ".".join(map(str, max(glibc_versions))) if glibc_versions else "unknown"
    metadata_path = payload.parent / "RELEASE.json"
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    source_files = [path for path in (root / "src/forma").rglob("*")
                    if path.is_file() and "__pycache__" not in path.parts]
    source_files += [root / "scripts/build.py", root / "pyproject.toml", root / "uv.lock"]
    source_files += list((root / "scripts/pyinstaller_hooks").glob("*.py"))
    source_files += [root / "scripts" / name for name in ("windows_runtime.py", "macos_runtime.py", "build_macos_opencv.py", "ocr_entry.py", "babeldoc_entry.py")
                       if (root / "scripts" / name).is_file()]
    if runtime_bundle is not None:
        source_files += list((root / "tools/ocr/src").rglob("*.py"))
        source_files += [root / "tools/ocr" / name for name in ("pyproject.toml", "uv.lock", "LICENSE")]
    file_hashes = {path.relative_to(root).as_posix(): digest(path)
                   for path in sorted(source_files)}
    source_manifest = {
        "version": version, "algorithm": "sha256",
        "digest_input": "UTF-8 JSON of files, sorted keys, separators comma/colon",
        "sha256": hashlib.sha256(json.dumps(file_hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "files": file_hashes,
    }
    source_path = payload.parent / "SOURCE.json"
    source_path.write_text(json.dumps(source_manifest, indent=2) + "\n", encoding="utf-8")
    destination = root / "dist" / f"FormaTranslate-{version}-{target}.zip"
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        _write_application(bundle, artifact, files)
        bundle.write(metadata_path, "RELEASE.json")
        bundle.write(source_path, "SOURCE.json")
        for name, path in payload_files.items():
            bundle.write(path, name)
        if runtime_bundle is not None and not separate_runtime_sources:
            for name, path in runtime_sources.items():
                bundle.write(path, name)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-bundle", type=Path, help="Prepared complete Windows/macOS runtime bundle")
    parser.add_argument("--desktop-only", action="store_true", help="Development Windows build without embedded OCR/PDF tools")
    parser.add_argument("--runtime-candidate", action="store_true", help="Windows candidate pending native offline validation; never publication-ready")
    parser.add_argument("--separate-runtime-sources", action="store_true", help="Deliver matching worker source archives in a companion ZIP, which must accompany the release")
    args = parser.parse_args()
    runtime_bundle = None
    if platform.system().lower() == "windows" and not args.desktop_only:
        runtime_bundle = args.runtime_bundle or ROOT / "build/windows-runtime"
    elif platform.system().lower() == "darwin":
        runtime_bundle = args.runtime_bundle or ROOT / "build/macos-runtime"
    if args.separate_runtime_sources and runtime_bundle is None:
        parser.error("--separate-runtime-sources requires a complete embedded runtime bundle")
    command, artifact = build_command(runtime_bundle=runtime_bundle, desktop_only=args.desktop_only,
                                      runtime_candidate=args.runtime_candidate)
    (ROOT / "build" / "specs").mkdir(parents=True, exist_ok=True)
    payload = prepare_release_materials(ROOT, artifact, runtime_bundle=runtime_bundle,
                                        runtime_candidate=args.runtime_candidate)
    if macos_app_bundle(artifact) is not None:
        command = macos_build_command(command)
    elif runtime_bundle is not None:
        command = runtime_build_command(command, runtime_bundle)
    subprocess.run(command, cwd=ROOT, check=True)
    if not artifact.is_file():
        raise SystemExit(f"Build did not produce the expected executable: {artifact}")
    if macos_app_bundle(artifact) is not None:
        install_macos_runtime(artifact, runtime_bundle)
    print(f"Built portable application: {artifact.parent}")
    package = package_release(ROOT, artifact, payload, runtime_bundle=runtime_bundle,
                              runtime_candidate=args.runtime_candidate,
                              separate_runtime_sources=args.separate_runtime_sources)
    print(f"Built release package: {package}")


if __name__ == "__main__":
    main()
