"""Verified, non-executing result export and hydration.

Version 2 bundles contain ``manifest.json`` and grouped
``runs/<case-id>/<model-folder>/<original-id>/`` trees. Version 1 flat bundles
remain readable. Export does not redact arbitrary log/source contents: publication still requires a
privacy review. After editing exported content, call ``reseal_results(root)``
to rebuild its file hashes. Historical source runs are never edited.
"""

from __future__ import annotations

import copy
import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .maintenance import completed_migration, locked_publication
from .schema import TERMINAL_STATUSES, utc_now_z, valid_id
from .store import parse_case

FORMAT = "hardcase-results"
VERSION = 2
# Version 3 stores each version 2 run tree as one deterministic zip, so Git LFS keeps history small.
ARCHIVE_VERSION = 3
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
# These formats already compress their bytes, so deflating them again only costs time.
_STORED_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
    ".mp4",
    ".webm",
    ".mov",
    ".m4v",
    ".mp3",
    ".ogg",
    ".zip",
    ".gz",
    ".tgz",
    ".xz",
    ".zst",
    ".bz2",
    ".7z",
    ".woff",
    ".woff2",
    ".glb",
}
PORTABILITY_VERSION = 1
MAX_JSON_BYTES = 64 * 1024 * 1024
PLAYER_STATE_EXCLUSION = (
    "Persisted player-session records contain authentication tokens; runtime state omitted"
)
SIDECARS = {
    "case.md",
    "prompt.txt",
    "invocation.json",
    "events.jsonl",
    "gateway-usage.jsonl",
    "stdout.log",
    "stderr.log",
    "setup.log",
    "dependencies.log",
    "host-tools.jsonl",
    "app.log",
}
EXCLUDED_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".cache",
    ".pnpm-store",
    ".hardcase-tools",
    ".next",
    ".nuxt",
    ".svelte-kit",
    "tmp",
    "cache",
    "caches",
    "uv-cache",
    ".aws",
    ".ssh",
    ".gnupg",
}


def _relative(value: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError("Bundle paths must be nonempty POSIX relative paths")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in {".", ".."} for p in path.parts):
        raise ValueError("Bundle path traversal is forbidden")
    if not path.parts or path.as_posix() != value:
        raise ValueError("Bundle paths must be normalized")
    return Path(*path.parts)


def _case_folder(case_id: str) -> str:
    return re.sub(r"^(\d+)-", r"\1_", valid_id(case_id))


def _model_folder(model: str) -> str:
    if not isinstance(model, str) or not model or "\x00" in model:
        raise ValueError("A nonempty exact model name is required for grouped results")
    if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", model):
        return model
    slug = re.sub(r"[^a-z0-9._-]+", "-", model.lower()).strip("._-")[:80] or "model"
    return f"{slug}--{hashlib.sha256(model.encode('utf-8')).hexdigest()[:10]}"


def _grouped_path(run: dict) -> Path:
    return (
        Path("runs")
        / _case_folder(run.get("case_id"))
        / _model_folder(run.get("model"))
        / valid_id(run.get("id"))
    )


def bundle_run_roots(manifest: dict) -> dict[str, Path]:
    """Validate explicit ownership roots independently of payload enumeration."""
    if (
        manifest.get("format") != FORMAT
        or type(manifest.get("version")) is not int
        or manifest["version"] not in {1, VERSION, ARCHIVE_VERSION}
        or not isinstance(manifest.get("runs"), list)
    ):
        raise ValueError("Unsupported results manifest format/version")
    roots, cases, models = {}, {}, {}
    # Comparing every root with every earlier root took seconds for a few hundred runs.
    taken, above = set(), set()
    for run in manifest["runs"]:
        if not isinstance(run, dict) or run.get("status") not in TERMINAL_STATUSES:
            raise ValueError("Manifest contains a nonterminal or malformed run")
        run_id = valid_id(run.get("id"))
        if run_id in roots:
            raise ValueError("Duplicate run ID in results manifest")
        if manifest["version"] == 1:
            expected = Path("runs") / run_id
            if run.get("path", expected.as_posix()) != expected.as_posix():
                raise ValueError("Misdeclared flat run root")
        else:
            expected = _grouped_path(run)
            if _relative(run.get("path")) != expected:
                raise ValueError("Misdeclared grouped run root")
            case_key, model_key = expected.parts[1:3]
            if case_key in cases and cases[case_key] != run["case_id"]:
                raise ValueError("Case folder collision in grouped results")
            if (case_key, model_key) in models and models[case_key, model_key] != run["model"]:
                raise ValueError("Model folder collision in grouped results")
            cases[case_key] = run["case_id"]
            models[case_key, model_key] = run["model"]
        parts = expected.parts
        ancestors = {parts[:depth] for depth in range(1, len(parts))}
        if parts in taken or parts in above or ancestors & taken:
            raise ValueError("Overlapping run roots in results manifest")
        taken.add(parts)
        above |= ancestors
        roots[run_id] = expected
    return roots


def _owning_root(path: Path, roots: dict[str, Path]) -> Path | None:
    return next((root for root in roots.values() if path.is_relative_to(root)), None)


def _root_owner(roots: dict[str, Path]):
    """`_owning_root` for many paths. Comparing every path with every root took minutes."""
    by_parts = {root.parts: root for root in roots.values()}
    depths = sorted({len(parts) for parts in by_parts})

    def owner(path: Path) -> Path | None:
        parts = path.parts
        # Run roots end in distinct run IDs at one depth per layout, so they never nest.
        return next(
            (by_parts[parts[:depth]] for depth in depths if parts[:depth] in by_parts), None
        )

    return owner


def _root(path: Path) -> Path:
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Bundle/source root must be a real directory")
    return path.resolve(strict=True)


@contextmanager
def _parent(root: Path, relative: Path):
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor, relative.name
    finally:
        os.close(descriptor)


def _mode(info) -> int:
    # Git preserves executability, not original umasks or special permission bits.
    return 0o755 if info.st_mode & 0o111 else 0o644


