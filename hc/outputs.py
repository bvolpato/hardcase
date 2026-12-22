"""Bounded, read-only classification of archived outputs and explicit launches.

This module never executes generated code, installs dependencies, or constructs
public URLs. A runnable saved page is separate from a managed application.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import stat
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from .artifacts import (
    MAX_FILE_SIZE,
    artifact_allowed,
    load_app_manifest,
    open_parent,
    read_artifact,
)
from .schema import ACTIVE_STATUSES

MAX_ARTIFACTS_INSPECTED = 32
MAX_REGISTERED_ARTIFACTS = 300
MAX_HTML_BYTES = 8 * 1024 * 1024
MAX_INSPECTION_BYTES = 8 * 1024 * 1024
MAX_PACKAGE_BYTES = 64 * 1024
MAX_WARNINGS = 20
INFERRED_VITE_SOURCE = "inferred_vite"
VITE_DIRECTORIES = (".", "web", "app", "client", "frontend", "ui")
_HTML = {".html", ".htm"}
_IMAGES = {".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".bmp"}
_TYPESCRIPT = {".ts", ".tsx", ".jsx", ".mts", ".cts"}
_MODULE_REFERENCES = re.compile(r"(?:\bfrom\s*|\bimport\s*\(?\s*)['\"]([^'\"\r\n]+)['\"]")
_DYNAMIC_IMPORTS = re.compile(r"\bimport\s*\(\s*['\"]([^'\"\r\n]+)['\"]")
_CSS_REFERENCES = re.compile(r"url\(\s*['\"]?([^'\"\s)]+)")


def _warning(warnings: list[str], message: str) -> None:
    message = message[:1000]
    if message not in warnings and len(warnings) < MAX_WARNINGS:
        warnings.append(message)


def _result(kind, source, artifact, launch, reason, warnings):
    return {
        "kind": kind,
        "source": source,
        "artifact": copy.deepcopy(artifact),
        "launch": copy.deepcopy(launch),
        "reason": reason,
        "warnings": list(warnings),
    }


def _relative(value) -> Path | None:
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        return None
    return Path(*path.parts) if artifact_allowed(value, browser_dependency=True) else None


def _file_info(root: Path, relative: Path):
    parent, name = open_parent(root, relative)
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_SIZE:
            raise ValueError("Output must be a regular file within the archive size limit")
        return info
    finally:
        os.close(descriptor)


def _literal_rank(path: Path, literals: list[str]) -> int | None:
    relative = path.as_posix().removeprefix("workspace/")
    for index, literal in enumerate(literals):
        if relative == literal or ("/" not in literal and path.name == literal):
            return index
    return None


class _HTMLFacts(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.resources: list[tuple[str, bool]] = []
        self.base = None
        self._imports = None
        self._style = False

    def handle_starttag(self, tag, attrs):
        values = {key: value for key, value in attrs if value is not None}
        if tag == "base":
            self.base = values.get("href")
        if tag == "script":
            script_type = values.get("type", "").strip().lower()
            if script_type == "module":
                self._imports = _MODULE_REFERENCES
            elif script_type in {"", "text/javascript", "application/javascript"}:
                # Classic scripts can call import() but cannot declare static imports.
                self._imports = _DYNAMIC_IMPORTS
            if values.get("src"):
                self.resources.append((values["src"], True))
        if tag == "style":
            self._style = True
        if tag in {"img", "source", "video", "audio", "iframe", "embed"}:
            for key in ("src", "poster"):
                if values.get(key):
                    self.resources.append((values[key], False))
            srcset = values.get("srcset", "")
            if srcset and "data:" not in srcset:
                self.resources.extend(
                    (part.strip().split()[0], False) for part in srcset.split(",") if part.strip()
                )
        if tag == "object" and values.get("data"):
            self.resources.append((values["data"], False))
        if tag == "link" and values.get("href"):
            relations = set(values.get("rel", "").lower().split())
            if relations & {"stylesheet", "modulepreload", "preload"}:
                self.resources.append((values["href"], "modulepreload" in relations))
        if values.get("style"):
            self.resources.extend(
                (value, False) for value in _CSS_REFERENCES.findall(values["style"])
            )

    def handle_endtag(self, tag):
        if tag == "script":
            self._imports = None
        elif tag == "style":
            self._style = False

    def handle_data(self, data):
        if self._imports:
            self.resources.extend((value, True) for value in self._imports.findall(data))
        elif self._style:
            self.resources.extend((value, False) for value in _CSS_REFERENCES.findall(data))


def _html_status(
    data: bytes, *, allow_root_resources: bool = False
) -> tuple[bool, bool, list[str]]:
    facts = _HTMLFacts()
    facts.feed(data.decode("utf-8", errors="replace"))
    raw_vite = False
    problems = []
    if facts.base:
        base = urlsplit(facts.base)
        if base.scheme or base.netloc or (base.path.startswith("/") and not allow_root_resources):
            problems.append("HTML requires a different resource base/origin")
    for reference, script in facts.resources:
        try:
            parsed = urlsplit(reference)
            path = unquote(parsed.path)
        except ValueError:
            problems.append("HTML has an invalid resource URL")
            continue
        if parsed.scheme in {"data", "blob"} or (not path and not parsed.netloc):
            continue
        if parsed.scheme or parsed.netloc:
            # Explicit external URLs do not require guessing a local executable.
            # Browser/network checks separately determine whether they can load.
            continue
        if "\\" in path or "\x00" in path:
            problems.append("HTML has an unsafe resource path")
            continue
        if script and (
            PurePosixPath(path).suffix.lower() in _TYPESCRIPT
            or path.startswith(("/@vite", "@vite/", "/src/"))
        ):
            raw_vite = True
        if path.startswith("/") and not allow_root_resources:
            problems.append("HTML uses root-absolute resources requiring an application origin")
    if raw_vite:
        problems.insert(0, "Raw Vite/TypeScript HTML needs a dev server or a built output")
    return not problems, raw_vite, list(dict.fromkeys(problems))


def _static_artifact(
    run_dir: Path, run: dict, case: dict, warnings: list[str], *, allow_root_resources: bool = False
):
    values = run.get("artifacts") or []
    if not isinstance(values, list):
        return None, None, False, MAX_INSPECTION_BYTES
    patterns = case.get("artifact_patterns") or []
    if not isinstance(patterns, list):
        patterns = []
    literals = [
        str(Path(value))
        for value in patterns
        if isinstance(value, str)
        and not any(char in value for char in "*?[]")
        and _relative(value) is not None
    ]
    candidates = []
    for item in values[:MAX_REGISTERED_ARTIFACTS]:
        if not isinstance(item, dict):
            continue
        path = _relative(item.get("path"))
        if path is None:
            continue
        suffix = path.suffix.lower()
        if suffix not in _HTML | _IMAGES:
            continue
        literal = _literal_rank(path, literals)
        rank = (
            (0, literal)
            if literal is not None
            else (1, 0)
            if suffix in _HTML and path.name.lower() == "index.html"
            else (2, 0)
            if suffix in _HTML
            else (3, 0)
        )
        candidates.append((rank, path.as_posix(), path, item, literal is not None))
    candidates.sort(key=lambda item: (item[0], item[1]))
    remaining = MAX_INSPECTION_BYTES
    for _, _, path, item, literal in candidates[:MAX_ARTIFACTS_INSPECTED]:
        try:
            info = _file_info(run_dir / "artifacts", path)
            if path.suffix.lower() in _IMAGES:
                return item, "image", literal, remaining
            if info.st_size > min(MAX_HTML_BYTES, remaining):
                _warning(warnings, f"HTML inspection limit reached for {path.as_posix()}")
                continue
            data, _ = read_artifact(
                run_dir / "artifacts", path, limit=min(MAX_HTML_BYTES, remaining)
            )
            remaining -= len(data)
            ready, _, reasons = _html_status(data, allow_root_resources=allow_root_resources)
            if ready:
                return item, "page", literal, remaining
            for reason in reasons:
                _warning(warnings, f"{path.as_posix()}: {reason}")
        except (OSError, ValueError, RuntimeError) as error:
            _warning(warnings, f"Unavailable archived output {path.as_posix()}: {error}")
    if len(candidates) > MAX_ARTIFACTS_INSPECTED:
        _warning(warnings, "Archived output inspection count limit reached")
    return None, None, False, remaining


def _vite_script(value) -> bool:
    if (
        not isinstance(value, str)
        or len(value) > 4096
        or any(char in value for char in ";&|><`$\n\r\x00")
    ):
        return False
    try:
        words = shlex.split(value)
    except ValueError:
        return False
    if not words or words.pop(0) != "vite":
        return False
    while words:
        flag = words.pop(0)
        if flag == "--strictPort":
            continue
        if flag == "--host":
            if words and not words[0].startswith("--"):
                host = words.pop(0)
                if not re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", host):
                    return False
            continue
        if flag.startswith("--host=") and re.fullmatch(r"[A-Za-z0-9_.:\[\]-]+", flag[7:]):
            continue
        if flag == "--port" and words:
            port = words.pop(0)
        elif flag.startswith("--port="):
            port = flag[7:]
        else:
            return False
        if not port.isdecimal() or not 0 <= int(port) <= 65535:
            return False
    return True


def _installed_vite(workspace: Path, package_root: Path) -> bool:
    try:
        binary = (package_root / "node_modules/.bin/vite").resolve(strict=True)
        package = (package_root / "node_modules/vite/package.json").resolve(strict=True)
        entrypoint = (package_root / "node_modules/vite/bin/vite.js").resolve(strict=True)
        for path in (binary, package, entrypoint):
            if not path.is_relative_to(workspace):
                return False
            _file_info(workspace, path.relative_to(workspace))
        if not os.access(binary, os.X_OK):
            return False
        data, _ = read_artifact(workspace, package.relative_to(workspace), limit=MAX_PACKAGE_BYTES)
        return json.loads(data).get("name") == "vite"
    except (OSError, ValueError, RuntimeError, AttributeError):
        return False


def _removed_node_modules(run: dict) -> frozenset[str]:
    cleanup = run.get("workspace_cleanup") if isinstance(run, dict) else None
    values = cleanup.get("dependency_dirs") if isinstance(cleanup, dict) else None
    if not isinstance(values, list):
        return frozenset()
    return frozenset(
        value
        for value in values
        if isinstance(value, str) and PurePosixPath(value).name == "node_modules"
    )


def _restorable(workspace: Path, package_root: Path, removed: frozenset[str]) -> bool:
    """Episode cleanup removed this tree, and a saved lockfile can recreate it."""
    modules = package_root / "node_modules"
    if modules.exists() or modules.is_symlink():
        return False
    if modules.relative_to(workspace).as_posix() not in removed:
        return False
    directory = package_root
    while directory.is_relative_to(workspace):
        if any((directory / name).is_file() for name in ("pnpm-lock.yaml", "package-lock.json")):
            return True
        if directory == workspace:
            break
        directory = directory.parent
    return False


def _infer_vite(
    run_dir: Path, warnings: list[str], remaining: int, removed: frozenset[str] = frozenset()
):
    workspace = run_dir / "workspace"
    if workspace.is_symlink() or not workspace.is_dir():
        return None
    workspace = workspace.resolve()
    for directory in VITE_DIRECTORIES:
        if remaining <= 0:
            _warning(warnings, "HTML inspection byte limit reached before Vite inference")
            break
        package_root = workspace if directory == "." else workspace / directory
        if package_root.is_symlink() or not package_root.is_dir():
            continue
        try:
            data, _ = read_artifact(package_root, "package.json", limit=MAX_PACKAGE_BYTES)
            package = json.loads(data)
            if not isinstance(package, dict):
                continue
            declared = any(
                isinstance(package.get(group), dict)
                and isinstance(package[group].get("vite"), str)
                and bool(package[group]["vite"].strip())
                for group in ("dependencies", "devDependencies")
            )
            scripts = package.get("scripts") or {}
            if (
                not declared
                or not isinstance(scripts, dict)
                or not any(_vite_script(scripts.get(name)) for name in ("dev", "start", "serve"))
            ):
                continue
            index, _ = read_artifact(
                package_root, "index.html", limit=min(MAX_HTML_BYTES, remaining)
            )
            remaining -= len(index)
            _, raw_vite, _ = _html_status(index)
            if not raw_vite:
                continue
            if not _installed_vite(workspace, package_root):
                if not _restorable(workspace, package_root, removed):
                    _warning(
                        warnings,
                        f"Vite project {directory} has no safely confined installed local Vite dependency; dependencies must be prepared explicitly",
                    )
                    continue
                _warning(
                    warnings,
                    f"Vite project {directory} dependencies were removed after the run; Start app reinstalls them from the saved lockfile first",
                )
            if not shutil.which("pnpm"):
                _warning(
                    warnings,
                    "Vite project requires pnpm on PATH; no dependency installation was attempted",
                )
                continue
            _warning(
                warnings,
                "Inferred Vite serves the frontend only; backend/API availability is not established",
            )
            return {
                "kind": "web",
                "command": [
                    "pnpm",
                    "exec",
                    "vite",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "{port}",
                    "--strictPort",
                ],
                "cwd": str(package_root),
                "port": 0,
                "port_env": "PORT",
                "source": INFERRED_VITE_SOURCE,
            }
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def resolve_output(
    run_dir: Path,
    run: dict,
    case: dict,
    *,
    manifest_loader=load_app_manifest,
    allow_root_resources: bool = False,
) -> dict:
    """Resolve a reviewable artifact and, separately, a safe launch description."""
    warnings: list[str] = []
    if run.get("status") in ACTIVE_STATUSES:
        return _result(
            "pending",
            "run",
            None,
            None,
            "Run is still queued or running; wait for completion before opening or starting its output",
            warnings,
        )
    run_dir = Path(run_dir)
    if run_dir.is_symlink() or not run_dir.is_dir():
        return _result(
            "unavailable", None, None, None, "Run directory is missing or unsafe", warnings
        )
    case = case if isinstance(case, dict) else {}
    launch = None
    invalid_manifest = False
    try:
        launch = manifest_loader(run_dir, case)
    except (OSError, ValueError, RuntimeError, TypeError) as error:
        invalid_manifest = True
        _warning(warnings, f"Invalid app manifest: {error}")
    artifact, static_kind, literal, remaining = _static_artifact(
        run_dir, run, case, warnings, allow_root_resources=allow_root_resources
    )
    if launch is not None:
        if not isinstance(launch, dict) or launch.get("kind") not in {"web", "terminal"}:
            invalid_manifest = True
            launch = None
            _warning(warnings, "Invalid app manifest: unsupported normalized launch description")
        else:
            return _result(
                launch["kind"],
                launch.get("source", "manifest"),
                artifact,
                launch,
                "Explicit application launch is available",
                warnings,
            )
    if static_kind == "page" or (static_kind == "image" and literal):
        return _result(
            static_kind,
            "artifact",
            artifact,
            None,
            "Saved output opens directly; no application process is needed",
            warnings,
        )
    if not invalid_manifest:
        launch = _infer_vite(run_dir, warnings, remaining, _removed_node_modules(run))
        if launch:
            return _result(
                "web",
                INFERRED_VITE_SOURCE,
                artifact,
                launch,
                "Local Vite frontend is available; use Start app explicitly before browser capture",
                warnings,
            )
    if static_kind == "image":
        return _result(
            "image",
            "artifact",
            artifact,
            None,
            "Saved image opens directly; no application process is needed",
            warnings,
        )
    reason = (
        "Fix hardcase-app.json before launching; no independently runnable saved page or image is available"
        if invalid_manifest
        else "No runnable saved page, image, or supported launch was found. Provide a valid hardcase-app.json argv manifest or a built standalone HTML output"
    )
    return _result("unavailable", None, None, None, reason, warnings)
