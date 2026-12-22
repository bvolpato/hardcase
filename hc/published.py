"""Serve published runs from results/ zips, unpacking into a temporary cache only on demand."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from .cleanup import app_alive
from .portable import (
    MAX_JSON_BYTES,
    bundle_run_roots,
    extract_archive,
    extract_member,
    packed_manifest,
    portable_run,
    promote,
    write_json,
)
from .schema import APP_BUSY_STATUSES, utc_now_z

DEFAULT_CACHE_GIB = 4.0


def _cache_root() -> Path:
    explicit = os.environ.get("HARDCASE_PUBLISHED_CACHE")
    # The per-user temporary directory is private on macOS; a fixed /tmp name is checked below.
    root = Path(explicit) if explicit else Path(tempfile.gettempdir()) / "hardcase-published"
    try:
        info = root.lstat()
    except FileNotFoundError:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f"Published run cache is not a private directory: {root}")
    return root.resolve()


def _cache_limit() -> int:
    try:
        gib = float(os.environ.get("HARDCASE_PUBLISHED_CACHE_GIB", DEFAULT_CACHE_GIB))
    except ValueError:
        gib = DEFAULT_CACHE_GIB
    return int(max(gib, 0.25) * 2**30)


@contextmanager
def _cache_lock(*, exclusive: bool = True):
    cache = _cache_root()
    descriptor = os.open(cache / ".cache.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield cache
    finally:
        os.close(descriptor)


def _serialized_cache(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with _cache_lock(exclusive=True):
            return function(*args, **kwargs)

    return locked


def _dir_size(path: Path) -> int:
    size = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            size += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue
    return size


def _pinned(directory: Path) -> bool:
    path = directory.parent / f".{directory.name.removesuffix('.files')}.use.lock"
    if not path.exists():
        return False
    descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(descriptor)


class PublishedRuns:
    """Read-only view of a packed results bundle.

    Listings read each run record from its zip. One image or artifact is extracted alone. A
    whole run is unpacked, verified against the manifest like hydration, when its files are
    needed. Changes made to an unpacked copy are temporary: `hydrate-results` keeps a run.
    """

    def __init__(self, bundle: Path):
        self.bundle = Path(bundle)
        self.lock = threading.RLock()
        self._loaded: tuple | None = None
        self._records: dict[str, tuple] = {}
        self._run_locks: dict[str, threading.Lock] = {}

    def _index(self) -> dict:
        path = self.bundle / "manifest.json"
        try:
            info = path.stat()
        except OSError:
            return {}
        version = (info.st_mtime_ns, info.st_size)
        with self.lock:
            if self._loaded and self._loaded[0] == version:
                return self._loaded[1]
            try:
                root = self.bundle.resolve(strict=True)
                manifest = packed_manifest(root)
            except (OSError, ValueError, KeyError, TypeError):
                index = {}
            else:
                index = {
                    "root": root,
                    "prefixes": bundle_run_roots(manifest),
                    "archives": {item["run_id"]: item for item in manifest["archives"]},
                    "files": {entry["path"]: entry for entry in manifest["files"]},
                    "directories": {entry["path"] for entry in manifest["directories"]},
                }
            self._loaded = (version, index)
            self._records.clear()
            return index

    def _archive(self, run_id: str, index: dict | None = None) -> Path | None:
        idx = self._index() if index is None else index
        item = idx.get("archives", {}).get(run_id)
        if not item:
            return None
        path = idx["root"] / item["path"]
        try:
            info = path.lstat()
        except OSError:
            return None
        # A checkout made with GIT_LFS_SKIP_SMUDGE holds small pointer files, not zips.
        return path if stat.S_ISREG(info.st_mode) and info.st_size == item["size"] else None

    def has(self, run_id: str) -> bool:
        return self._archive(run_id) is not None

    def ids(self) -> list[str]:
        index = self._index()
        archives = index.get("archives")
        if not archives:
            return []
        root = index["root"]
        present = []
        for run_id, item in archives.items():
            try:
                info = (root / item["path"]).lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size == item["size"]:
                present.append(run_id)
        return present

    def archive_versions(self, exclude: set[str] | None = None) -> list[tuple]:
        """Lightweight stat snapshot of available published zips and any unpacked copies."""
        index = self._index()
        archives = index.get("archives")
        if not archives:
            return []
        root = index["root"]
        try:
            cache = _cache_root()
        except OSError:
            cache = None
        versions = []
        for run_id, item in archives.items():
            if exclude and run_id in exclude:
                continue
            try:
                info = (root / item["path"]).lstat()
            except OSError:
                continue
            if not (stat.S_ISREG(info.st_mode) and info.st_size == item["size"]):
                continue
            unpacked_ver = None
            if cache is not None:
                key = f"{run_id}-{item['sha256'][:12]}"
                unpacked_dir = cache / key
                try:
                    uinfo = (unpacked_dir / "run.json").lstat()
                    unpacked_ver = (
                        uinfo.st_dev,
                        uinfo.st_ino,
                        uinfo.st_size,
                        uinfo.st_mtime_ns,
                        uinfo.st_ctime_ns,
                    )
                except OSError:
                    pass
            versions.append((run_id, (info.st_mtime_ns, info.st_size), unpacked_ver))
        return versions

    def records(self, run_ids: list[str]) -> list[dict]:
        """Load multiple published run records, reading uncached zips in parallel."""
        if not run_ids:
            return []
        if len(run_ids) <= 4:
            result = []
            for run_id in run_ids:
                try:
                    result.append(self.record(run_id))
                except (OSError, ValueError):
                    continue
            return result

        def load_one(run_id: str) -> dict | None:
            try:
                return self.record(run_id)
            except (OSError, ValueError):
                return None

        with ThreadPoolExecutor(max_workers=min(8, len(run_ids))) as pool:
            return [row for row in pool.map(load_one, run_ids) if row is not None]

    def _key(self, run_id: str) -> str:
        return f"{run_id}-{self._index()['archives'][run_id]['sha256'][:12]}"

    def unpacked(self, run_id: str) -> Path | None:
        if not self.has(run_id):
            return None
        directory = _cache_root() / self._key(run_id)
        if not (directory / "run.json").is_file():
            return None
        try:
            os.utime(directory)
        except OSError:
            pass
        return directory

    def _verified_member(self, run_id: str, relative: str) -> tuple[Path, dict, str] | None:
        index = self._index()
        prefix = index["prefixes"][run_id].as_posix() + "/"
        name = (index["prefixes"][run_id] / relative).as_posix()
        entry = index["files"].get(name)
        # Only exact manifest paths are served, so a request cannot name anything else.
        if not entry or entry["kind"] != "file" or not name.startswith(prefix):
            return None
        return self._archive(run_id), entry, name.removeprefix(prefix)

    def record(self, run_id: str) -> dict:
        unpacked = self.unpacked(run_id)
        if unpacked:
            return json.loads((unpacked / "run.json").read_text(encoding="utf-8"))
        found = self._verified_member(run_id, "run.json") if self.has(run_id) else None
        if not found:
            raise FileNotFoundError(run_id)
        archive, entry, _ = found
        info = archive.stat()
        version = (info.st_mtime_ns, info.st_size)
        with self.lock:
            cached = self._records.get(run_id)
            if cached and cached[0] == version:
                return json.loads(cached[1])
        if entry["size"] > MAX_JSON_BYTES:
            raise ValueError(f"Published run record is too large: {run_id}")
        try:
            with zipfile.ZipFile(archive) as handle:
                data = handle.read("run.json")
        except (KeyError, zipfile.BadZipFile) as error:
            raise ValueError(f"Unreadable published run {run_id}: {error}") from error
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"Published run record differs from the manifest: {run_id}")
        run = portable_run(json.loads(data))
        run["portability"]["published_archive"] = True
        text = json.dumps(run)
        with self.lock:
            self._records[run_id] = (version, text)
        return json.loads(text)

    def member(self, run_id: str, relative: str) -> Path | None:
        """One verified file of a run, without unpacking the rest."""
        found = self._verified_member(run_id, relative) if self.has(run_id) else None
        if not found:
            return None
        archive, entry, relative = found
        # Fast path: concurrent readers share the lock on cache hits without serializing.
        with _cache_lock(exclusive=False) as cache:
            unpacked = self.unpacked(run_id)
            if unpacked:
                return unpacked / relative
            files_dir = cache / (self._key(run_id) + ".files")
            destination = files_dir / relative
            if destination.is_file():
                try:
                    if time.time() - files_dir.stat().st_mtime > 5:
                        os.utime(files_dir)
                except OSError:
                    pass
                return destination
        with _cache_lock(exclusive=True) as cache:
            unpacked = self.unpacked(run_id)
            if unpacked:
                return unpacked / relative
            files_dir = cache / (self._key(run_id) + ".files")
            destination = files_dir / relative
            if destination.is_file():
                try:
                    if time.time() - files_dir.stat().st_mtime > 5:
                        os.utime(files_dir)
                except OSError:
                    pass
                return destination
            destination.parent.mkdir(parents=True, exist_ok=True)
            staging = destination.with_name(
                f".{destination.name}.{os.getpid()}.{time.monotonic_ns()}"
            )
            try:
                with zipfile.ZipFile(archive) as handle:
                    extract_member(handle, handle.getinfo(relative), entry, staging)
                os.replace(staging, destination)
            except (KeyError, zipfile.BadZipFile) as error:
                raise ValueError(f"Unreadable published run {run_id}: {error}") from error
            finally:
                staging.unlink(missing_ok=True)
            os.utime(files_dir)
            self._evict(cache, keep=files_dir)
            return destination

    def files_dir(self, run_id: str, *relatives: str) -> Path:
        """A directory holding the requested files, for readers that expect a run directory."""
        for relative in relatives:
            self.member(run_id, relative)
        return self.unpacked(run_id) or _cache_root() / (self._key(run_id) + ".files")

    @_serialized_cache
    def unpack(self, run_id: str) -> Path:
        """Unpack one run with hydration's checks: archive hash, then every member's size, mode, hash."""
        if not self.has(run_id):
            raise FileNotFoundError(run_id)
        with self.lock:
            run_lock = self._run_locks.setdefault(run_id, threading.Lock())
        with run_lock:
            existing = self.unpacked(run_id)
            if existing:
                return existing
            index, cache = self._index(), _cache_root()
            prefix = index["prefixes"][run_id]
            destination = cache / self._key(run_id)
            staging = Path(tempfile.mkdtemp(prefix=".unpack-", dir=cache))
            try:
                extract_archive(
                    index["root"],
                    index["archives"][run_id],
                    prefix,
                    index["files"],
                    index["directories"],
                    staging,
                )
                tree = staging / prefix
                run = portable_run(
                    json.loads((tree / "run.json").read_text(encoding="utf-8")),
                    destination / "workspace",
                )
                run["portability"].update(published_archive=True, unpacked_at=utc_now_z())
                (tree / "run.json").unlink()
                write_json(tree / "run.json", run)
                try:
                    promote(tree, destination)
                except FileExistsError:
                    pass
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(cache / (self._key(run_id) + ".files"), ignore_errors=True)
            self._evict(cache, keep=destination)
            return destination

    @contextmanager
    def pin(self, run_id: str):
        """Protect an app launch or capture before a live process has been recorded."""
        if not self.has(run_id):
            yield
            return
        with _cache_lock() as cache:
            descriptor = os.open(
                cache / f".{self._key(run_id)}.use.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
            fcntl.flock(descriptor, fcntl.LOCK_SH)
        try:
            yield
        finally:
            os.close(descriptor)

    def trim_cache(self, *, dry_run: bool = False) -> dict:
        with _cache_lock() as cache:
            return self._evict(cache, dry_run=dry_run)

    @staticmethod
    def _evict(cache: Path, keep: Path | None = None, *, dry_run: bool = False) -> dict:
        """Drop the least recently used unpacked runs once the cache passes its size limit."""
        entries = []
        report = {"bytes_freed": 0, "removed": [], "kept": []}
        for path in cache.iterdir():
            if path.name.startswith(".") or not path.is_dir() or path.is_symlink():
                continue
            size = _dir_size(path)
            entries.append((path.stat().st_mtime, size, path))
        total, limit = sum(size for _, size, _ in entries), _cache_limit()
        for _, size, path in sorted(entries):
            if total <= limit:
                break
            if path == keep or _pinned(path) or _app_running(path):
                report["kept"].append(str(path))
                continue
            if not dry_run:
                shutil.rmtree(path)
            total -= size
            report["bytes_freed"] += size
            report["removed"].append(str(path))
        report.update(bytes_remaining=total, limit_bytes=limit)
        return report


def _app_running(directory: Path) -> bool:
    try:
        run = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    app = run.get("app") or {}
    return app.get("status") in APP_BUSY_STATUSES and app_alive(app)