def archive_file(root: Path, relative: Path, destination: Path | None = None) -> dict:
    """Hash/copy a stable regular file without following any source symlinks."""
    with _parent(root, relative) as (parent, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Not a regular bundle file: {relative}")
        digest, size = hashlib.sha256(), 0
        output = None
        try:
            if destination is not None:
                destination.parent.mkdir(parents=True, exist_ok=True)
                output = destination.open("xb")
            remaining = before.st_size
            while remaining:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                remaining -= len(chunk)
                if output is not None:
                    output.write(chunk)
            after = os.fstat(handle.fileno())
            fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
            if size != before.st_size or any(
                getattr(before, key) != getattr(after, key) for key in fields
            ):
                raise ValueError(f"File changed during export/verification: {relative}")
        finally:
            if output is not None:
                output.close()
        if destination is not None:
            destination.chmod(_mode(before))
        return {
            "path": relative.as_posix(),
            "kind": "file",
            "size": size,
            "sha256": digest.hexdigest(),
            "mode": _mode(before),
        }


def _json(root: Path, relative: Path, expected: dict | None = None) -> dict:
    with _parent(root, relative) as (parent, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON_BYTES:
            raise ValueError(f"JSON must be a bounded regular file: {relative}")
        content = handle.read(MAX_JSON_BYTES + 1)
    if len(content) > MAX_JSON_BYTES:
        raise ValueError(f"JSON is too large: {relative}")
    if expected is not None and (
        len(content) != expected["size"]
        or hashlib.sha256(content).hexdigest() != expected["sha256"]
    ):
        raise ValueError(f"JSON changed after bundle verification: {relative}")
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {relative}")
    # Reject NaN/Infinity, including overflowing exponent literals, before any
    # destination writes can fail while serializing imported metadata.
    json.dumps(value, allow_nan=False)
    return value


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False, allow_nan=False)
        handle.write("\n")
    path.chmod(0o644)


def _replace_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}-{os.urandom(8).hex()}")
    try:
        write_json(temporary, value)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _walk(root: Path, relative: Path = Path()):
    """Yield entries without traversing symlinks; callers may prune directories."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if relative.parts:
        with _parent(root, relative) as (parent, name):
            descriptor = os.open(name, flags, dir_fd=parent)
    else:
        descriptor = os.open(root, flags)
    try:
        with os.scandir(descriptor) as iterator:
            for entry in sorted(iterator, key=lambda item: item.name):
                yield relative / entry.name, entry.stat(follow_symlinks=False)
    finally:
        os.close(descriptor)


def _private_name(name: str) -> bool:
    lower = name.lower()
    return (
        lower == ".ds_store"
        or lower in {".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials"}
        or lower.startswith(("credentials.", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
        or (
            lower.startswith(".env")
            and lower not in {".env.example", ".env.sample", ".env.template"}
        )
        or Path(lower).suffix in {".pem", ".key", ".p12", ".pfx", ".p8", ".keystore"}
    )


def _player_state(source: Path, relative: Path) -> tuple[str | None, str | None]:
    """Recognize one persisted player store, not arbitrary character definitions."""
    if relative.parts != ("workspace", "data", "characters.json"):
        return None, None
    with _parent(source, relative) as (parent, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON_BYTES:
            raise ValueError("Character state requires a bounded regular-file privacy review")
        content = handle.read(MAX_JSON_BYTES + 1)
    if len(content) > MAX_JSON_BYTES:
        raise ValueError("Character state exceeded the privacy-inspection size limit")
    digest = hashlib.sha256(content).hexdigest()
    try:
        value = json.loads(content)
    except (UnicodeError, ValueError):
        return None, digest
    if isinstance(value, dict):
        records = [value] if "token" in value else value.values()
    else:
        records = value if isinstance(value, list) else []
    identity_fields = {"id", "name", "player_id", "playerId", "character_id", "characterId"}
    if any(
        isinstance(record, dict)
        and identity_fields.intersection(record)
        and isinstance(record.get("token"), str)
        and bool(record["token"].strip())
        for record in records
    ):
        return PLAYER_STATE_EXCLUSION, digest
    return None, digest


def is_restricted(value: dict) -> bool:
    tags = value.get("tags") or []
    if not isinstance(tags, (list, tuple, str)):
        return True
    return value.get("data_scope") == "internal" or "internal-data" in tags


_TASK_FIELDS = (
    "id",
    "prompt",
    "repository",
    "external_artifacts",
    "cache_paths",
    "safety",
    "launch",
)


def _public_policy(case) -> bool:
    if not isinstance(case, dict) or not case or is_restricted(case):
        return False
    tags = case.get("tags") or []
    return case.get("data_scope") in ("none", "public") or (
        isinstance(tags, (list, tuple))
        and any(
            tag in {"public-data", "toy", "no-internal-data"}
            for tag in tags
            if isinstance(tag, str)
        )
    )


def _revision(value) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def _historical_task(run: dict) -> dict | None:
    snapshot = run.get("case_snapshot")
    required = {"id", "prompt", "repository", "external_artifacts", "markdown", "revision"}
    if (
        not isinstance(snapshot, dict)
        or not required.issubset(snapshot)
        or snapshot["id"] != run.get("case_id")
        or not isinstance(snapshot["prompt"], str)
        or not snapshot["prompt"].strip()
        or not isinstance(snapshot["markdown"], str)
        or not snapshot["markdown"].strip()
        or not _revision(snapshot["revision"])
    ):
        return None
    return {key: copy.deepcopy(snapshot.get(key)) for key in _TASK_FIELDS}


def _task_sha256(task: dict) -> str:
    content = json.dumps(
        task, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _matching_current_policy(run: dict, current) -> dict | None:
    """Attest only an unchanged, fully snapshotted task with an explicit policy."""
    task = _historical_task(run)
    if (
        task is None
        or is_restricted(run)
        or is_restricted(run["case_snapshot"])
        or not _public_policy(current)
        or not _revision(current.get("revision"))
        or any(task[key] != current.get(key) for key in _TASK_FIELDS)
    ):
        return None
    return {
        "version": 1,
        "source": "matching_current_case",
        "original_task_sha256": _task_sha256(task),
        "current_case": {
            **copy.deepcopy(task),
            "revision": current["revision"],
            "data_scope": current.get("data_scope"),
            "tags": copy.deepcopy(current.get("tags") or []),
        },
    }


def _valid_export_policy(run: dict) -> bool:
    portable = run.get("portability")
    annotation = portable.get("export_policy") if isinstance(portable, dict) else None
    if not isinstance(annotation, dict) or type(annotation.get("version")) is not int:
        return False
    expected = _matching_current_policy(run, annotation.get("current_case"))
    return expected is not None and annotation == expected


IMAGE_RECORD_FIELDS = frozenset(
    [
        "id",
        "case_id",
        "case_title",
        "case_revision",
        "profile_id",
        "harness",
        "model",
        "effort",
        "status",
        "created_at",
        "started_at",
        "finished_at",
        "exit_code",
        "duration_seconds",
        "artifacts",
        "evidence",
        "portability",
        "workspace",
        "app",
        "process",
    ]
)


def _images_only(run: dict) -> bool:
    return (
        isinstance(run.get("portability"), dict) and run["portability"].get("images_only") is True
    )


def _snapshot_policy_reason(run: dict) -> str | None:
    if _images_only(run):
        if set(run) - IMAGE_RECORD_FIELDS:
            return "Image-only records cannot include transcripts, data, or source metadata"
        return None
    snapshot = run.get("case_snapshot")
    if is_restricted(run) or (isinstance(snapshot, dict) and is_restricted(snapshot)):
        return "Internal/production-data run is restricted to its original machine"
    if _public_policy(snapshot) or _valid_export_policy(run):
        return None
    return (
        "Case snapshot lacks an authoritative data-export policy; review and declare "
        "data_scope: none/public or public-data/toy/no-internal-data tags before export"
    )


def policy_reason(store, run: dict) -> str | None:
    if run.get("status") not in TERMINAL_STATUSES:
        return "Nonterminal run; its workspace and events were not inspected"
    snapshot = run.get("case_snapshot")
    if is_restricted(run) or (isinstance(snapshot, dict) and is_restricted(snapshot)):
        return "Internal/production-data run is restricted to its original machine"
    try:
        current = store.case(run["case_id"])
    except (FileNotFoundError, KeyError):
        current = None
    except (OSError, ValueError):
        return "Current case policy is unreadable; export refused"
    if current is not None and is_restricted(current):
        return "Current case restricts internal/production-data export"
    if _public_policy(snapshot) or _matching_current_policy(run, current) is not None:
        return None
    return _snapshot_policy_reason(run) or (
        "Historical export policy requires an unchanged current case with explicit non-internal data policy"
    )


def _case_file_policy(root: Path, run: dict, expected: dict | None = None) -> None:
    path = root / "case.md"
    try:
        path.lstat()
    except FileNotFoundError:
        if expected is not None:
            raise ValueError("Original case.md disappeared after bundle verification") from None
        return
    with _parent(root, Path("case.md")) as (parent, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("Original case.md must be a regular file")
        content = handle.read(256 * 1024 + 1)
    if expected is not None and (
        len(content) != expected["size"]
        or hashlib.sha256(content).hexdigest() != expected["sha256"]
    ):
        raise ValueError("Original case.md changed after bundle verification")
    case = parse_case(run["case_id"], content.decode("utf-8"))
    if is_restricted(case):
        raise ValueError("Original case.md restricts internal/production-data export")


def portable_run(run: dict, workspace: Path | None = None) -> dict:
    result = copy.deepcopy(run)
    app = result.get("app")
    portable = dict(result.get("portability") or {})
    if isinstance(app, dict) and app:
        portable["original_app"] = {
            key: app[key] for key in ("kind", "status", "command", "source") if key in app
        }
    portable.update(version=PORTABILITY_VERSION, local_ownership_cleared=True)
    result.update(
        app=None,
        process=None,
        workspace=str(workspace) if workspace else "workspace",
        portability=portable,
    )
    return result


def reference_paths(run: dict, group: str):
    entries = run.get(group) or []
    if not isinstance(entries, list):
        raise ValueError(f"Invalid {group} manifest")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid {group} manifest entry")
        name = entry.get("path", entry.get("name", ""))
        if group == "evidence" and isinstance(name, str):
            name = name.removeprefix("evidence/")
        relative = _relative(name)
        if any(_private_name(part) for part in relative.parts):
            raise ValueError(f"Registered {group} contains a private/OS metadata path")
        if name not in seen:
            seen.add(name)
            yield Path(group) / relative, entry


def _unregistered_outputs(source: Path, group: str, selected: set[str], run_id: str, omissions):
    stack = [Path(group)]
    while stack:
        try:
            entries = list(_walk(source, stack.pop()))
        except FileNotFoundError:
            continue
        for path, info in entries:
            name = path.as_posix()
            if name in selected:
                continue
            if stat.S_ISDIR(info.st_mode) and any(item.startswith(name + "/") for item in selected):
                stack.append(path)
            else:
                omissions.append(
                    {
                        "run_id": run_id,
                        "path": name,
                        "reason": f"Unregistered {group} file or subtree",
                    }
                )


def _link_target(path: Path, target: str, included: set[str], workspace: Path) -> str:
    if not isinstance(target, str) or not target or "\\" in target or "\x00" in target:
        raise ValueError("Invalid symlink target")
    if PurePosixPath(target).is_absolute():
        raise ValueError("Absolute symlink targets are not portable")
    parts = list(path.parent.parts)
    # Every link is confined to this run's workspace, never another run or group.
    boundary = workspace.parts
    if not path.is_relative_to(workspace) or path == workspace:
        raise ValueError("Only workspace symlinks are portable")
    for part in PurePosixPath(target).parts:
        if part == "..":
            if len(parts) <= len(boundary):
                raise ValueError("Symlink target escapes its workspace")
            parts.pop()
        elif part != ".":
            parts.append(part)
            # A symlink followed by '..' is resolved physically, not lexically.
            # Every traversed prefix must be an included nonsymlink entry.
            if "/".join(parts) not in included:
                raise ValueError("Symlink target traverses an omitted or symlink entry")
    result = "/".join(parts)
    if tuple(parts[: len(boundary)]) != boundary or result not in included:
        raise ValueError("Symlink target is not included in the bundle")
    return result


def _workspace(
    source: Path, destination: Path, run_id: str, exclusions: list, bundle_prefix: Path
) -> None:
    workspace = source / "workspace"
    try:
        info = workspace.lstat()
    except FileNotFoundError:
        exclusions.append({"run_id": run_id, "path": "workspace", "reason": "Missing workspace"})
        (destination / "workspace").mkdir()
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Workspace must be a real directory")
    (destination / "workspace").mkdir()
    stack, links = [Path("workspace")], []
    included = {(bundle_prefix / "workspace").as_posix()}
    while stack:
        for relative, info in _walk(source, stack.pop()):
            reason = None
            inspected_hash = None
            if _private_name(relative.name):
                reason = "Private/credential or operating-system metadata filename"
            elif stat.S_ISDIR(info.st_mode) and relative.name.lower() in EXCLUDED_DIRS:
                reason = "Dependency install, cache, VCS, or machine-local tool state"
            elif stat.S_ISREG(info.st_mode):
                reason, inspected_hash = _player_state(source, relative)
            if reason:
                exclusions.append({"run_id": run_id, "path": relative.as_posix(), "reason": reason})
                continue
            target = destination / relative
            bundle_path = (bundle_prefix / relative).as_posix()
            if stat.S_ISDIR(info.st_mode):
                target.mkdir()
                included.add(bundle_path)
                stack.append(relative)
            elif stat.S_ISREG(info.st_mode):
                copied = archive_file(source, relative, target)
                if inspected_hash is not None and copied["sha256"] != inspected_hash:
                    raise ValueError(
                        "Character state changed after privacy inspection; retry export"
                    )
                included.add(bundle_path)
            elif stat.S_ISLNK(info.st_mode):
                with _parent(source, relative) as (parent, name):
                    links.append((relative, os.readlink(name, dir_fd=parent)))
            else:
                exclusions.append(
                    {
                        "run_id": run_id,
                        "path": relative.as_posix(),
                        "reason": "Nonregular filesystem entry",
                    }
                )
    for relative, target in links:
        try:
            _link_target(bundle_prefix / relative, target, included, bundle_prefix / "workspace")
        except ValueError as error:
            exclusions.append({"run_id": run_id, "path": relative.as_posix(), "reason": str(error)})
        else:
            (destination / relative).symlink_to(target)


def promote(source: Path, destination: Path) -> None:
    """Atomically rename a directory only if the destination does not exist."""
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = library.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        arguments = (os.fsencode(source), os.fsencode(destination), 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(library, "renameat2"):
        rename = library.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        arguments = (-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    else:
        raise ValueError("Atomic no-overwrite hydration requires macOS or Linux rename support")
    rename.restype = ctypes.c_int
    if rename(*arguments):
        code = ctypes.get_errno()
        if code in {errno.EEXIST, errno.ENOTEMPTY}:
            raise FileExistsError(code, "Destination already exists", str(destination))
        raise OSError(code, os.strerror(code), str(destination))


def _inventory(
    root: Path,
    declared_directories: set[str] | None = None,
    run_roots: dict[str, Path] | None = None,
) -> tuple[list, list]:
    if run_roots is None:
        run_roots = bundle_run_roots(_json(root, Path("manifest.json")))
    files, directories, links, stack = [], [], [], [Path()]
    while stack:
        for path, info in _walk(root, stack.pop()):
            name = path.as_posix()
            if name == "manifest.json":
                continue
            _relative(name)
            if path.name == ".DS_Store":
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Finder metadata must be an ordinary regular file")
                continue
            if path.parts[0] != "runs" and not (
                name == "redactions.json" and stat.S_ISREG(info.st_mode)
            ):
                raise ValueError(f"Unexpected bundle path: {name}")
            if stat.S_ISDIR(info.st_mode):
                directories.append({"path": name, "mode": 0o755})
                stack.append(path)
            elif stat.S_ISREG(info.st_mode):
                files.append(archive_file(root, path))
            elif stat.S_ISLNK(info.st_mode):
                with _parent(root, path) as (parent, basename):
                    target = os.readlink(basename, dir_fd=parent)
                encoded = target.encode("utf-8")
                links.append(
                    {
                        "path": name,
                        "kind": "symlink",
                        "target": target,
                        "size": len(encoded),
                        "sha256": hashlib.sha256(encoded).hexdigest(),
                        "mode": 0o777,
                    }
                )
            else:
                raise ValueError(f"Nonregular bundle entry: {name}")
    # Git does not store empty directories. Declared missing directories remain
    # valid symlink targets and are recreated only by verified hydration.
    included = {entry["path"] for entry in files + directories} | (declared_directories or set())
    included -= {entry["path"] for entry in links}
    for entry in links:
        path = Path(entry["path"])
        owner = _owning_root(path, run_roots)
        if owner is None:
            raise ValueError("Symlink does not belong to a declared run")
        _link_target(path, entry["target"], included, owner / "workspace")
    return sorted(files + links, key=lambda entry: entry["path"]), sorted(
        directories, key=lambda entry: entry["path"]
    )


_HEX64 = re.compile(r"[0-9a-f]{64}")


def _check_relative_posix(value: object) -> str:
    """Validate normalized relative POSIX path without allocating Path objects per entry."""
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or "\x00" in value
        or value[0] == "/"
        or value[-1] == "/"
        or "//" in value
    ):
        if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
            raise ValueError("Bundle paths must be nonempty POSIX relative paths")
        if value[0] == "/":
            raise ValueError("Bundle path traversal is forbidden")
        raise ValueError("Bundle paths must be normalized")
    parts = value.split("/")
    if "." in parts or ".." in parts:
        raise ValueError("Bundle path traversal is forbidden")
    return value


def _validate_schema_roots(manifest: dict) -> dict[str, Path]:
    roots = bundle_run_roots(manifest)
    if any(
        not isinstance(manifest.get(key), list)
        for key in ("runs", "files", "directories", "exclusions")
    ):
        raise ValueError("Malformed results manifest collections")
    seen, links = set(), set()
    root_prefixes = {root.as_posix() for root in roots.values()}
    root_depths = sorted({len(root.parts) for root in roots.values()})
    root_ancestors = {
        parent.as_posix()
        for root in roots.values()
        for parent in (root, *root.parents)
        if parent.parts
    }
    hex_match = _HEX64.fullmatch
    for group in ("directories", "files"):
        is_dir = group == "directories"
        for entry in manifest[group]:
            if not isinstance(entry, dict):
                raise ValueError("Malformed results path descriptor")
            name = _check_relative_posix(entry.get("path"))
            if name == ".DS_Store" or name.endswith("/.DS_Store"):
                raise ValueError("Finder metadata must not be listed in the portable manifest")
            if name in seen:
                raise ValueError("Duplicate bundle path")
            seen.add(name)
            report = not is_dir and name == "redactions.json"
            parts = name.split("/")
            owner = None
            n_parts = len(parts)
            for depth in root_depths:
                if n_parts >= depth:
                    candidate = "/".join(parts[:depth])
                    if candidate in root_prefixes:
                        owner = candidate
                        break
            ancestor = is_dir and (name == "runs" or name in root_ancestors)
            if not report and not ancestor and owner is None:
                raise ValueError("Bundle path does not belong to a declared run")
            if is_dir:
                if entry.get("mode") != 0o755:
                    raise ValueError("Invalid bundle directory mode")
                continue
            kind = entry.get("kind")
            if (not report and name == owner) or kind not in {"file", "symlink"}:
                raise ValueError("Invalid bundle file kind/path")
            if report and kind != "file":
                raise ValueError("Redaction report must be a regular file")
            size = entry.get("size")
            if type(size) is not int or size < 0:
                raise ValueError("Invalid bundle file size")
            digest = entry.get("sha256")
            if not isinstance(digest, str) or hex_match(digest) is None:
                raise ValueError("Invalid bundle SHA-256")
            if kind == "symlink":
                links.add(name)
                if entry.get("mode") != 0o777 or not isinstance(entry.get("target"), str):
                    raise ValueError("Invalid bundle symlink descriptor")
            elif entry.get("mode") not in {0o644, 0o755}:
                raise ValueError("Invalid bundle file mode")
    if links:
        for name in seen:
            idx = name.rfind("/")
            while idx != -1:
                if name[:idx] in links:
                    raise ValueError("Bundle paths cannot traverse symlink directories")
                idx = name.rfind("/", 0, idx)
    regular_files = {entry["path"] for entry in manifest["files"] if entry.get("kind") == "file"}
    for prefix in root_prefixes:
        if f"{prefix}/run.json" not in regular_files:
            raise ValueError("Every bundled run requires run.json")
    return roots


def _validate_schema(manifest: dict) -> set[str]:
    return set(_validate_schema_roots(manifest))


def _validate_records(
    root: Path, manifest: dict, store=None, *, check_asset_hashes: bool = True
) -> dict[str, dict]:
    files = {entry["path"]: entry for entry in manifest["files"]}
    records = {}
    roots = bundle_run_roots(manifest)
    for descriptor in manifest["runs"]:
        run_id = descriptor["id"]
        prefix = roots[run_id]
        run = _json(root, prefix / "run.json", files[(prefix / "run.json").as_posix()])
        if run.get("id") != run_id or run.get("status") != descriptor["status"]:
            raise ValueError("Run metadata does not match its manifest descriptor")
        for field in ("case_id", "harness", "model"):
            if field in descriptor and descriptor[field] != run.get(field):
                raise ValueError("Run metadata does not match its manifest descriptor")
        reason = _snapshot_policy_reason(run)
        if reason:
            raise ValueError(reason)
        if run.get("portability") is not None and not isinstance(run["portability"], dict):
            raise ValueError("Run portability metadata must be an object")
        if store is not None and not _images_only(run):
            reason = policy_reason(store, run)
            if reason:
                raise ValueError(reason)
        _case_file_policy(root / prefix, run, files.get((prefix / "case.md").as_posix()))
        if run.get("app") or run.get("process"):
            raise ValueError("Portable records must not retain live process/app ownership")
        for group in ("artifacts", "evidence"):
            for relative, entry in reference_paths(run, group):
                record = files.get((prefix / relative).as_posix())
                if not record or record["kind"] != "file":
                    raise ValueError("Registered artifact/evidence is absent from the bundle")
                if (
                    check_asset_hashes
                    and entry.get("sha256")
                    and entry["sha256"] != record["sha256"]
                ):
                    raise ValueError("Registered artifact/evidence SHA-256 differs from its bytes")
        if _images_only(run):
            allowed = {(prefix / "run.json").as_posix()}
            for group in ("artifacts", "evidence"):
                for relative, entry in reference_paths(run, group):
                    path = prefix / relative
                    if entry.get("mime") != "image/png" or path.suffix.lower() != ".png":
                        raise ValueError(
                            "Image-only bundles can contain only registered PNG images"
                        )
                    with _parent(root, path) as (parent, name):
                        descriptor_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
                    with os.fdopen(descriptor_fd, "rb") as handle:
                        if handle.read(8) != b"\x89PNG\r\n\x1a\n":
                            raise ValueError("Image-only bundle contains an invalid PNG")
                    allowed.add(path.as_posix())
            if any(
                _below(entry, prefix) and entry["path"] not in allowed
                for entry in manifest["files"]
            ):
                raise ValueError("Image-only bundle contains a non-image payload")
        records[run_id] = run
    return records


def _verified_bundle(root: Path, store=None) -> tuple[dict, list, list, dict]:
    """Read-only verification shared by hydration and layout organization."""
    manifest = _json(root, Path("manifest.json"))
    _validate_schema(manifest)
    declared = {entry["path"]: entry for entry in manifest["directories"]}
    files, actual_directories = _inventory(root, set(declared), bundle_run_roots(manifest))
    if files != sorted(manifest["files"], key=lambda entry: entry["path"]) or any(
        declared.get(entry["path"]) != entry for entry in actual_directories
    ):
        raise ValueError("Results bundle paths, sizes, modes or SHA-256 verification failed")
    directories = sorted(declared.values(), key=lambda entry: entry["path"])
    return manifest, files, directories, _validate_records(root, manifest, store)


def read_bundle_runs(source: Path) -> dict[str, dict]:
    """Published run records by ID, for comparison only: payload bytes are not verified."""
    root = _root(source)
    manifest = _json(root, Path("manifest.json"))
    roots = bundle_run_roots(manifest)
    if manifest["version"] != ARCHIVE_VERSION:
        return {run_id: _json(root, prefix / "run.json") for run_id, prefix in roots.items()}
    records = {}
    for run_id, prefix in roots.items():
        with _parent(root, _archive_path(prefix)) as (parent, name):
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            with os.fdopen(descriptor, "rb") as handle, zipfile.ZipFile(handle) as archive:
                member = archive.getinfo("run.json")
                if member.file_size > MAX_JSON_BYTES:
                    raise ValueError(f"Published run record is too large: {run_id}")
                records[run_id] = json.loads(archive.read(member))
        except (KeyError, zipfile.BadZipFile) as error:
            raise ValueError(f"Unreadable published run {run_id}: {error}") from error
    return records


def reseal_results(destination: Path) -> dict:
    """Refresh reviewed publication metadata and hashes; never edit source runs.

    Changed registered assets get updated publication hashes and retain their
    original hashes/sizes with ``redacted: true``. Native validation/capture
    history remains unchanged and describes the original bytes. This explicit
    review operation must never be used as a substitute for hydrate verification.
    """
    root = _root(destination)
    manifest = _json(root, Path("manifest.json"))
    previous_files = {entry["path"]: entry for entry in manifest.get("files", [])}
    declared_directories = {entry["path"]: entry for entry in manifest.get("directories", [])}
    manifest["files"], actual_directories = _inventory(root, set(declared_directories))
    declared_directories.update({entry["path"]: entry for entry in actual_directories})
    manifest["directories"] = sorted(declared_directories.values(), key=lambda entry: entry["path"])
    _validate_schema(manifest)
    records = _validate_records(root, manifest, check_asset_hashes=False)
    files = {entry["path"]: entry for entry in manifest["files"]}
    roots = bundle_run_roots(manifest)
    for descriptor in manifest["runs"]:
        prefix = roots[descriptor["id"]]
        run = records[descriptor["id"]]
        changed = False
        for group in ("artifacts", "evidence"):
            for relative, asset in reference_paths(run, group):
                entry = files.get((prefix / relative).as_posix())
                if not entry or entry["kind"] != "file":
                    raise ValueError("Registered artifact/evidence is absent from the bundle")
                previous = previous_files.get((prefix / relative).as_posix(), {})
                prior_hash = asset.get("sha256") or previous.get("sha256")
                if prior_hash and prior_hash != entry["sha256"]:
                    asset.setdefault("original_sha256", prior_hash)
                    asset.setdefault("original_size", asset.get("size", previous.get("size")))
                    asset.update(
                        sha256=entry["sha256"],
                        size=entry["size"],
                        redacted=True,
                        redaction_note="Published bytes were redacted; original capture/validation history is unchanged.",
                    )
                    changed = True
        if changed:
            _replace_json(root / prefix / "run.json", run)
    # Updating publication hashes changes run.json itself, so seal it last.
    manifest["files"], _ = _inventory(root, set(declared_directories))
    manifest["sealed_at"] = utc_now_z()
    _validate_schema(manifest)
    _validate_records(root, manifest)
    _replace_json(root / "manifest.json", manifest)
    return manifest


def annotate_export_policy(bundle: Path, store) -> dict:
    """Annotate reviewed legacy bundle copies after other writers have stopped.

    Source history and historical case snapshots remain unchanged. The current
    case must match every original task/input/safety/launch field. Call
    ``reseal_results(bundle)`` afterwards to refresh changed run.json hashes.
    """
    root = _root(bundle)
    manifest = _json(root, Path("manifest.json"))
    _validate_schema(manifest)
    roots = bundle_run_roots(manifest)
    changes, unchanged = [], []
    for descriptor in manifest["runs"]:
        relative = roots[descriptor["id"]] / "run.json"
        run = _json(root, relative)
        if run.get("id") != descriptor["id"] or run.get("status") != descriptor["status"]:
            raise ValueError("Run metadata does not match its manifest descriptor")
        _case_file_policy(root / relative.parent, run)
        reason = policy_reason(store, run)
        if reason:
            raise ValueError(reason)
        if _snapshot_policy_reason(run) is None:
            unchanged.append(run["id"])
            continue
        annotation = _matching_current_policy(run, store.case(run["case_id"]))
        if annotation is None:
            raise ValueError("Current case changed during export policy review")
        run.setdefault("portability", {})["export_policy"] = annotation
        changes.append((relative, run))
    # Validate every decision before updating any reviewed-copy metadata.
    for relative, run in changes:
        _replace_json(root / relative, run)
    return {"annotated": [run["id"] for _, run in changes], "unchanged": unchanged}


def export_images(store, destination: Path, *, run_ids: list[str]) -> dict:
    """Export explicitly selected runs as PNG galleries, without reading their workspaces."""
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Results destination already exists")
    if destination.resolve().is_relative_to(Path(store.runs_dir).resolve()):
        raise ValueError("Results destination cannot be inside the source run archive")
    runs = [store.run(valid_id(run_id)) for run_id in dict.fromkeys(run_ids)]
    if any(run.get("status") not in TERMINAL_STATUSES for run in runs):
        raise ValueError("Image export requires finished runs")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".hardcase-images-", dir=destination.parent))
    manifest = {
        "format": FORMAT,
        "version": VERSION,
        "created_at": utc_now_z(),
        "runs": [],
        "files": [],
        "directories": [],
        "exclusions": [],
        "notes": [
            "Reviewed image-only export. Workspaces, transcripts, prompts, and data are omitted."
        ],
    }
    try:
        (staging / "runs").mkdir()
        for run in runs:
            source = _root(store.run_dir(run["id"]))
            prefix = _grouped_path(run)
            target = staging / prefix
            record = {
                key: copy.deepcopy(value)
                for key, value in run.items()
                if key in IMAGE_RECORD_FIELDS
            }
            record.update(artifacts=[], evidence=[], app=None, process=None, workspace="workspace")
            record["portability"] = {
                "version": PORTABILITY_VERSION,
                "images_only": True,
                "local_ownership_cleared": True,
            }
            target.mkdir(parents=True)
            for group in ("artifacts", "evidence"):
                (target / group).mkdir()
                for relative, entry in reference_paths(run, group):
                    if entry.get("mime") != "image/png" or relative.suffix.lower() != ".png":
                        continue
                    copied = archive_file(source, relative, target / relative)
                    if entry.get("sha256") != copied["sha256"]:
                        raise ValueError("Source image changed after its recorded capture")
                    record[group].append(
                        {
                            key: copy.deepcopy(entry[key])
                            for key in (
                                "id",
                                "path",
                                "name",
                                "kind",
                                "mime",
                                "size",
                                "sha256",
                                "created_at",
                            )
                            if key in entry
                        }
                    )
            write_json(target / "run.json", record)
            manifest["runs"].append(
                {
                    **{
                        key: record.get(key)
                        for key in ("id", "case_id", "status", "harness", "model")
                    },
                    "path": prefix.as_posix(),
                }
            )
        write_json(staging / "manifest.json", manifest)
        manifest = reseal_results(staging)
        promote(staging, destination)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def export_results(store, destination: Path, *, run_ids=None) -> dict:
    """Export terminal, non-internal runs into a new bundle; never mutate the store."""
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Results destination already exists")
    if destination.resolve().is_relative_to(Path(store.runs_dir).resolve()):
        raise ValueError("Results destination cannot be inside the source run archive")
    if isinstance(run_ids, (str, bytes)):
        raise ValueError("run_ids must be a collection of run IDs")
    requested = None if run_ids is None else {valid_id(value) for value in run_ids}
    runs = store.runs()
    if requested is not None and requested - {run["id"] for run in runs}:
        raise ValueError("Requested run ID is absent from the source store")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".hardcase-export-", dir=destination.parent))
    manifest = {
        "format": FORMAT,
        "version": VERSION,
        "created_at": utc_now_z(),
        "runs": [],
        "files": [],
        "directories": [],
        "exclusions": [],
        "notes": [
            "Export copies generated bytes exactly; reviewed redactions may create publication derivatives.",
            "run.json drops machine-local process ownership while retaining native history.",
            "Dependency installs, model/data caches and native tool state are excluded, not regenerated.",
            "Publication requires a separate privacy review; this exporter is not a secret scanner.",
            "Portable modes retain executability; hydration never installs or executes projects.",
        ],
    }
    try:
        (staging / "runs").mkdir()
        for run in runs:
            run_id = valid_id(run["id"])
            if requested is not None and run_id not in requested:
                continue
            reason = policy_reason(store, run)
            if reason:
                manifest["exclusions"].append({"run_id": run_id, "reason": reason})
                continue
            source = _root(store.run_dir(run_id))
            before = archive_file(source, Path("run.json"))
            run = _json(source, Path("run.json"))
            if run.get("id") != run_id:
                raise ValueError("Source run identity changed during export")
            reason = policy_reason(store, run)
            if reason:
                manifest["exclusions"].append({"run_id": run_id, "reason": reason})
                continue
            _case_file_policy(source, run)
            bundle_prefix = _grouped_path(run)
            descriptor = {
                key: run.get(key) for key in ("id", "case_id", "status", "harness", "model")
            }
            descriptor["path"] = bundle_prefix.as_posix()
            bundle_run_roots({**manifest, "runs": [*manifest["runs"], descriptor]})
            target = staging / bundle_prefix
            target.mkdir(parents=True)
            portable = portable_run(run)
            if _snapshot_policy_reason(portable) is not None:
                annotation = _matching_current_policy(run, store.case(run["case_id"]))
                if annotation is None:
                    raise ValueError("Current case changed during export policy review")
                portable["portability"]["export_policy"] = annotation
            write_json(target / "run.json", portable)
            for name in SIDECARS:
                path = source / name
                if path.exists() or path.is_symlink():
                    archive_file(source, Path(name), target / name)
            for group in ("artifacts", "evidence"):
                (target / group).mkdir()
                selected = set()
                for relative, entry in reference_paths(run, group):
                    selected.add(relative.as_posix())
                    copied = archive_file(source, relative, target / relative)
                    if entry.get("sha256") and entry["sha256"] != copied["sha256"]:
                        raise ValueError(f"Source {group} changed after its recorded capture")
                _unregistered_outputs(source, group, selected, run_id, manifest["exclusions"])
            _workspace(source, target, run_id, manifest["exclusions"], bundle_prefix)
            for item in source.iterdir():
                if item.name not in SIDECARS | {"run.json", "workspace", "artifacts", "evidence"}:
                    manifest["exclusions"].append(
                        {
                            "run_id": run_id,
                            "path": item.name,
                            "reason": "Machine-local or unselected run sidecar",
                        }
                    )
            if archive_file(source, Path("run.json")) != before:
                raise ValueError("Source run metadata changed during export; retry its snapshot")
            manifest["runs"].append(descriptor)
        write_json(staging / "manifest.json", manifest)
        manifest = reseal_results(staging)
        promote(staging, destination)
        return manifest
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def hydrate_results(store, source: Path) -> dict:
    """Verify every payload before writes, then atomically add only absent runs."""
    root = _root(source)
    if _json(root, Path("manifest.json")).get("version") == ARCHIVE_VERSION:
        with _unpacked(root, store) as (_, _, tree):
            return hydrate_results(store, tree)
    manifest, files, directories, records = _verified_bundle(root, store)
    roots = bundle_run_roots(manifest)
    # Everything above is read-only, including validation of already-present IDs.
    runs_dir = Path(store.runs_dir)
    local_records = {}
    for run_id, run in records.items():
        local = portable_run(run, runs_dir / run_id / "workspace")
        local["portability"]["hydrated_at"] = utc_now_z()
        json.dumps(local, ensure_ascii=False, allow_nan=False)
        local_records[run_id] = local
    runs_dir.mkdir(parents=True, exist_ok=True)
    runs_dir = _root(runs_dir)
    summary = {"imported": [], "skipped_existing": [], "verified_runs": len(records)}
    for run_id in records:
        destination = runs_dir / run_id
        if destination.exists() or destination.is_symlink():
            summary["skipped_existing"].append(run_id)
            continue
        staging = Path(tempfile.mkdtemp(prefix=".hardcase-hydrate-", dir=runs_dir.parent))
        prefix = roots[run_id].as_posix() + "/"
        try:
            for entry in directories:
                if entry["path"].startswith(prefix):
                    (staging / entry["path"].removeprefix(prefix)).mkdir(
                        parents=True, exist_ok=True
                    )
            links = []
            for entry in files:
                if not entry["path"].startswith(prefix):
                    continue
                relative = Path(entry["path"].removeprefix(prefix))
                if entry["kind"] == "symlink":
                    links.append((relative, entry["target"]))
                else:
                    observed = archive_file(root, Path(entry["path"]), staging / relative)
                    if observed != entry:
                        raise ValueError("Bundle changed between verification and hydration")
            for relative, target in links:
                (staging / relative).symlink_to(target)
            (staging / "run.json").unlink()
            write_json(staging / "run.json", local_records[run_id])
            try:
                promote(staging, destination)
            except FileExistsError:
                summary["skipped_existing"].append(run_id)
            else:
                summary["imported"].append(run_id)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    return summary


def _remap_bundle_path(value: str, mapping: list[dict]) -> str:
    for item in mapping:
        old, new = item["from"], item["to"]
        if value == old or value.startswith(old + "/"):
            return new + value[len(old) :]
    return value


def _rewrite_path_refs(value, mapping: list[dict]):
    """Rewrite structured path fields only, never arbitrary native/event text."""
    if isinstance(value, list):
        return [_rewrite_path_refs(item, mapping) for item in value]
    if isinstance(value, dict):
        return {
            key: _remap_bundle_path(item, mapping)
            if key == "path" and isinstance(item, str)
            else _rewrite_path_refs(item, mapping)
            for key, item in value.items()
        }
    return value


@locked_publication
def organize_results(store, source: Path, *, dry_run: bool = False) -> dict:
    """Group a verified shareable bundle, retaining the complete original backup.

    Both staging and the original backup live in an ignored, unique directory
    below ``store.data/migrations``. That directory and the source must share a
    filesystem for the two no-overwrite renames. Runtime runs are never moved.
    Regular unmanifested Finder metadata is kept in the original backup only.
    """
    root = checked_source(store, source)
    before = archive_file(root, Path("manifest.json"))
    if _json(root, Path("manifest.json")).get("version") == ARCHIVE_VERSION:
        with _unpacked(root, store) as (manifest, records, _):
            roots = bundle_run_roots(manifest)
        return {
            "status": "already_grouped",
            "from_version": ARCHIVE_VERSION,
            "to_version": ARCHIVE_VERSION,
            "runs": len(records),
            "mapping": [
                {"id": run_id, "from": path.as_posix(), "to": path.as_posix()}
                for run_id, path in roots.items()
            ],
            "backup": None,
        }
    manifest, files, directories, records = _verified_bundle(root, store)
    if archive_file(root, Path("manifest.json")) != before:
        raise ValueError("Source manifest changed during verification")
    old_roots = bundle_run_roots(manifest)
    mapping = [
        {"id": run_id, "from": old_roots[run_id].as_posix(), "to": _grouped_path(run).as_posix()}
        for run_id, run in records.items()
    ]
    summary = {
        "status": "already_grouped" if manifest["version"] == VERSION else "planned",
        "from_version": manifest["version"],
        "to_version": VERSION,
        "runs": len(records),
        "mapping": mapping,
        "backup": None,
    }
    if manifest["version"] == VERSION:
        return summary

    grouped = _rewrite_path_refs(copy.deepcopy(manifest), mapping)
    grouped["version"] = VERSION
    for descriptor in grouped["runs"]:
        run = records[descriptor["id"]]
        descriptor.update(model=run["model"], path=_grouped_path(run).as_posix())
    bundle_run_roots(grouped)  # Detect slug/case collisions before any filesystem writes.
    if dry_run:
        return summary

    holder = _migration_holder(store, root, "results-layout-")
    staging, backup = holder / "staged", holder / "original"
    staging.mkdir()
    try:
        paths = {Path(_remap_bundle_path(entry["path"], mapping)) for entry in directories}
        for path in list(paths):
            paths.update(parent for parent in path.parents if parent.parts)
        for path in sorted(paths, key=lambda item: (len(item.parts), item.as_posix())):
            (staging / path).mkdir(parents=True, exist_ok=True)
        links = []
        for entry in files:
            relative = Path(entry["path"])
            target = staging / _remap_bundle_path(entry["path"], mapping)
            if entry["kind"] == "symlink":
                links.append((target, entry["target"]))
            elif archive_file(root, relative, target) != entry:
                raise ValueError("Bundle changed between verification and layout copy")
        for target, link in links:
            target.symlink_to(link)
        if (staging / "redactions.json").is_file():
            report = _json(staging, Path("redactions.json"))
            rewritten = _rewrite_path_refs(report, mapping)
            if rewritten != report:
                _replace_json(staging / "redactions.json", rewritten)
        grouped["organized_at"] = utc_now_z()
        grouped["files"], grouped["directories"] = _inventory(
            staging, run_roots=bundle_run_roots(grouped)
        )
        write_json(staging / "manifest.json", grouped)
        _verified_bundle(staging, store)
        # Verify the live source again before moving it, not just our copy.
        _verified_bundle(root, store)
        if archive_file(root, Path("manifest.json")) != before:
            raise ValueError("Source manifest changed during organization")
        _replace_with_backup(root, staging, backup)
        summary.update(
            status="organized",
            backup=str(backup),
            maintenance=completed_migration(store, holder, root),
        )
        return summary
    finally:
        if staging.exists():
            shutil.rmtree(staging)
        if not backup.exists():
            holder.rmdir()


def checked_source(store, source: Path) -> Path:
    root = _root(source)
    data = Path(store.data).resolve()
    live = Path(store.runs_dir).resolve()
    if root.is_relative_to(live) or live.is_relative_to(root):
        raise ValueError("Cannot organize a path overlapping the live runtime run archive")
    if root.is_relative_to(data) or data.is_relative_to(root):
        raise ValueError("Shareable results must not overlap the runtime state directory")
    return root


def _migration_holder(store, root: Path, prefix: str) -> Path:
    """A unique backup directory on the bundle's filesystem, for two no-overwrite renames."""
    if Path(store.data).is_symlink():
        raise ValueError("Runtime state base must not be replaced by a symlink")
    data = Path(store.data).resolve()
    data.mkdir(parents=True, exist_ok=True)
    migrations = data / "migrations"
    if migrations.is_symlink():
        raise ValueError("Migration directory must not be a symlink")
    migrations.mkdir(exist_ok=True)
    migrations = _root(migrations)
    if migrations.stat().st_dev != root.stat().st_dev:
        raise ValueError(
            "Results and migration backup must share a filesystem for atomic promotion"
        )
    return Path(tempfile.mkdtemp(prefix=prefix, dir=migrations))


