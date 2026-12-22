"""Case-declared host dependency scripts that run before a harness starts.

A case names a script under ``cases/`` in its ``dependency_script`` frontmatter,
for example ``dependencies/blender.sh``. The script runs on the host, outside any
harness sandbox, so it can install tools the prompt needs. It must be idempotent:
every run executes it again, and a prepared machine should exit quickly. Runs of
identical scripts are serialized across workers. A failing script fails the run
before any model is called.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from .schema import utc_now

DEFAULT_TIMEOUT_SECONDS = 1800
MAX_TIMEOUT_SECONDS = 7200
MAX_ERROR_TAIL = 4000


class DependencyError(RuntimeError):
    def __init__(self, message: str, record: dict):
        super().__init__(message)
        self.record = record


def validate_reference(value) -> PurePosixPath:
    """Frontmatter shape only; existence is checked when a run is submitted or executed."""
    if not isinstance(value, str) or not value.strip() or "\\" in value or "\x00" in value:
        raise ValueError("dependency_script must be a relative path under cases/")
    relative = PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("dependency_script must be a relative path under cases/ without traversal")
    return relative


def validate_timeout(value) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"dependency_timeout_seconds must be an integer between 1 and {MAX_TIMEOUT_SECONDS}"
        )
    return value


def script_path(root: Path, value) -> Path:
    relative = validate_reference(value)
    cases = (Path(root) / "cases").resolve()
    candidate = cases.joinpath(*relative.parts)
    for path in [candidate, *candidate.parents]:
        if path == cases:
            break
        if path.is_symlink():
            raise ValueError("dependency_script must not traverse symlinks")
    if not candidate.is_file():
        raise ValueError(f"dependency_script not found: cases/{value}")
    return candidate


def _stop(process: subprocess.Popen) -> int:
    """Stop the script's whole process group and return the script's exit code.

    The group is killed after the grace period even when the script exited in time: a child
    that its shell forked after SIGTERM never saw the signal.
    """
    # macOS reports EPERM, not ESRCH, for a group whose last members are already dead.
    gone = (ProcessLookupError, PermissionError)
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except gone:
        return process.wait()
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(*gone):
        os.killpg(process.pid, signal.SIGKILL)
    return process.wait()


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - MAX_ERROR_TAIL))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def run_dependency_script(
    root: Path,
    case: dict,
    log_path: Path,
    *,
    lock_dir: Path,
    env: dict[str, str] | None = None,
    should_cancel: Callable[[], bool] = lambda: False,
) -> dict | None:
    """Run the case's dependency script once; return its record or raise DependencyError."""
    value = case.get("dependency_script")
    if not value:
        return None
    root = Path(root).resolve()
    path = script_path(root, value)
    timeout = validate_timeout(case.get("dependency_timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    argv = [str(path)] if os.access(path, os.X_OK) else ["/bin/sh", str(path)]
    environment = {
        **(os.environ if env is None else env),
        "HARDCASE_ROOT": str(root),
        "HARDCASE_CASE_ID": str(case.get("id", "")),
    }
    record = {
        "path": f"cases/{value}",
        "sha256": digest,
        "timeout_seconds": timeout,
        "log": log_path.name,
        "started_at": utc_now(),
    }
    lock_dir.mkdir(parents=True, exist_ok=True)
    waiting = time.monotonic()
    reason = None
    with (lock_dir / f"dependency-{digest[:16]}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record["waited_seconds"] = round(time.monotonic() - waiting, 3)
        started = time.monotonic()
        with log_path.open("ab") as log:
            log.write(f"[hardcase] {utc_now()} running {record['path']} ({digest[:12]})\n".encode())
            log.flush()
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=root,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as error:
                record.update(exit_code=None, duration_seconds=0.0, finished_at=utc_now())
                raise DependencyError(
                    f"Dependency script {record['path']} could not start: {error}", record
                ) from error
            deadline = started + timeout
            while True:
                try:
                    exit_code = process.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if should_cancel():
                        reason = "was cancelled"
                    elif time.monotonic() > deadline:
                        reason = f"timed out after {timeout} seconds"
                    else:
                        continue
                    exit_code = _stop(process)
                    break
        record.update(
            exit_code=exit_code,
            duration_seconds=round(time.monotonic() - started, 3),
            finished_at=utc_now(),
        )
    if reason:
        raise DependencyError(f"Dependency script {record['path']} {reason}", record)
    if exit_code != 0:
        raise DependencyError(
            f"Dependency script {record['path']} failed (exit {exit_code}):\n{_tail(log_path)}",
            record,
        )
    return record
