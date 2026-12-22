"""Confined, bounded artifact capture and content-only verification.

These checks establish file validity, not task quality or browser correctness.
All captured bytes are read beneath a run workspace or an explicitly declared
exact /tmp path. Symlinks are not followed, including in parent directories.
"""

from __future__ import annotations

import csv
import fnmatch
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import tomllib
import xml.etree.ElementTree as ET
import zlib
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

MAX_FILE_SIZE = 32 * 1024 * 1024
MAX_ARTIFACTS = 300
_MEDIA = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
    ".svg",
    ".html",
    ".htm",
    ".pdf",
    ".mp4",
    ".webm",
    ".mov",
    ".m4v",
    ".wav",
    ".mp3",
    ".ogg",
}
_CODE = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".jsx",
    ".ts",
    ".tsx",
    ".css",
    ".json",
    ".md",
    ".txt",
    ".sh",
    ".sql",
    ".toml",
    ".yaml",
    ".yml",
    ".ipynb",
    ".rs",
    ".go",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".vue",
    ".svelte",
}
_EXCLUDED_DIRS = {
    "node_modules",
    "venv",
    "__pycache__",
    "vendor",
    "third_party",
    "third-party",
    "site-packages",
    "tmp",
    "cache",
    "caches",
    "cache-files",
    "uv-cache",
    "secrets",
    "credentials",
}
_EXCLUDED_NAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "uv.lock",
    "poetry.lock",
    "Cargo.lock",
    "go.sum",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
}
_KEY_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".p8", ".keystore"}
_PRIVATE_BYTES = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]* )?PRIVATE KEY-----|-----BEGIN OPENSSH PRIVATE KEY-----|\"private_key\"\s*:\s*\"-----BEGIN"
)
_TMP_ROOT = Path("/tmp").resolve()


def _parts(relative: str | Path) -> tuple[str, ...]:
    path = PurePosixPath(str(relative))
    if path.is_absolute() or not path.parts or any(p in {"..", ""} for p in path.parts):
        raise ValueError("Path must be a nonempty relative path without traversal")
    return path.parts


def artifact_allowed(relative: str | Path, *, browser_dependency: bool = False) -> bool:
    try:
        parts = _parts(relative)
    except ValueError:
        return False
    # Vendor trees remain pruned from discovery. Only an exact dependency
    # reference may cross this one exclusion; all privacy filters still apply.
    if any(
        p.startswith(".")
        or (p.lower() in _EXCLUDED_DIRS and not (browser_dependency and p.lower() == "vendor"))
        for p in parts
    ):
        return False
    name = parts[-1]
    return (
        name.lower() not in {value.lower() for value in _EXCLUDED_NAMES}
        and not name.lower().endswith(".lock")
        and Path(name).suffix.lower() not in _KEY_SUFFIXES
    )


def open_parent(root: Path, relative: str | Path, *, create: bool = False) -> tuple[int, str]:
    parts = _parts(relative)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, mode=0o755, dir_fd=descriptor)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor, parts[-1]
    except BaseException:
        os.close(descriptor)
        raise


def read_artifact(
    root: Path, relative: str | Path, *, limit: int = MAX_FILE_SIZE
) -> tuple[bytes, os.stat_result]:
    parent, name = open_parent(root, relative)
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError("Artifact must be a regular file within the size limit")
        chunks = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(descriptor)
        if not remaining or (before.st_size, before.st_mtime_ns) != (
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ValueError("Artifact exceeds the size limit or changed during capture")
        return b"".join(chunks), after
    finally:
        os.close(descriptor)


def _fingerprint(data: bytes, info: os.stat_result) -> dict:
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "mtime_ns": info.st_mtime_ns,
        "inode": info.st_ino,
    }


def _external_paths(case: dict):
    for value in case.get("external_artifacts", []) or []:
        value = value.get("path") if isinstance(value, dict) else value
        if not isinstance(value, str) or any(c in value for c in "*?[]\x00"):
            continue
        path = PurePosixPath(value)
        if ".." in path.parts:
            continue
        for prefix in (PurePosixPath("/tmp"), PurePosixPath("/private/tmp")):
            try:
                relative = path.relative_to(prefix)
            except ValueError:
                continue
            if str(relative) != "." and artifact_allowed(relative):
                yield value, Path(str(relative))
            break


def snapshot_external(case: dict) -> dict:
    """Fingerprint only declared exact /tmp files; None means absent/unreadable."""
    result = {}
    for declared, relative in _external_paths(case):
        try:
            data, info = read_artifact(_TMP_ROOT, relative)
            result[declared] = _fingerprint(data, info)
        except (OSError, ValueError):
            result[declared] = None
    return result


def _patterns(case: dict) -> list[str]:
    values = case.get("artifact_patterns", []) or []
    return [
        p
        for p in values
        if isinstance(p, str) and not p.startswith("/") and ".." not in PurePosixPath(p).parts
    ]


def _matches(relative: Path, patterns: list[str]) -> bool:
    name = relative.as_posix()
    return any(
        fnmatch.fnmatchcase(name, p) or (p.startswith("**/") and fnmatch.fnmatchcase(name, p[3:]))
        for p in patterns
    )