def _replace_with_backup(root: Path, staged: Path, backup: Path) -> None:
    try:
        promote(root, backup)
        promote(staged, root)
    except BaseException as error:
        if backup.exists():
            try:
                promote(backup, root)
            except (OSError, ValueError):
                raise OSError(
                    f"Layout promotion failed; original retained at {backup}. "
                    "The current target was not overwritten."
                ) from error
        raise


def _archive_path(prefix: Path) -> Path:
    # Run IDs may contain dots, so the suffix is appended rather than substituted.
    return prefix.parent / f"{prefix.name}.zip"


def _below(entry: dict, prefix: Path) -> bool:
    # Manifest paths are normalized POSIX strings, so a string prefix is exact and far cheaper.
    return entry["path"].startswith(prefix.as_posix() + "/")


def _write_archive(root: Path, prefix: Path, directories: list, files: list, target: Path) -> None:
    """Write one run tree as a deterministic zip: sorted members, fixed times, POSIX modes."""
    members = sorted(
        [(entry, "directory") for entry in directories]
        + [(entry, entry["kind"]) for entry in files],
        key=lambda item: item[0]["path"],
    )
    with target.open("xb") as handle, zipfile.ZipFile(handle, "w", allowZip64=True) as archive:
        for entry, kind in members:
            name = Path(entry["path"]).relative_to(prefix).as_posix()
            if kind == "directory":
                info = zipfile.ZipInfo(name + "/", _ZIP_EPOCH)
                info.external_attr = (stat.S_IFDIR | 0o755) << 16 | 0x10
            elif kind == "symlink":
                info = zipfile.ZipInfo(name, _ZIP_EPOCH)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            else:
                info = zipfile.ZipInfo(name, _ZIP_EPOCH)
                info.external_attr = (stat.S_IFREG | entry["mode"]) << 16
                if Path(name).suffix.lower() not in _STORED_SUFFIXES:
                    info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            if kind != "file":
                archive.writestr(
                    info, entry["target"].encode("utf-8") if kind == "symlink" else b""
                )
                continue
            digest, size = hashlib.sha256(), 0
            with _parent(root, Path(entry["path"])) as (parent, basename):
                descriptor = os.open(
                    basename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
                )
            with (
                os.fdopen(descriptor, "rb") as source,
                archive.open(info, "w", force_zip64=entry["size"] >= zipfile.ZIP64_LIMIT) as output,
            ):
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    output.write(chunk)
            if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
                raise ValueError(f"File changed while packing: {entry['path']}")


