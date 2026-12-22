"""Bounded, process-local caches for expensive read-only catalog views."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from pathlib import Path


def file_version(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


class ViewCache:
    def __init__(self, limit: int = 2048):
        self.limit = limit
        self._values = OrderedDict()
        self._pending: dict[tuple, Future] = {}
        self._lock = threading.Lock()

    def get(self, key: tuple, version: tuple, build, *, ttl: float | None = None):
        """Coalesce concurrent readers; return independent copies, never cache failed reads."""
        pending_key = (key, version)
        with self._lock:
            cached = self._values.get(key)
            if (
                cached
                and cached[0] == version
                and (ttl is None or time.monotonic() - cached[1] < ttl)
            ):
                self._values.move_to_end(key)
                result = cached[2]
                pending = None
                owner = False
            else:
                pending = self._pending.get(pending_key)
                owner = pending is None
                if owner:
                    pending = self._pending[pending_key] = Future()
        if pending is None:
            return deepcopy(result)
        if not owner:
            return deepcopy(pending.result())
        try:
            result = build()
            # Builders may return caller-owned objects. Isolate the retained value too.
            result = deepcopy(result)
            with self._lock:
                self._values[key] = (version, time.monotonic(), result)
                self._values.move_to_end(key)
                while len(self._values) > self.limit:
                    self._values.popitem(last=False)
            pending.set_result(result)
            return deepcopy(result)
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self._lock:
                self._pending.pop(pending_key, None)


def record_version(record: dict) -> str:
    # Include the actual snapshot, not just a later stat of a concurrently changing run.json.
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