def _walk(root: Path):
    if not root.is_dir() or root.is_symlink():
        return
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(
            d
            for d in dirs
            if artifact_allowed(Path(directory, d).relative_to(root))
            and not Path(directory, d).is_symlink()
        )
        for name in sorted(files):
            relative = Path(directory, name).relative_to(root)
            if artifact_allowed(relative):
                yield relative


def _css_references(content: str) -> list[str]:
    urls = re.findall(
        r"""url\(\s*(?:"([^"]+)"|'([^']+)'|([^'"\s)]+))\s*\)""",
        content,
        flags=re.IGNORECASE,
    )
    return [double or single or unquoted for double, single, unquoted in urls] + re.findall(
        r"@import\s+['\"]([^'\"]+)", content, flags=re.IGNORECASE
    )


class _HTMLReferences(HTMLParser):
    def __init__(self, *, include_css: bool = False):
        super().__init__(convert_charrefs=True)
        self.references: list[str] = []
        self.tags: set[str] = set()
        self.include_css = include_css
        self._style = False

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        if self.include_css and tag == "style":
            self._style = True
        for key, value in attrs:
            if not value:
                continue
            if key in {"src", "href", "poster"}:
                self.references.append(value)
            elif self.include_css and key == "style":
                self.references.extend(_css_references(value))
            elif key == "srcset":
                self.references.extend(
                    item.strip().split()[0] for item in value.split(",") if item.strip()
                )

    def handle_endtag(self, tag):
        if tag == "style":
            self._style = False

    def handle_data(self, data):
        if self._style:
            self.references.extend(_css_references(data))


def _dependencies(relative: Path, data: bytes):
    suffix = relative.suffix.lower()
    if suffix not in {".html", ".htm", ".css", ".js", ".mjs", ".jsx", ".ts", ".tsx"}:
        return
    content = data.decode("utf-8", errors="replace")
    references = []
    if suffix in {".html", ".htm"}:
        parser = _HTMLReferences(include_css=True)
        parser.feed(content)
        references.extend(parser.references)
    elif suffix == ".css":
        references.extend(_css_references(content))
    else:
        references.extend(
            re.findall(
                r"(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)['\"](\.[^'\"]+)['\"]",
                content,
            )
        )
    for reference in references:
        try:
            parsed = urlsplit(reference)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            decoded = unquote(parsed.path)
            if "\x00" in decoded or "\\" in decoded:
                continue
            base = (
                PurePosixPath()
                if decoded.startswith("/")
                else PurePosixPath(relative.parent.as_posix())
            )
            parts = []
            for part in (base / decoded.lstrip("/")).parts:
                if part == "..":
                    if not parts:
                        raise ValueError("Dependency escapes root")
                    parts.pop()
                elif part != ".":
                    parts.append(part)
            target = Path(*parts)
            if artifact_allowed(target, browser_dependency=True):
                yield target
        except ValueError:
            continue


def _store(root: Path, relative: Path, data: bytes, mode: int) -> Path:
    """Never overwrite an existing file, or follow a destination symlink."""
    digest = hashlib.sha256(data).hexdigest()
    candidates = [
        relative,
        relative.with_name(f"{relative.stem}.{digest[:16]}{relative.suffix}"),
    ]
    for target in candidates:
        parent, name = open_parent(root, target, create=True)
        try:
            try:
                descriptor = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o755 if mode & 0o111 else 0o644,
                    dir_fd=parent,
                )
            except FileExistsError:
                previous, _ = read_artifact(root, target)
                if hashlib.sha256(previous).hexdigest() == digest:
                    return target
                continue
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
            return target
        finally:
            os.close(parent)
    raise ValueError("Conflicting artifact destination")


def _kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg"}:
        return "image"
    if suffix in {".html", ".htm"}:
        return "html"
    if suffix in {".mp4", ".webm", ".mov", ".m4v"}:
        return "video"
    if suffix in {".wav", ".mp3", ".ogg"}:
        return "audio"
    if suffix == ".wasm":
        return "file"
    return "pdf" if suffix == ".pdf" else "code"