def packed_manifest(root: Path) -> dict:
    manifest = _json(root, Path("manifest.json"))
    if manifest.get("version") != ARCHIVE_VERSION:
        raise ValueError("Not a packed results bundle")
    roots = _validate_schema_roots(manifest)
    archives = manifest.get("archives")
    if not isinstance(archives, list) or any(not isinstance(item, dict) for item in archives):
        raise ValueError("Malformed results archive list")
    by_run = {item.get("run_id"): item for item in archives}
    if len(by_run) != len(archives) or set(by_run) != set(roots):
        raise ValueError("Every bundled run needs exactly one archive")
    for run_id, prefix in roots.items():
        item = by_run[run_id]
        if (
            item.get("path") != _archive_path(prefix).as_posix()
            or type(item.get("size")) is not int
            or not _revision(item.get("sha256"))
        ):
            raise ValueError("Misdeclared run archive")
    return manifest


def _expect_packed_layout(root: Path, expected: set[str]) -> None:
    ancestors = {
        parent.as_posix()
        for name in expected
        for parent in PurePosixPath(name).parents
        if parent.parts
    }
    found, stack = set(), [Path()]
    while stack:
        for path, info in _walk(root, stack.pop()):
            name = path.as_posix()
            if path.name == ".DS_Store" and stat.S_ISREG(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode) and name in ancestors:
                stack.append(path)
            elif stat.S_ISREG(info.st_mode) and name in expected:
                found.add(name)
            else:
                raise ValueError(f"Unexpected packed bundle path: {name}")
    if found != expected:
        raise ValueError("Packed bundle lacks: " + ", ".join(sorted(expected - found)[:5]))


