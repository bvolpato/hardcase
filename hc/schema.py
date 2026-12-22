"""Vocabulary that every Hardcase module shares. It imports nothing from Hardcase.

Run statuses, identifiers, limits, credential names, and timestamps were each defined in
several modules, and some copies had drifted apart. One definition keeps them equal.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

ACTIVE_STATUSES = frozenset({"queued", "running"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "timed_out", "cancelled", "interrupted"})
# A generated app that Hardcase started and may still own a process for.
APP_BUSY_STATUSES = frozenset({"starting", "running", "capturing"})

MIN_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 86400
# The most runs one worker executes at the same time.
MAX_WORKERS = 8

ID_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,150}")

# Environment names that hold credentials. Names alone decide: a value never has to be inspected.
CREDENTIAL_ENV = re.compile(
    r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION", re.IGNORECASE
)


def valid_id(value: str) -> str:
    """Return a case, profile, or run ID that is safe to use as one path component."""
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise ValueError(
            "ID must contain 1-151 letters, digits, underscores, dots or hyphens and start with a letter or digit"
        )
    return value


def valid_timeout(value: object) -> int:
    """Return a run budget in seconds. A bool is rejected although it is an int."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not MIN_TIMEOUT_SECONDS <= value <= MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(
            f"timeout_seconds must be an integer between {MIN_TIMEOUT_SECONDS} and {MAX_TIMEOUT_SECONDS}"
        )
    return value


def utc_now() -> str:
    """The current time as ISO 8601 with a +00:00 offset, as run records store it."""
    return datetime.now(UTC).isoformat()


def utc_now_z() -> str:
    """The current time as ISO 8601 with a Z suffix, as manifests and reports store it."""
    return utc_now().replace("+00:00", "Z")


def mapping(value: object) -> dict:
    """The value when it is a dict, else an empty dict, for telemetry of unknown shape."""
    return value if isinstance(value, dict) else {}