def snapshot_artifacts(
    run_dir: Path, case: dict, *, before_external: dict | None = None, report: dict | None = None
) -> list[dict]:
    """Archive selected outputs plus their confined static dependencies.

    External capture is disabled without an explicit pre-run snapshot. Existing
    repository source is not automatically archived: source files need a case
    pattern or a local dependency reference from a selected deliverable.
    When given, ``report`` receives the file limit and how many matching files were left out.
    """
    run_dir = run_dir.resolve(strict=True)
    root = run_dir / "artifacts"
    if root.is_symlink():
        raise ValueError("Artifact root must not be a symlink")
    root.mkdir(exist_ok=True)
    workspace = run_dir / "workspace"
    patterns = _patterns(case)
    result: list[dict] = []
    seen: set[tuple[str, str]] = set()
    archived: set[str] = set()
    queue: list[tuple[Path, Path, Path, dict]] = []
    queue.extend(
        (root, relative, relative, {"source": "artifact", "path": relative.as_posix()})
        for relative in _walk(root)
        if relative.suffix.lower() in _MEDIA | _CODE or _matches(relative, patterns)
    )
    for declared, relative in _external_paths(case):
        if before_external is None or declared not in before_external:
            continue
        try:
            data, info = read_artifact(_TMP_ROOT, relative)
            after = _fingerprint(data, info)
            if after == before_external[declared]:
                continue
            folder = hashlib.sha256(relative.parent.as_posix().encode()).hexdigest()[:12]
            destination = Path("external", folder, relative.name)
            queue.append(
                (
                    _TMP_ROOT,
                    relative,
                    destination,
                    {
                        "source": "external",
                        "path": declared,
                        "capture": "new" if before_external[declared] is None else "changed",
                        "before": before_external[declared],
                        "after": after,
                    },
                )
            )
        except (OSError, ValueError):
            continue
    queue.extend(
        (
            workspace,
            relative,
            Path("workspace") / relative,
            {"source": "workspace", "path": relative.as_posix()},
        )
        for relative in _walk(workspace)
        if (_matches(relative, patterns) if patterns else relative.suffix.lower() in _MEDIA)
    )
    # Earlier archive copies, external captures, and workspace matches share one file limit.
    queue = _breadth_first(queue)
    index = 0
    while index < len(queue) and len(result) < MAX_ARTIFACTS:
        source, relative, destination, provenance = queue[index]
        index += 1
        identity = (str(source), relative.as_posix())
        if identity in seen or not artifact_allowed(
            relative, browser_dependency="dependency_of" in provenance
        ):
            continue
        seen.add(identity)
        try:
            data, info = read_artifact(source, relative)
            if _PRIVATE_BYTES.search(data):
                continue
            if (
                provenance["source"] == "external"
                and _fingerprint(data, info) != provenance["after"]
            ):
                continue
            target = (
                destination if source == root else _store(root, destination, data, info.st_mode)
            )
            # A previously archived entrypoint may still lack dependencies that
            # exist in the workspace. Discover them before deduplicating output.
            # External declarations authorize exact files, never adjacent /tmp files.
            if provenance["source"] != "external":
                for dependency in _dependencies(relative, data):
                    dependency_target = (
                        dependency if source == root else Path("workspace") / dependency
                    )
                    queue.append(
                        (
                            source,
                            dependency,
                            dependency_target,
                            {
                                "source": provenance["source"],
                                "path": dependency.as_posix(),
                                "dependency_of": relative.as_posix(),
                            },
                        )
                    )
            path = target.as_posix()
            if path in archived:
                continue
            archived.add(path)
            digest = hashlib.sha256(data).hexdigest()
            kind = _kind(target)
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if target.suffix.lower() == ".wasm":
                mime = "application/wasm"
            elif kind == "code":
                mime = "text/plain"
            result.append(
                {
                    "id": hashlib.sha256(path.encode()).hexdigest()[:16],
                    "path": path,
                    "name": target.name,
                    "kind": kind,
                    "mime": mime,
                    "size": len(data),
                    "url": f"/artifacts/{quote(run_dir.name, safe='')}/{quote(path, safe='/')}",
                    "sha256": digest,
                    "provenance": provenance,
                }
            )
        except (OSError, ValueError, UnicodeError):
            continue
    if report is not None:
        pending = {destination.as_posix() for _, _, destination, _ in queue[index:]}
        report.update(limit=MAX_ARTIFACTS, omitted=len(pending - archived))
    return result


def _breadth_first(entries):
    """Order candidates so each folder's first files come before any folder's later files.

    The file limit fills in queue order. In plain walk order one bulky folder, such as raw
    query results, could take every slot before the application's sources and manifests.
    """
    ranks: dict[Path, int] = {}
    keyed = []
    for entry in entries:
        destination = entry[2]
        rank = ranks.get(destination.parent, 0)
        ranks[destination.parent] = rank + 1
        keyed.append(((rank, len(destination.parts), destination.as_posix()), entry))
    return [entry for _, entry in sorted(keyed, key=lambda item: item[0])]