def extract_member(archive: zipfile.ZipFile, member, entry: dict, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest, size = hashlib.sha256(), 0
    with archive.open(member) as source, destination.open("xb") as output:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > entry["size"]:
                raise ValueError(f"Archive member is larger than declared: {entry['path']}")
            digest.update(chunk)
            output.write(chunk)
    if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
        raise ValueError(f"Archive member bytes differ from the manifest: {entry['path']}")
    destination.chmod(entry["mode"])


def extract_archive(
    root: Path, item: dict, prefix: Path, files: dict, directories: set, tree: Path
) -> None:
    """Extract only members the manifest declares, with their declared size, mode, and SHA-256."""
    with _parent(root, _relative(item["path"])) as (parent, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        digest = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size != item["size"]
            or digest.hexdigest() != item["sha256"]
        ):
            raise ValueError(f"Run archive differs from its manifest: {item['path']}")
        handle.seek(0)
        declared = {path for path in files if _below({"path": path}, prefix)}
        extracted, seen, links = set(), set(), []
        try:
            with zipfile.ZipFile(handle) as archive:
                for member in archive.infolist():
                    folder = member.filename.endswith("/")
                    path = (prefix / _relative(member.filename.removesuffix("/"))).as_posix()
                    # A case-insensitive filesystem would let one member overwrite another.
                    if path.casefold() in seen:
                        raise ValueError(f"Duplicate archive member: {path}")
                    seen.add(path.casefold())
                    if member.flag_bits & 0x1 or member.compress_type not in {
                        zipfile.ZIP_STORED,
                        zipfile.ZIP_DEFLATED,
                    }:
                        raise ValueError(f"Unsupported archive member encoding: {path}")
                    mode = member.external_attr >> 16
                    if folder:
                        if path not in directories or not stat.S_ISDIR(mode):
                            raise ValueError(f"Undeclared archive directory: {path}")
                        (tree / path).mkdir(parents=True, exist_ok=True)
                        continue
                    entry = files.get(path)
                    if entry is None or path not in declared or member.file_size != entry["size"]:
                        raise ValueError(f"Undeclared archive member: {path}")
                    if entry["kind"] == "symlink":
                        target = archive.read(member)
                        if (
                            not stat.S_ISLNK(mode)
                            or hashlib.sha256(target).hexdigest() != entry["sha256"]
                        ):
                            raise ValueError(f"Archive member is not the declared symlink: {path}")
                        links.append((path, target.decode("utf-8")))
                    elif not stat.S_ISREG(mode) or mode & 0o777 != entry["mode"]:
                        raise ValueError(f"Archive member mode differs from its manifest: {path}")
                    else:
                        extract_member(archive, member, entry, tree / path)
                    extracted.add(path)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError) as error:
            raise ValueError(f"Unreadable run archive {item['path']}: {error}") from error
    if extracted != declared:
        raise ValueError(f"Run archive lacks declared files: {item['path']}")
    # Links come last, so no member is ever written through one.
    for path, target in links:
        (tree / path).symlink_to(target)


