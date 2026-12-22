"""Reclaim disk after an episode without discarding deliverables or sources.

A finished run keeps its case, prompt, transcripts, artifacts, evidence, and the
generated workspace source, manifests, and lockfiles. Scratch files, package
caches, and installed dependency trees are recreatable, so they are removed.
Symlinks are never followed: a symlinked cache directory loses only its link.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from .schema import ACTIVE_STATUSES, APP_BUSY_STATUSES, utc_now

# The execution contract tells agents to keep caches and scratch files in ./tmp.
# Small scripts there (generators, render and validation drivers) are kept so the
# output can be recreated; everything else under ./tmp is scratch.
SCRATCH_DIR = "tmp"
SCRATCH_STATE_DIRS = {"hardcase-opencode", "query-slots"}
# uv-managed interpreters contain stdlib scripts. Keeping those while removing
# the executable leaves a broken installation that uv still treats as installed.
MANAGED_PYTHON_DIRECTORY = re.compile(
    r"cpython-\d+\.\d+(?:\.\d+)?-(?:macos|linux|windows)-[A-Za-z0-9_.-]+"
)
KEPT_SCRIPT_SUFFIXES = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".mts",
    ".cts",
    ".tsx",
    ".jsx",
    ".sh",
    ".bash",
    ".zsh",
    ".rb",
    ".go",
    ".rs",
    ".lua",
    ".sql",
}
KEPT_SCRIPT_NAMES = {"package.json", "pyproject.toml", "requirements.txt", "Makefile"}
MAX_KEPT_SCRIPT_BYTES = 1024 * 1024
MAX_REPORTED_SCRIPTS = 100
ANY_DEPTH_DIRS = {
    "node_modules",
    ".venv",
    ".pnpm-store",
    ".npm",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".cache",
    ".parcel-cache",
    ".turbo",
    "uv-cache",
}
DEPENDENCY_DIRS = {"node_modules", ".venv", "venv"}
# Never descend: provenance checkouts and the internal-data query guard shim.
SKIPPED_DIRS = {".git", ".hardcase-tools"}
CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
MAX_REPORTED_PATHS = 200
MAX_REPORTED_ERRORS = 50
EPISODE_TMP_ROOT = Path("/tmp")
EPISODE_TMP_PREFIX = "hardcase-"


def _cache_tagged(path: Path) -> bool:
    """Honor the Cache Directory Tagging spec (Cargo target/, uv, pip)."""
    try:
        descriptor = os.open(path / "CACHEDIR.TAG", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        return os.read(descriptor, len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _prunable(path: Path) -> bool:
    name = path.name
    if name in ANY_DEPTH_DIRS:
        return True
    if path.is_symlink():
        return False
    if name == "venv" and (path / "pyvenv.cfg").is_file():
        return True
    return _cache_tagged(path)


def _targets(workspace: Path) -> list[Path]:
    targets = []
    for directory, dirs, _files in os.walk(workspace, followlinks=False):
        current = Path(directory)
        descend = []
        for name in sorted(dirs):
            path = current / name
            if current == workspace and name == SCRATCH_DIR:
                continue
            if _prunable(path):
                targets.append(path)
            elif name not in SKIPPED_DIRS:
                descend.append(name)
        dirs[:] = descend
    return targets


def _kept_script(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_size <= MAX_KEPT_SCRIPT_BYTES
        and (path.suffix.lower() in KEPT_SCRIPT_SUFFIXES or path.name in KEPT_SCRIPT_NAMES)
    )


def _scratch(workspace: Path) -> tuple[list[Path], list[Path], list[Path]]:
    """Split ./tmp into removable directories, removable files, and kept scripts."""
    root = workspace / SCRATCH_DIR
    if root.is_symlink():
        return [root], [], []
    if not root.is_dir():
        return [], [], []
    directories, files, kept = [], [], []
    for directory, dirs, names in os.walk(root, followlinks=False):
        current = Path(directory)
        descend = []
        for name in sorted(dirs):
            path = current / name
            if (
                name in SCRATCH_STATE_DIRS
                or MANAGED_PYTHON_DIRECTORY.fullmatch(name)
                or path.is_symlink()
                or _prunable(path)
            ):
                directories.append(path)
            else:
                descend.append(name)
        dirs[:] = descend
        for name in sorted(names):
            path = current / name
            (kept if _kept_script(path) else files).append(path)
    return directories, files, kept


def _remove_empty_directories(root: Path) -> None:
    if root.is_symlink() or not root.is_dir():
        return
    for directory, _dirs, _files in os.walk(root, topdown=False, followlinks=False):
        try:
            os.rmdir(directory)
        except OSError:
            continue


def disk_usage(path: Path, seen: set[tuple[int, int]]) -> int:
    """Allocated bytes, counting hard-linked inodes (pnpm stores) once."""

    def allocated(info: os.stat_result) -> int:
        if info.st_nlink > 1 and not stat.S_ISDIR(info.st_mode):
            key = (info.st_dev, info.st_ino)
            if key in seen:
                return 0
            seen.add(key)
        return getattr(info, "st_blocks", 0) * 512 or info.st_size

    try:
        root = path.lstat()
    except OSError:
        return 0
    total = allocated(root)
    if not stat.S_ISDIR(root.st_mode):
        return total
    for directory, dirs, files in os.walk(path, followlinks=False):
        for name in (*dirs, *files):
            try:
                total += allocated(os.lstat(os.path.join(directory, name)))
            except OSError:
                continue
    return total


def _make_parent_writable(function, path, _error) -> None:
    # Package managers leave read-only directories behind (Go modules, some wheels).
    parent = os.path.dirname(path)
    if parent and not os.path.islink(parent):
        os.chmod(parent, stat.S_IRWXU)
    function(path)


def _remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    elif sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_make_parent_writable)
    else:  # pragma: no cover - Python 3.11 compatibility
        shutil.rmtree(path, onerror=_make_parent_writable)


def clean_workspace(run_dir: Path, *, dry_run: bool = False) -> dict:
    """Remove scratch, caches, and dependency installs from one run workspace."""
    run_dir = Path(run_dir).resolve(strict=True)
    workspace = run_dir / "workspace"
    report = {
        "at": utc_now(),
        "dry_run": dry_run,
        "bytes_freed": 0,
        "paths": [],
        "paths_truncated": False,
        "dependency_dirs": [],
        "kept_scripts": [],
        "errors": [],
    }
    if workspace.is_symlink():
        raise ValueError("Run workspace must not be a symlink")
    if not workspace.is_dir():
        return report
    seen: set[tuple[int, int]] = set()
    removed = []

    def remove(path: Path) -> int | None:
        relative = path.relative_to(workspace).as_posix()
        size = disk_usage(path, seen)
        if not dry_run:
            try:
                _remove(path)
            except OSError as error:
                if len(report["errors"]) < MAX_REPORTED_ERRORS:
                    report["errors"].append({"path": relative, "error": str(error)[:500]})
                return None
        report["bytes_freed"] += size
        return size

    for path in _targets(workspace):
        size = remove(path)
        if size is not None:
            relative = path.relative_to(workspace).as_posix()
            removed.append({"path": relative, "bytes": size})
            if path.name in DEPENDENCY_DIRS:
                report["dependency_dirs"].append(relative)
    directories, files, kept = _scratch(workspace)
    for path in directories:
        size = remove(path)
        if size is not None:
            removed.append({"path": path.relative_to(workspace).as_posix(), "bytes": size})
    scratch = [size for size in map(remove, files) if size is not None]
    if scratch:
        removed.append({"path": SCRATCH_DIR, "bytes": sum(scratch), "files": len(scratch)})
    if not dry_run:
        _remove_empty_directories(workspace / SCRATCH_DIR)
    report["kept_scripts"] = [
        path.relative_to(workspace).as_posix() for path in kept[:MAX_REPORTED_SCRIPTS]
    ]
    removed.sort(key=lambda item: -item["bytes"])
    report["paths"] = removed[:MAX_REPORTED_PATHS]
    report["paths_truncated"] = len(removed) > MAX_REPORTED_PATHS
    return report


def episode_tmpdir(run_id: str) -> Path:
    """A short per-run TMPDIR. Deep paths would break Unix socket names."""
    suffix = run_id.rsplit("-", 1)[-1]
    if not re.fullmatch(r"[0-9a-f]{12}", suffix):
        suffix = hashlib.sha256(run_id.encode()).hexdigest()[:12]
    root = EPISODE_TMP_ROOT if EPISODE_TMP_ROOT.is_dir() else Path(tempfile.gettempdir())
    return root / f"{EPISODE_TMP_PREFIX}{suffix}"


def create_episode_tmpdir(run_id: str) -> Path:
    path = episode_tmpdir(run_id)
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f"Episode temp path is not a real directory: {path}")
    if path.exists():
        if path.lstat().st_uid != os.getuid():
            raise ValueError(f"Episode temp directory belongs to another user: {path}")
        _remove(path)
    path.mkdir(mode=0o700)
    return path


def remove_episode_tmpdir(path: Path, *, dry_run: bool = False) -> dict | None:
    path = Path(path)
    if not path.name.startswith(EPISODE_TMP_PREFIX) or path.is_symlink() or not path.is_dir():
        return None
    record = {"path": str(path), "bytes": disk_usage(path, set())}
    if not dry_run:
        try:
            _remove(path)
        except OSError as error:
            record["error"] = str(error)[:500]
    return record


def merge_cleanup(previous: dict | None, report: dict) -> dict:
    """Keep earlier dependency removals so Start app can still restore them."""
    if not isinstance(previous, dict):
        return report
    merged = dict(report)
    merged["bytes_freed"] = (previous.get("bytes_freed") or 0) + report["bytes_freed"]
    paths = [*(previous.get("paths") or []), *report["paths"]]
    merged["paths"] = paths[:MAX_REPORTED_PATHS]
    merged["paths_truncated"] = (
        bool(previous.get("paths_truncated"))
        or report["paths_truncated"]
        or len(paths) > MAX_REPORTED_PATHS
    )
    merged["dependency_dirs"] = list(
        dict.fromkeys([*(previous.get("dependency_dirs") or []), *report["dependency_dirs"]])
    )
    merged["kept_scripts"] = list(
        dict.fromkeys([*(previous.get("kept_scripts") or []), *report.get("kept_scripts", [])])
    )[:MAX_REPORTED_SCRIPTS]
    merged["errors"] = [*(previous.get("errors") or []), *report["errors"]][:MAX_REPORTED_ERRORS]
    return merged


def app_alive(app: dict) -> bool:
    """A persisted "running" app can be stale; only a verified owned process counts."""
    from .runtime import _owned_members  # runtime imports this module

    return bool(_owned_members(app))


def prune_runs(store, run_ids: list[str] | None = None, *, dry_run: bool = False) -> dict:
    """Apply episode cleanup to already finished runs, for example older archives."""
    runs = [store.run(run_id) for run_id in run_ids] if run_ids else store.runs()
    summary = {"dry_run": dry_run, "bytes_freed": 0, "runs": [], "skipped": []}
    for run in runs:
        run_id = run["id"]
        if run.get("status") in ACTIVE_STATUSES:
            summary["skipped"].append({"id": run_id, "reason": "run is still active"})
            continue
        app = run.get("app") or {}
        if app.get("status") in APP_BUSY_STATUSES and app_alive(app):
            summary["skipped"].append({"id": run_id, "reason": "app is running; stop it first"})
            continue
        report = clean_workspace(store.run_dir(run_id), dry_run=dry_run)
        tmp = remove_episode_tmpdir(episode_tmpdir(run_id), dry_run=dry_run)
        if tmp:
            report["episode_tmpdir"] = tmp
        freed = report["bytes_freed"] + (tmp or {}).get("bytes", 0)
        if not report["paths"] and not tmp and not report["errors"]:
            continue
        if not dry_run:
            store.update_run(
                run_id, workspace_cleanup=merge_cleanup(run.get("workspace_cleanup"), report)
            )
        summary["bytes_freed"] += freed
        summary["runs"].append(
            {
                "id": run_id,
                "case_id": run.get("case_id"),
                "bytes_freed": freed,
                "removed": [item["path"] for item in report["paths"][:10]],
                "errors": report["errors"],
            }
        )
    summary["runs"].sort(key=lambda item: -item["bytes_freed"])
    summary["gib_freed"] = round(summary["bytes_freed"] / 2**30, 2)
    return summary


def restore_plan(workspace: Path, cleanup: dict | None) -> list[dict]:
    """Package-manager commands that recreate dependency trees removed by cleanup."""
    if not isinstance(cleanup, dict):
        return []
    workspace = Path(workspace).resolve()
    plan: dict[tuple[str, tuple[str, ...]], dict] = {}
    for relative in cleanup.get("dependency_dirs") or []:
        if not isinstance(relative, str) or relative.startswith("/") or ".." in relative.split("/"):
            continue
        removed = workspace / relative
        if removed.exists() or removed.is_symlink():
            continue
        parent = removed.parent
        if not parent.resolve().is_relative_to(workspace) or not parent.is_dir():
            continue
        command = None
        if removed.name == "node_modules":
            directory = parent
            while True:
                if (directory / "pnpm-lock.yaml").is_file():
                    command = (directory, ("pnpm", "install", "--frozen-lockfile"))
                    break
                if (directory / "package-lock.json").is_file():
                    command = (directory, ("npm", "ci"))
                    break
                if directory == workspace:
                    break
                directory = directory.parent
            if command is None and (parent / "package.json").is_file():
                command = (parent, ("pnpm", "install"))
        elif (parent / "pyproject.toml").is_file():
            frozen = ("--frozen",) if (parent / "uv.lock").is_file() else ()
            command = (parent, ("uv", "sync", *frozen))
        if command is not None:
            key = (str(command[0]), command[1])
            plan.setdefault(key, {"cwd": str(command[0]), "argv": list(command[1])})
    return list(plan.values())