def load_app_manifest(run_dir: Path, case: dict) -> dict | None:
    """Return validated argv launch metadata; never parse or evaluate a shell."""
    workspace = run_dir.resolve(strict=True) / "workspace"
    if workspace.is_symlink() or not workspace.is_dir():
        raise ValueError("Application workspace must be a real directory")
    source = "case"
    try:
        data, _ = read_artifact(workspace, "hardcase-app.json", limit=64 * 1024)
    except FileNotFoundError:
        manifest = case.get("launch")
        if not manifest:
            return None
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read app manifest safely: {error}") from error
    else:
        source = "hardcase-app.json"
        try:
            manifest = json.loads(data)
        except (ValueError, UnicodeError) as error:
            raise ValueError(f"Invalid app manifest JSON: {error}") from error
    if not isinstance(manifest, dict):
        raise ValueError("App manifest must be an object")
    command = manifest.get("command")
    if (
        not isinstance(command, list)
        or not command
        or len(command) > 128
        or any(
            not isinstance(arg, str) or not arg or len(arg) > 8192 or "\x00" in arg
            for arg in command
        )
    ):
        raise ValueError("App command must be a nonempty argv list of strings")
    cwd = manifest.get("cwd", ".")
    if (
        not isinstance(cwd, str)
        or "\x00" in cwd
        or Path(cwd).is_absolute()
        or ".." in Path(cwd).parts
    ):
        raise ValueError("App cwd must be relative and confined to its workspace")
    target = workspace / cwd
    if not target.is_dir() or target.is_symlink() or not target.resolve().is_relative_to(workspace):
        raise ValueError("App cwd must be a directory inside its workspace")
    # Check every ancestor, not only the final cwd component.
    for parent in target.relative_to(workspace).parents:
        if (workspace / parent).is_symlink():
            raise ValueError("App cwd cannot contain symlinks")
    kind = manifest.get("kind", "web")
    if kind not in {"web", "terminal"}:
        raise ValueError("App kind must be web or terminal")
    port = manifest.get("port", 0)
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("App port must be an integer from 0 to 65535")
    port_env = manifest.get("port_env", "PORT")
    if not isinstance(port_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", port_env):
        raise ValueError("App port_env must be an environment variable name")
    if port_env in {
        "HOME",
        "PATH",
        "CODEX_HOME",
        "GH_CONFIG_DIR",
        "PYTHONPATH",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
    }:
        raise ValueError("App port_env cannot overwrite a reserved process environment variable")
    return {
        "command": list(command),
        "cwd": str(target.resolve()),
        "kind": kind,
        "port": port,
        "port_env": port_env,
        "source": source,
    }


def _png(data: bytes) -> str:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG signature")
    position, compressed, header, ended = 8, bytearray(), None, False
    while position + 12 <= len(data):
        length = struct.unpack_from(">I", data, position)[0]
        kind = data[position + 4 : position + 8]
        end = position + length + 12
        if end > len(data):
            raise ValueError("Truncated PNG chunk")
        content = data[position + 8 : end - 4]
        expected_crc = struct.unpack_from(">I", data, end - 4)[0]
        if zlib.crc32(kind + content) & 0xFFFFFFFF != expected_crc:
            raise ValueError("PNG chunk checksum mismatch")
        if header is None and kind != b"IHDR":
            raise ValueError("PNG must begin with IHDR")
        if kind == b"IHDR":
            if header is not None or length != 13:
                raise ValueError("Invalid PNG IHDR")
            header = struct.unpack(">IIBBBBB", content)
        elif kind == b"IDAT":
            compressed.extend(content)
        elif kind == b"IEND":
            if length != 0 or end != len(data):
                raise ValueError("Invalid PNG end chunk")
            ended = True
            break
        position = end
    if not header or not ended or not compressed:
        raise ValueError("PNG is incomplete")
    width, height, depth, color, compression, filtering, interlace = header
    depths = {0: {1, 2, 4, 8, 16}, 2: {8, 16}, 3: {1, 2, 4, 8}, 4: {8, 16}, 6: {8, 16}}
    if (
        not width
        or not height
        or depth not in depths.get(color, set())
        or compression
        or filtering
        or interlace not in {0, 1}
    ):
        raise ValueError("Invalid PNG image parameters")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    passes = (
        [(0, 0, 1, 1)]
        if interlace == 0
        else [
            (0, 0, 8, 8),
            (4, 0, 8, 8),
            (0, 4, 4, 8),
            (2, 0, 4, 4),
            (0, 2, 2, 4),
            (1, 0, 2, 2),
            (0, 1, 1, 2),
        ]
    )
    rows = []
    expected = 0
    for x, y, dx, dy in passes:
        cols = max(0, (width - x + dx - 1) // dx)
        count = max(0, (height - y + dy - 1) // dy) if cols else 0
        row_size = (cols * channels * depth + 7) // 8 + 1
        expected += count * row_size
        rows.append((count, row_size))
    if expected > 64 * 1024 * 1024:
        raise ValueError("PNG decoded size exceeds validation limit")
    decoder = zlib.decompressobj()
    decoded = decoder.decompress(bytes(compressed), expected + 1)
    if (
        len(decoded) != expected
        or not decoder.eof
        or decoder.unused_data
        or decoder.unconsumed_tail
    ):
        raise ValueError("PNG pixel data is incomplete or has the wrong size")
    offset = 0
    for count, row_size in rows:
        for _ in range(count):
            if decoded[offset] > 4:
                raise ValueError("Invalid PNG scanline filter")
            offset += row_size
    return f"PNG chunks, checksums, and pixel stream decoded ({width} x {height}); visual content not judged."


VALIDATOR_VERSION = 2
VALIDATION_SCOPE = (
    "Content checks only. Task completion, visual quality, and live application behavior are "
    "not established."
)
# An exact case pattern with one of these suffixes names a deliverable the prompt asks for. Other
# exact patterns, such as lockfiles or hardcase-app.json, are optional supporting files.
_DELIVERABLE_SUFFIXES = {".svg", ".png", ".html", ".htm", ".py", ".csv", ".mp4", ".blend", ".pdf"}
_HTML_SUFFIXES = {".html", ".htm"}
_CHECK_ERRORS = (OSError, ValueError, SyntaxError, ET.ParseError, zlib.error, csv.Error)
_CHECK_NAMES = {
    ".svg": "svg_document",
    ".png": "png_decode",
    ".py": "python_compile",
    ".csv": "csv_table",
    ".mp4": "video_probe",
    ".blend": "blend_file",
    ".pdf": "pdf_document",
}
# Requirements a prompt states beyond naming a file, keyed by stable case ID. Case frontmatter would
# change the case revision, which the UI uses to pair comparable attempts.
_CONTRACTS: dict[str, dict] = {
    "02-lamp": {"uv_scripts": ("02_lamp.py",)},
    "03-dictate": {"uv_scripts": ("03_dictate.py",)},
    "04-customers": {"csv_rows": {"customers-1000.csv": 1000}},
    "15-language-model-lab": {"wasm_module": True},
    "18-pelican3d": {
        "video": {
            "codec": "h264",
            "pix_fmt": "yuv420p",
            "width": 1280,
            "height": 720,
            "seconds": 8,
            "fps": 24,
        },
        "still_matches_video": ("18_pelican3d.png", "18_pelican3d.mp4"),
    },
    "21-firecracker-field-guide": {"pdf_pages": (26, 34)},
}


def _pdf(data: bytes, page_range: tuple[int, int] | None) -> str:
    if not data.startswith(b"%PDF-"):
        raise ValueError("Missing PDF header")
    executable = shutil.which("pdfinfo")
    if not executable:
        raise ValueError("Poppler pdfinfo is unavailable. The PDF was not inspected.")
    try:
        result = subprocess.run(
            [executable, "-f", "1", "-l", "1", "-"],
            input=data,
            capture_output=True,
            timeout=15,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError("pdfinfo timed out reading the document") from error
    counts = re.findall(rb"^Pages:[ \t]+([0-9]+)[ \t]*$", result.stdout, re.M)
    if result.returncode or not counts or (pages := int(counts[-1])) < 1:
        raise ValueError("pdfinfo could not read a positive page count")
    if page_range and not page_range[0] <= pages <= page_range[1]:
        raise ValueError(f"PDF has {pages} pages. Expected {page_range[0]} to {page_range[1]}.")
    return f"PDF has {pages} pages. Layout and editorial quality were not assessed."


def _svg(data: bytes, _info=None) -> str:
    document = ET.fromstring(data)
    if document.tag.split("}")[-1] != "svg":
        raise ValueError("XML root is not SVG")
    drawable = {"path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "use"}
    if not any(element.tag.split("}")[-1] in drawable | {"image"} for element in document.iter()):
        raise ValueError("SVG contains no drawable elements")
    return "SVG XML parsed and contains drawable elements; illustration quality not judged."


def _png_size(data: bytes) -> tuple[int, int]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        raise ValueError("Invalid PNG header")
    return struct.unpack(">II", data[16:24])


def _python_source(data: bytes, name: str) -> str:
    compile(data, name, "exec", dont_inherit=True)
    return "Python syntax compiles; application behavior was not executed."


def _uv_script(data: bytes, info: os.stat_result, name: str) -> str:
    content = data.decode("utf-8")
    lines = content.splitlines()
    if not lines or not lines[0].startswith("#!") or not re.search(r"\buv\s+run\b", lines[0]):
        raise ValueError("Missing executable uv run shebang")
    match = re.search(r"(?m)^# /// script\s*\n(.*?)^# ///\s*$", content, flags=re.S)
    if not match:
        raise ValueError("Missing PEP 723 script metadata")
    metadata_lines = match.group(1).splitlines()
    if any(not line.startswith("#") for line in metadata_lines):
        raise ValueError("PEP 723 metadata must be commented")
    metadata = tomllib.loads(
        "\n".join(line[2:] if line.startswith("# ") else line[1:] for line in metadata_lines)
    )
    if not isinstance(metadata.get("dependencies", []), list) or any(
        not isinstance(value, str) for value in metadata.get("dependencies", [])
    ):
        raise ValueError("PEP 723 dependencies must be a list of strings")
    if "requires-python" in metadata and not isinstance(metadata["requires-python"], str):
        raise ValueError("PEP 723 requires-python must be a string")
    if not info.st_mode & 0o111:
        raise ValueError(f"Script is not executable, so ./{name} will fail")
    return (
        "Executable uv shebang and PEP 723 TOML metadata validated; dependencies and application "
        "behavior not tested."
    )


def _csv(data: bytes, rows: int | None) -> str:
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    table = [record for record in reader if any(cell.strip() for cell in record)]
    if len(table) < 2:
        raise ValueError("CSV needs a header row and at least one data row")
    width = len(table[0])
    if width < 2 or any(not cell.strip() for cell in table[0]):
        raise ValueError("CSV header must name at least two columns")
    ragged = next(
        (index for index, record in enumerate(table[1:], 1) if len(record) != width), None
    )
    if ragged is not None:
        raise ValueError(f"CSV record {ragged} has a different number of fields than the header")
    count = len(table) - 1
    if rows is not None and count != rows:
        raise ValueError(f"CSV has {count} data rows, expected {rows}")
    return f"CSV parsed: {count} data rows and {width} columns; values not judged."


def _blend(data: bytes, _info=None) -> str:
    if data.startswith(b"BLENDER"):
        return "Blender file header recognized; scene contents not judged."
    if data.startswith(b"\x1f\x8b"):
        if (
            zlib.decompressobj(16 + zlib.MAX_WBITS)
            .decompress(data[:65536], 16)
            .startswith(b"BLENDER")
        ):
            return "Gzip-compressed Blender file header recognized; scene contents not judged."
        raise ValueError("Gzip stream does not contain a Blender file")
    if data.startswith(b"\x28\xb5\x2f\xfd"):
        # The standard library cannot decompress Zstandard here, so only the frame header is known.
        return "Zstandard-compressed Blender file frame recognized; scene contents not judged."
    raise ValueError("Not a Blender file: unrecognized header")


def _leb128(data: bytes, position: int) -> tuple[int, int]:
    result = shift = 0
    for _ in range(5):
        if position >= len(data):
            raise ValueError("Truncated WebAssembly integer")
        byte = data[position]
        position += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, position
        shift += 7
    raise ValueError("WebAssembly integer is too long")


def _wasm(data: bytes, _info=None) -> str:
    if data[:4] != b"\0asm":
        raise ValueError("Missing WebAssembly magic header")
    if data[4:8] != b"\x01\0\0\0":
        raise ValueError("Unsupported WebAssembly binary version")
    position, bodies = 8, 0
    while position < len(data):
        section = data[position]
        size, position = _leb128(data, position + 1)
        if section > 13 or position + size > len(data):
            raise ValueError("Malformed WebAssembly section")
        if section == 10:
            bodies, _ = _leb128(data, position)
        position += size
    if not bodies:
        raise ValueError("WebAssembly module has no function bodies")
    return (
        f"WebAssembly module structure parsed with {bodies} function bodies; numeric behavior "
        "not executed."
    )


def _probe_video(data: bytes) -> dict:
    executable = shutil.which("ffprobe")
    if not executable:
        raise ValueError("ffprobe is unavailable; the video was not inspected")
    # MP4 indexes often sit at the end of the file, so probe a seekable copy.
    with tempfile.NamedTemporaryFile(suffix=".mp4") as copy:
        copy.write(data)
        copy.flush()
        try:
            probe = subprocess.run(
                [
                    executable,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-count_packets",
                    "-show_entries",
                    "stream=codec_name,pix_fmt,width,height,nb_read_packets,avg_frame_rate,"
                    "r_frame_rate:format=duration",
                    "-of",
                    "json",
                    copy.name,
                ],
                capture_output=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError("ffprobe timed out reading the video") from error
    if probe.returncode:
        detail = probe.stderr.decode("utf-8", errors="replace")[-500:]
        raise ValueError(f"ffprobe could not read the video: {detail}")
    information = json.loads(probe.stdout)
    stream = (information.get("streams") or [{}])[0]

    def rate(value) -> float:
        numerator, _, denominator = str(value).partition("/")
        try:
            return float(numerator) / float(denominator or 1)
        except (ValueError, ZeroDivisionError):
            return 0.0

    return {
        "codec": stream.get("codec_name"),
        "pix_fmt": stream.get("pix_fmt"),
        "width": stream.get("width") or 0,
        "height": stream.get("height") or 0,
        "duration": float((information.get("format") or {}).get("duration") or 0),
        "frames": stream.get("nb_read_packets"),
        "fps": rate(stream.get("avg_frame_rate")) or rate(stream.get("r_frame_rate")),
    }


def _video(data: bytes, requirements: dict | None) -> tuple[str, dict]:
    info = _probe_video(data)
    width, height, seconds, fps = info["width"], info["height"], info["duration"], info["fps"]
    if not width or not height or seconds <= 0:
        raise ValueError("No decodable video stream with a positive duration")
    problems = []
    if requirements:
        if info["codec"] != requirements["codec"]:
            problems.append(f"codec {info['codec']!r}, expected {requirements['codec']}")
        if info["pix_fmt"] != requirements["pix_fmt"]:
            problems.append(f"pixel format {info['pix_fmt']!r}, expected {requirements['pix_fmt']}")
        if width < requirements["width"] or height < requirements["height"]:
            problems.append(
                f"{width}x{height}, expected at least {requirements['width']}x{requirements['height']}"
            )
        if seconds < requirements["seconds"]:
            problems.append(f"{seconds:.2f}s, expected at least {requirements['seconds']}s")
        if fps < requirements["fps"] - 0.01:
            problems.append(f"{fps:.2f} fps, expected at least {requirements['fps']}")
    if problems:
        raise ValueError("; ".join(problems))
    detail = (
        f"ffprobe read a {info['codec']} video: {width}x{height}, {seconds:.1f}s, {fps:.2f} fps, "
        f"{info['frames']} frames; animation and 3D quality not judged."
    )
    return detail, info


def _still_resolution(data: bytes, video: dict) -> str:
    width, height = _png_size(data)
    if (width, height) != (video["width"], video["height"]):
        raise ValueError(
            f"Still is {width}x{height}, but the video is {video['width']}x{video['height']}"
        )
    return f"Still and video share the {width}x{height} resolution."


def _html_document(data: bytes) -> _HTMLReferences:
    parser = _HTMLReferences()
    parser.feed(data.decode("utf-8"))
    parser.close()
    if not {"html", "body"}.issubset(parser.tags):
        raise ValueError("HTML document must contain html and body elements")
    return parser


def _looks_like_document(data: bytes) -> bool:
    head = data[:4096].lower()
    return b"<!doctype html" in head or b"<html" in head


def _deliverable(artifact: dict) -> str:
    """Name an archived file the way a case pattern names it."""
    provenance = artifact.get("provenance") if isinstance(artifact.get("provenance"), dict) else {}
    if provenance.get("source") == "external":
        return PurePosixPath(str(provenance.get("path", ""))).name
    return artifact["path"].removeprefix("workspace/")


def _regular_file(root: Path, relative: PurePosixPath) -> bool:
    try:
        parent, name = open_parent(root, relative.as_posix())
    except (OSError, ValueError):
        return False
    try:
        return stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
    except OSError:
        return False
    finally:
        os.close(parent)


def _absent_references(
    references: list[str], artifact: dict, archived: set[str], workspace: Path
) -> list[str]:
    """Relative src/href targets that neither the archive nor the workspace contains.

    Root-relative, templated, and excluded-folder references depend on a server or a build,
    so they are not judged. A file left out of the archive by its limits still counts when the
    workspace has it.
    """
    provenance = artifact.get("provenance") if isinstance(artifact.get("provenance"), dict) else {}
    # External captures are exact /tmp files by design, so their neighbors are never archived.
    if provenance.get("source") == "external":
        return []
    absent = []
    for reference in dict.fromkeys(references):
        parsed = urlsplit(reference)
        path = unquote(parsed.path)
        if (
            parsed.scheme
            or parsed.netloc
            or not path
            or path.startswith("/")
            or path.endswith("/")
            or any(character in path for character in "{}$\\\x00")
        ):
            continue
        parts = list(PurePosixPath(artifact["path"]).parent.parts)
        escaped = False
        for part in PurePosixPath(path).parts:
            if part == "..":
                if not parts:
                    escaped = True
                    break
                parts.pop()
            elif part != ".":
                parts.append(part)
        if escaped or not parts:
            continue
        target = PurePosixPath(*parts)
        relative = PurePosixPath(*parts[1:]) if parts[0] == "workspace" else target
        if not relative.parts or not artifact_allowed(relative, browser_dependency=True):
            continue
        if target.as_posix() not in archived and not _regular_file(workspace, relative):
            absent.append(reference)
    return absent


def _uncaptured(workspace: Path, relative: str) -> tuple[str, str]:
    """Explain a required deliverable that the archive does not contain."""
    try:
        read_artifact(workspace, relative)
    except FileNotFoundError:
        return "missing", "Required artifact was not captured."
    except (OSError, ValueError) as error:
        return "failed", f"Required artifact exists but could not be archived: {error}"
    return "missing", "Required artifact exists in the workspace but was not captured."


def validate_artifacts(run_dir: Path, case: dict, artifacts: list[dict]) -> dict:
    """Validate concrete content only, without executing model-generated code.

    Every exact case pattern with a deliverable suffix is required and checked by file type, and
    case contracts add the prompt's own requirements. Other captured HTML is checked only when it
    is a whole document: includes and test fixtures are fragments, not pages to open.
    """
    run_dir = Path(run_dir)
    root = run_dir.resolve(strict=True) / "artifacts"
    workspace = run_dir / "workspace"
    contract = _CONTRACTS.get(str(case.get("id", "")), {})
    patterns = _patterns(case)
    checks: list[dict] = []

    def record(name, status, detail):
        checks.append({"name": name, "status": status, "detail": detail})

    def check(name, artifact, validator):
        """Run a validator on verified archived bytes; a None detail means it does not apply."""
        try:
            data, info = read_artifact(root, artifact["path"])
            if artifact.get("sha256") and hashlib.sha256(data).hexdigest() != artifact["sha256"]:
                raise ValueError("Archived bytes changed after capture")
            detail = validator(data, info)
            if detail is not None:
                record(name, "passed", detail)
        except _CHECK_ERRORS as error:
            record(name, "failed", str(error))

    usable, invalid = [], []
    for artifact in artifacts:
        path = artifact.get("path") if isinstance(artifact, dict) else None
        try:
            if not isinstance(path, str):
                raise ValueError("Artifact path must be a string")
            _parts(path)
        except ValueError:
            invalid.append(repr(path))
            continue
        usable.append(artifact)
    if invalid:
        record(
            "artifact_paths",
            "failed",
            "Registered artifact paths must be confined relative paths: " + ", ".join(invalid[:5]),
        )
    archived = {artifact["path"] for artifact in usable}
    named: dict[str, dict] = {}
    for artifact in usable:
        named.setdefault(_deliverable(artifact), artifact)

    def find(pattern: str) -> dict | None:
        if pattern in named:
            return named[pattern]
        if f"**/{pattern}" in patterns:
            return next(
                (item for name, item in named.items() if name.endswith("/" + pattern)), None
            )
        return None

    videos: dict[str, dict] = {}
    entries: set[str] = set()
    for pattern in patterns:
        suffix = PurePosixPath(pattern).suffix.lower()
        if any(character in pattern for character in "*?[]") or suffix not in _DELIVERABLE_SUFFIXES:
            continue
        name = _CHECK_NAMES.get(suffix, f"html_document:{pattern}")
        artifact = find(pattern)
        if artifact is None:
            record(name, *_uncaptured(workspace, pattern))
        elif suffix in _HTML_SUFFIXES:
            entries.add(artifact["path"])

            def entry(data, _info, artifact=artifact):
                parser = _html_document(data)
                absent = _absent_references(parser.references, artifact, archived, workspace)
                if absent:
                    shown = ", ".join(absent[:5])
                    more = f", and {len(absent) - 5} more" if len(absent) > 5 else ""
                    raise ValueError(
                        f"Entry page references local files that do not exist: {shown}{more}"
                    )
                return (
                    "HTML baseline document structure parsed and its relative local references "
                    "exist; browser rendering, scripts, and task quality remain unverified."
                )

            check(name, artifact, entry)
        elif suffix == ".svg":
            check(name, artifact, _svg)
        elif suffix == ".png":
            check(name, artifact, lambda data, _: _png(data))
        elif suffix == ".pdf":
            check(name, artifact, lambda data, _: _pdf(data, contract.get("pdf_pages")))
        elif suffix == ".py":
            check(name, artifact, lambda data, _, pattern=pattern: _python_source(data, pattern))
        elif suffix == ".csv":
            rows = contract.get("csv_rows", {}).get(pattern)
            check(name, artifact, lambda data, _, rows=rows: _csv(data, rows))
        elif suffix == ".mp4":

            def probe(data, _info, pattern=pattern):
                detail, videos[pattern] = _video(data, contract.get("video"))
                return detail

            check(name, artifact, probe)
        else:
            check(name, artifact, _blend)
    for script in contract.get("uv_scripts", ()):
        if (artifact := find(script)) is not None:
            check(
                "uv_executable_script",
                artifact,
                lambda data, info, script=script: _uv_script(data, info, script),
            )
    still, video = contract.get("still_matches_video") or (None, None)
    if video in videos and (artifact := find(still)) is not None:
        check("still_resolution", artifact, lambda data, _: _still_resolution(data, videos[video]))
    if contract.get("wasm_module"):
        modules = [item for item in usable if item["path"].lower().endswith(".wasm")]
        if not modules:
            record(
                "wasm_module",
                "missing",
                "No WebAssembly module was captured; this case requires its numeric core to run "
                "in WebAssembly.",
            )
        for artifact in modules[:8]:
            check(f"wasm_module:{_deliverable(artifact)}", artifact, _wasm)
    for artifact in usable:
        if artifact["path"] in entries or PurePosixPath(artifact["path"]).suffix.lower() not in (
            _HTML_SUFFIXES
        ):
            continue

        def document(data, _info):
            if not _looks_like_document(data):
                return None
            _html_document(data)
            return (
                "HTML baseline document structure parsed; browser rendering, scripts, and task "
                "quality remain unverified."
            )

        check(f"html_document:{_deliverable(artifact)}", artifact, document)
    try:
        manifest_present = stat.S_ISREG((workspace / "hardcase-app.json").lstat().st_mode)
    except OSError:
        manifest_present = False
    if manifest_present:
        try:
            manifest = load_app_manifest(run_dir, case)
            record(
                "app_manifest",
                "passed",
                f"Launch manifest is a {manifest['kind']} argv command inside the workspace; the "
                "app was not started.",
            )
        except (OSError, ValueError) as error:
            record("app_manifest", "failed", str(error))
    if not artifacts:
        status = "missing"
        if not checks:
            record("artifact_capture", "missing", "No eligible deliverables were captured.")
    elif not checks:
        status = "unverified"
        record(
            "content_validation",
            "unverified",
            "Artifacts captured; no deterministic content validator applies to this case.",
        )
    elif all(item["status"] == "passed" for item in checks):
        status = "passed"
    elif all(item["status"] == "missing" for item in checks):
        status = "missing"
    else:
        status = "partial"
    return {
        "status": status,
        "checks": checks,
        "scope": VALIDATION_SCOPE,
        "validator_version": VALIDATOR_VERSION,
    }