@contextmanager
def _unpacked(source: Path, store=None):
    """Verify a packed bundle; yield its manifest, records, and a private version 2 tree copy."""
    root = _root(source)
    manifest = packed_manifest(root)
    roots = bundle_run_roots(manifest)
    files = {entry["path"]: entry for entry in manifest["files"]}
    expected = {"manifest.json", *(item["path"] for item in manifest["archives"])}
    if "redactions.json" in files:
        expected.add("redactions.json")
    _expect_packed_layout(root, expected)
    archives = {item["run_id"]: item for item in manifest["archives"]}
    directories = {entry["path"] for entry in manifest["directories"]}
    with tempfile.TemporaryDirectory(prefix="hardcase-unpacked-") as temporary:
        tree = Path(temporary) / "results"
        tree.mkdir()
        for run_id, prefix in roots.items():
            extract_archive(root, archives[run_id], prefix, files, directories, tree)
        if "redactions.json" in files and (
            archive_file(root, Path("redactions.json"), tree / "redactions.json")
            != files["redactions.json"]
        ):
            raise ValueError("Redaction report differs from its manifest")
        write_json(
            tree / "manifest.json",
            {
                **{
                    key: value
                    for key, value in manifest.items()
                    if key not in {"archives", "packed_at"}
                },
                "version": VERSION,
            },
        )
        _, _, _, records = _verified_bundle(tree, store)
        yield manifest, records, tree


