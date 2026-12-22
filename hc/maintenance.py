"""Automatic housekeeping that preserves final outputs and unique history."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import stat
import threading
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path

from .cleanup import disk_usage

LOG = logging.getLogger("hardcase.maintenance")
INTERVAL_SECONDS = 3600


@contextmanager
def maintenance_lock(store, *, blocking: bool = True):
    store.data.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        store.data / "maintenance.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(descriptor)


def locked_publication(function):
    @wraps(function)
    def locked(store, *args, **kwargs):
        from .portable import checked_source

        checked_source(store, args[0] if args else kwargs.get("source", kwargs.get("target")))
        if kwargs.get("dry_run"):
            return function(store, *args, **kwargs)
        with maintenance_lock(store):
            return function(store, *args, **kwargs)

    return locked


def completed_migration(store, holder: Path, target: Path) -> dict:
    """Mark a successful promotion before considering older backups for cleanup."""
    from .store import atomic_write

    receipt = {"target": str(target), "completed_at": datetime.now(UTC).isoformat()}
    atomic_write(holder / "completed.json", json.dumps(receipt) + "\n")
    # Publication already holds the maintenance lock. A cleanup error must not undo it.
    try:
        return _prune_migrations(store, target)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        LOG.exception("Cannot clean previous publication backups")
        return {"errors": [str(error)]}


def _prune_migrations(store, target: Path, *, dry_run: bool = False) -> dict:
    """Keep the latest rollback and remove only verified duplicates of the live bundle.

    An older packed backup can hold archives that the live bundle no longer has: a replaced
    version of a run, or a removed run. Those archives move to the retention directory. The
    rest of the backup is a duplicate, and keeping all of it cost one bundle copy per backup.
    """
    from .portable import (
        ARCHIVE_VERSION,
        _expect_packed_layout,
        _root_owner,
        _verified_bundle,
        archive_file,
        bundle_run_roots,
        packed_manifest,
    )

    report = {"bytes_freed": 0, "removed": [], "kept": [], "errors": []}
    migrations = store.data / "migrations"
    if not migrations.exists():
        return report
    if migrations.is_symlink():
        raise ValueError("Migration directory must not be a symlink")
    candidates = []
    for holder in migrations.iterdir():
        if not holder.is_dir() or holder.is_symlink():
            continue
        receipt = holder / "completed.json"
        if not receipt.is_file() or receipt.is_symlink():
            report["kept"].append({"path": str(holder), "reason": "no successful promotion record"})
            continue
        try:
            record = json.loads(receipt.read_text())
            if record["target"] == str(target):
                candidates.append((record["completed_at"], holder))
        except (OSError, ValueError, KeyError, TypeError) as error:
            report["errors"].append({"path": str(holder), "error": str(error)})
    candidates.sort(reverse=True)
    if not candidates:
        return report
    report["kept"].append({"path": str(candidates[0][1]), "reason": "latest rollback backup"})
    if len(candidates) == 1:
        return report

    live = packed_manifest(target)
    live_roots = bundle_run_roots(live)
    live_files = {entry["path"]: entry for entry in live["files"]}
    live_directories = {entry["path"] for entry in live["directories"]}
    live_archives = {item["run_id"]: item for item in live["archives"]}
    manifest_before = archive_file(target, Path("manifest.json"))
    verified = set()

    for _, holder in candidates[1:]:
        backup = holder / "original"
        unique = {}
        try:
            if backup.is_symlink() or {path.name for path in holder.iterdir()} != {
                "original",
                "completed.json",
            }:
                raise ValueError("Backup contains unexpected staging or recovery files")
            version = json.loads((backup / "manifest.json").read_text())["version"]
            if version == ARCHIVE_VERSION:
                previous = packed_manifest(backup)
                expected = {"manifest.json", *(item["path"] for item in previous["archives"])}
                if any(item["path"] == "redactions.json" for item in previous["files"]):
                    expected.add("redactions.json")
                _expect_packed_layout(backup, expected)
                for item in previous["archives"]:
                    observed = archive_file(backup, Path(item["path"]))
                    if (observed["size"], observed["sha256"]) != (item["size"], item["sha256"]):
                        raise ValueError("Backup archive differs from its manifest")
                    retained = live_archives.get(item["run_id"])
                    if retained is None or (item["size"], item["sha256"]) != (
                        retained["size"],
                        retained["sha256"],
                    ):
                        unique[item["run_id"]] = item
            else:
                previous, _, _, _ = _verified_bundle(backup, store)
            old_roots = bundle_run_roots(previous)
            owner = _root_owner(old_roots)
            ids_by_root = {prefix: run_id for run_id, prefix in old_roots.items()}
            by_run = {run_id: [] for run_id in old_roots}
            for entry in previous["files"]:
                run_id = ids_by_root.get(owner(Path(entry["path"])))
                if run_id is not None:
                    by_run[run_id].append(entry)
            for entry in previous["directories"]:
                path = Path(entry["path"])
                run_id = ids_by_root.get(owner(path))
                if run_id is not None and run_id in live_roots and run_id not in unique:
                    retained = live_roots[run_id] / path.relative_to(old_roots[run_id])
                    if retained.as_posix() not in live_directories:
                        raise ValueError("Backup contains unique run directories")
            for run_id, prefix in old_roots.items():
                if run_id in unique:
                    continue
                if run_id not in live_roots:
                    raise ValueError("Backup contains a run absent from the current bundle")
                for entry in by_run[run_id]:
                    path = Path(entry["path"])
                    retained = live_files.get(
                        (live_roots[run_id] / path.relative_to(prefix)).as_posix()
                    )
                    if retained is None or {k: v for k, v in entry.items() if k != "path"} != {
                        k: v for k, v in retained.items() if k != "path"
                    }:
                        raise ValueError("Backup contains unique run files or metadata")
                if run_id not in verified:
                    item = live_archives[run_id]
                    observed = archive_file(target, Path(item["path"]))
                    if (observed["size"], observed["sha256"]) != (item["size"], item["sha256"]):
                        raise ValueError("Retained archive differs from its manifest")
                    verified.add(run_id)
            if archive_file(target, Path("manifest.json")) != manifest_before:
                raise ValueError("Published manifest changed during maintenance")
            size = disk_usage(holder, set())
            if not dry_run:
                _retain_metadata(store, holder, backup)
            size -= _retain_archives(store, backup, list(unique.values()), dry_run=dry_run)
            if not dry_run:
                shutil.rmtree(holder)
            report["removed"].append(str(holder))
            report["bytes_freed"] += size
            if unique:
                report["retained_archives"] = report.get("retained_archives", 0) + len(unique)
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
            report["kept"].append({"path": str(holder), "reason": str(error)})
    return report


def _retention_directory(store, *names: str, create: bool) -> Path:
    destination = store.data / "retention" / "migrations"
    for directory in (destination.parent, destination, *(destination / name for name in names)):
        if directory.is_symlink():
            raise ValueError("Retention directory must not be a symlink")
        if create:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return destination.joinpath(*names)


def _retain_archives(store, backup: Path, archives: list[dict], *, dry_run: bool) -> int:
    """Move verified archives that the live bundle lacks; return the bytes that stay on disk.

    The file name is the archive hash, so the same version in several backups is kept once.
    The retained manifest of each backup maps its runs to these hashes.
    """
    destination = _retention_directory(store, "archives", create=not dry_run)
    kept = 0
    for item in archives:
        target = destination / f"{item['sha256']}.zip"
        if target.is_symlink():
            raise ValueError("Retained archive must not be a symlink")
        if target.is_file() and target.stat().st_size == item["size"]:
            continue
        kept += item["size"]
        if not dry_run:
            os.replace(backup / item["path"], target)
    return kept


def _retain_metadata(store, holder: Path, backup: Path) -> None:
    """Keep bundle history in a small private zip before deleting duplicated payloads."""
    destination = _retention_directory(store, create=True)
    archive = destination / f"{holder.name}.zip"
    staging = archive.with_suffix(".tmp")
    try:
        with staging.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as handle:
                for path in (
                    holder / "completed.json",
                    backup / "manifest.json",
                    backup / "redactions.json",
                ):
                    if path.exists():
                        if not stat.S_ISREG(path.lstat().st_mode):
                            raise ValueError("Backup metadata must be a regular file")
                        handle.write(path, path.relative_to(holder).as_posix())
            output.flush()
            os.fsync(output.fileno())
        with zipfile.ZipFile(staging) as handle:
            if handle.testzip() is not None:
                raise ValueError("Retained migration metadata failed verification")
        os.replace(staging, archive)
    finally:
        staging.unlink(missing_ok=True)


def maintain(store, *, dry_run: bool = False, results: Path | None = None) -> dict:
    """Run bounded housekeeping without hydrating, executing, or removing local runs."""
    from .store import atomic_write

    report = {"at": datetime.now(UTC).isoformat(), "dry_run": dry_run}
    with maintenance_lock(store, blocking=False):
        report["migrations"] = _prune_migrations(
            store, (results or store.root / "results").resolve(), dry_run=dry_run
        )
        report["published_cache"] = store.published.trim_cache(dry_run=dry_run)
        report["bytes_freed"] = sum(
            report[key]["bytes_freed"] for key in ("migrations", "published_cache")
        )
        if not dry_run:
            atomic_write(store.data / "maintenance.json", json.dumps(report, indent=2) + "\n")
    return report


def maintenance_loop(store, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            report = maintain(store)
            LOG.info("Maintenance freed %.2f GiB", report["bytes_freed"] / 2**30)
        except BlockingIOError:
            LOG.info("Maintenance deferred while another publication or cleanup holds its lock")
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
            LOG.exception("Maintenance failed; retrying on the next scheduled pass")
        stop.wait(INTERVAL_SECONDS)
