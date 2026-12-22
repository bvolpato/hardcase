"""A singleton model worker whose lifetime is independent of the control UI."""

from __future__ import annotations

import errno
import fcntl
import logging
import math
import os
import signal
import threading
from contextlib import contextmanager

from .runner import Runner
from .schema import ACTIVE_STATUSES, TERMINAL_STATUSES

LOG = logging.getLogger("hardcase.worker")


@contextmanager
def worker_lock(store):
    store.data.mkdir(parents=True, exist_ok=True)
    path = store.data / "worker.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in {errno.EACCES, errno.EAGAIN}:
                raise RuntimeError(
                    f"A Hardcase worker is already running for {store.root} ({path} is locked)"
                ) from error
            raise
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n")
            handle.flush()
            os.fsync(handle.fileno())
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            # Keep the inode. Unlinking a flock file can admit two live owners.


def _poll(store, runner, handled_cancellations: set[str], *, enqueue: bool = True) -> None:
    try:
        records = store.runs()
    except (OSError, ValueError, KeyError, TypeError):
        LOG.exception("Cannot read persisted runs; retrying on the next worker poll")
        return
    for record in records:
        run_id = None
        try:
            if not isinstance(record, dict):
                raise ValueError("Run record must be an object")
            run_id, status = record["id"], record["status"]
            if status not in TERMINAL_STATUSES | ACTIVE_STATUSES:
                raise ValueError(f"Unknown run status: {status!r}")
            if status in TERMINAL_STATUSES:
                continue
            directory = store.run_dir(run_id)
            if (directory / "cancel.requested").is_file():
                if run_id not in handled_cancellations:
                    runner.cancel(run_id)
                    handled_cancellations.add(run_id)
                    LOG.info("Applied cancellation request for %s", run_id)
                continue
            if enqueue and status == "queued":
                with runner.lock:
                    if run_id not in runner.cancellations:
                        runner.cancellations[run_id] = threading.Event()
                        runner.queue.put(run_id)
                        LOG.info("Queued persisted run %s", run_id)
        except (OSError, ValueError, KeyError, TypeError):
            LOG.exception(
                "Cannot process persisted run %r; retrying on the next worker poll", run_id
            )


def run_worker(
    store,
    workers: int = 4,
    *,
    stop_event: threading.Event | None = None,
    interval: float = 1.0,
) -> None:
    """Recover work once, then discover submissions and cancellation markers.

    One process owns the store's worker lock until its Runner has shut down.
    SIGINT, SIGTERM, and SIGHUP stop only that Runner. Queued records remain persisted for
    the next worker; active runs follow Runner's normal shutdown semantics.
    Polling failures are logged and retried. Startup recovery failure exits
    clearly instead of repeatedly starting partially initialized worker threads.

    ``stop_event`` and ``interval`` permit bounded embedding and isolated tests.
    Signal handlers are installed only when called from the main thread.
    """
    if (
        isinstance(interval, bool)
        or not isinstance(interval, (int, float))
        or not math.isfinite(interval)
        or interval <= 0
    ):
        raise ValueError("Worker polling interval must be a finite positive number")
    stop = stop_event if stop_event is not None else threading.Event()
    with worker_lock(store):
        runner = Runner(store, workers=workers)
        previous_handlers = {}

        def request_stop(signum, _frame):
            LOG.info("Worker received signal %s; shutting down owned executions", signum)
            stop.set()

        if threading.current_thread() is threading.main_thread():
            # Closing a terminal or tmux window sends SIGHUP. Its default action exits without
            # shutdown, which leaves each harness running in its own session.
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous_handlers[signum] = signal.signal(signum, request_stop)
        handled_cancellations: set[str] = set()
        try:
            if stop.is_set():
                return
            # Respect requests written while the service was stopped before
            # Runner.start() makes previously queued jobs executable.
            _poll(store, runner, handled_cancellations, enqueue=False)
            if stop.is_set():
                return
            try:
                runner.start()
            except Exception:
                LOG.exception("Hardcase worker startup recovery failed")
                raise
            LOG.info("Hardcase worker started: root=%s, concurrency=%s", store.root, workers)
            while not stop.is_set():
                _poll(store, runner, handled_cancellations)
                stop.wait(interval)
        finally:
            try:
                runner.shutdown()
            finally:
                for signum, handler in previous_handlers.items():
                    signal.signal(signum, handler)
                LOG.info("Hardcase worker stopped: root=%s", store.root)