def pack_results(store, source: Path, destination: Path) -> dict:
    """Pack a verified version 2 bundle into one deterministic zip per run at a new destination."""
    root = _root(source)
    manifest, files, directories, _ = _verified_bundle(root, store)
    if manifest["version"] != VERSION:
        raise ValueError("Only a grouped version 2 bundle can be packed; organize it first")
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Packed results destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".hardcase-pack-", dir=destination.parent))
    try:
        roots = bundle_run_roots(manifest)
        archives = []
        for descriptor in manifest["runs"]:
            prefix = roots[descriptor["id"]]
            relative = _archive_path(prefix)
            (staging / relative).parent.mkdir(parents=True, exist_ok=True)
            _write_archive(
                root,
                prefix,
                [entry for entry in directories if _below(entry, prefix)],
                [entry for entry in files if _below(entry, prefix)],
                staging / relative,
            )
            observed = archive_file(staging, relative)
            archives.append(
                {
                    "run_id": descriptor["id"],
                    "path": relative.as_posix(),
                    "size": observed["size"],
                    "sha256": observed["sha256"],
                }
            )
        report = next((entry for entry in files if entry["path"] == "redactions.json"), None)
        if report is not None and (
            archive_file(root, Path("redactions.json"), staging / "redactions.json") != report
        ):
            raise ValueError("Redaction report changed between verification and packing")
        packed = {
            **manifest,
            "version": ARCHIVE_VERSION,
            "archives": archives,
            "packed_at": utc_now_z(),
        }
        write_json(staging / "manifest.json", packed)
        with _unpacked(staging, store):
            pass
        promote(staging, destination)
        return packed
    finally:
        if staging.exists():
            shutil.rmtree(staging)


@locked_publication
def pack_results_in_place(store, source: Path) -> dict:
    """Replace a version 2 bundle with its packed form, keeping the original under migrations."""
    root = checked_source(store, source)
    if _json(root, Path("manifest.json")).get("version") == ARCHIVE_VERSION:
        return {"status": "already_packed", "backup": None}
    holder = _migration_holder(store, root, "results-pack-")
    packed, backup = holder / "packed", holder / "original"
    try:
        manifest = pack_results(store, root, packed)
        _replace_with_backup(root, packed, backup)
        return {
            "status": "packed",
            "runs": len(manifest["runs"]),
            "archives": len(manifest["archives"]),
            "backup": str(backup),
            "maintenance": completed_migration(store, holder, root),
        }
    finally:
        if packed.exists():
            shutil.rmtree(packed)
        if not backup.exists():
            holder.rmdir()


def unpack_results(store, source: Path, destination: Path) -> dict:
    """Write a verified version 2 tree of a packed bundle, for review."""
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Unpacked results destination already exists")
    with _unpacked(source, store) as (_, records, tree):
        shutil.copytree(tree, destination, symlinks=True)
    return {"destination": str(destination), "runs": len(records)}


def _merged_redactions(root: Path, existing: dict, additions: Path, added: dict) -> dict | None:
    def load(bundle: Path, manifest: dict) -> dict | None:
        entry = next(
            (item for item in manifest["files"] if item["path"] == "redactions.json"), None
        )
        return None if entry is None else _json(bundle, Path("redactions.json"), entry)

    previous, report = load(root, existing), load(additions, added)
    if report is None:
        return previous
    reviews = {
        "format": "hardcase-publication-reviews",
        "version": 1,
        "scope": "Preserved per-export redaction reports. No combined scanner-clean claim is implied.",
        "exports": [],
    }
    if previous is not None and previous.get("format") == reviews["format"]:
        reviews = previous
    elif previous is not None:
        reviews["exports"].append(
            {"run_ids": [run["id"] for run in existing["runs"]], "redaction_report": previous}
        )
    entry = {"run_ids": [run["id"] for run in added["runs"]], "redaction_report": report}
    return {**reviews, "reviewed_at": utc_now_z(), "exports": [*reviews["exports"], entry]}


@locked_publication
def merge_results(store, target: Path, additions: Path, *, replace: bool = False) -> dict:
    """Add a packed bundle's runs to the packed bundle at target, keeping a backup.

    Untouched archives keep their bytes, so Git LFS uploads only new or replaced runs. With
    ``replace``, an added run supersedes the published copy with the same ID.
    """
    root = checked_source(store, target)
    additions = _root(additions)
    existing, added = packed_manifest(root), packed_manifest(additions)
    incoming = {run["id"] for run in added["runs"]}
    overlap = {run["id"] for run in existing["runs"]} & incoming
    if overlap and not replace:
        raise ValueError("Runs are already published: " + ", ".join(sorted(overlap)[:5]))
    replaced = [path for run_id, path in bundle_run_roots(existing).items() if run_id in overlap]

    def kept(entry: dict) -> bool:
        return not any(Path(entry["path"]) == path or _below(entry, path) for path in replaced)

    existing = {
        **existing,
        "runs": [run for run in existing["runs"] if run["id"] not in overlap],
        "archives": [item for item in existing["archives"] if item["run_id"] not in overlap],
        "files": [entry for entry in existing["files"] if kept(entry)],
        "directories": [entry for entry in existing["directories"] if kept(entry)],
        "exclusions": [
            item for item in existing["exclusions"] if item.get("run_id") not in overlap
        ],
    }
    holder = _migration_holder(store, root, "results-merge-")
    staged, backup = holder / "staged", holder / "original"
    try:
        staged.mkdir()
        for bundle, manifest in ((root, existing), (additions, added)):
            for item in manifest["archives"]:
                relative = Path(item["path"])
                (staged / relative).parent.mkdir(parents=True, exist_ok=True)
                observed = archive_file(bundle, relative, staged / relative)
                if (observed["size"], observed["sha256"]) != (item["size"], item["sha256"]):
                    raise ValueError(f"Run archive changed during merge: {item['path']}")
        files = [
            entry
            for entry in existing["files"] + added["files"]
            if entry["path"] != "redactions.json"
        ]
        report = _merged_redactions(root, existing, additions, added)
        if report is not None:
            write_json(staged / "redactions.json", report)
            files.append(archive_file(staged, Path("redactions.json")))
        directories = {
            item["path"]: item for item in existing["directories"] + added["directories"]
        }
        exclusions = {
            json.dumps(item, sort_keys=True): item
            for item in existing["exclusions"] + added["exclusions"]
        }
        merged = {
            **existing,
            "runs": existing["runs"] + added["runs"],
            "files": sorted(files, key=lambda entry: entry["path"]),
            "directories": sorted(directories.values(), key=lambda entry: entry["path"]),
            "exclusions": list(exclusions.values()),
            "archives": existing["archives"] + added["archives"],
            "sealed_at": utc_now_z(),
            "packed_at": utc_now_z(),
        }
        write_json(staged / "manifest.json", merged)
        with _unpacked(staged, store):
            pass
        _replace_with_backup(root, staged, backup)
        return {
            "status": "merged",
            "added_runs": [run["id"] for run in added["runs"]],
            "runs": len(merged["runs"]),
            "backup": str(backup),
            "maintenance": completed_migration(store, holder, root),
        }
    finally:
        if staged.exists():
            shutil.rmtree(staged)
        if not backup.exists():
            holder.rmdir()


def iter_run_trees(source: Path):
    """Yield ``(run_id, tree)`` one verified run at a time, so a scan never extracts a whole bundle."""
    root = _root(source)
    manifest = packed_manifest(root)
    files = {entry["path"]: entry for entry in manifest["files"]}
    expected = {"manifest.json", *(item["path"] for item in manifest["archives"])}
    if "redactions.json" in files:
        expected.add("redactions.json")
    _expect_packed_layout(root, expected)
    archives = {item["run_id"]: item for item in manifest["archives"]}
    directories = {entry["path"] for entry in manifest["directories"]}
    for run_id, prefix in bundle_run_roots(manifest).items():
        with tempfile.TemporaryDirectory(prefix="hardcase-run-") as temporary:
            tree = Path(temporary)
            extract_archive(root, archives[run_id], prefix, files, directories, tree)
            yield run_id, tree
