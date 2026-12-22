#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Watch existing runs and archive actual runtime evidence, without model calls."""

from __future__ import annotations

import argparse
import collections
import http.client
import json
import os
import re
import stat
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

TERMINAL = {"completed", "failed", "timed_out", "cancelled", "canceled", "interrupted"}
MAX_RESPONSE = 16 * 1024 * 1024
MAX_FAILED_POLLS = 20
# A profile listing takes about 1 second on an idle machine and took 20 to 50 seconds while
# other jobs kept the machine busy. With 15 seconds, every poll failed and the watcher stopped.
POLL_TIMEOUT_SECONDS = 90


def case_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,150}", value):
        raise argparse.ArgumentTypeError(
            "Case IDs must start with a letter or digit and contain 1-151 letters, digits, dots, underscores, or hyphens"
        )
    return value


def emit(event: str, **fields) -> None:
    # JSON escaping prevents generated error text from emitting terminal controls.
    print(
        json.dumps(
            {"time": datetime.now(UTC).isoformat(), "event": event, **fields},
            ensure_ascii=True,
        ),
        flush=True,
    )


class APIError(RuntimeError):
    def __init__(self, message: str, *, transient: bool = False, mutation_sent: bool = False):
        super().__init__(message)
        self.transient = transient
        self.mutation_sent = mutation_sent


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        raise APIError(f"Unexpected HTTP redirect ({code}); not forwarding the session token")


class Client:
    def __init__(self, url: str):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("--url must be a loopback HTTP origin, such as http://127.0.0.1:8420")
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path: str, *, token: str | None = None, body: dict | None = None):
        headers = {"Accept": "application/json", "Origin": self.origin}
        data = None
        if token is not None:
            headers.update({"X-Hardcase-Token": token, "Content-Type": "application/json"})
            data = json.dumps(body or {}).encode("utf-8")
        request = Request(
            self.origin + path,
            data=data,
            headers=headers,
            method="POST" if token is not None else "GET",
        )
        try:
            # App starts may first reinstall dependencies removed by episode cleanup.
            with self.opener.open(
                request, timeout=900 if token is not None else POLL_TIMEOUT_SECONDS
            ) as response:
                content = response.read(MAX_RESPONSE + 1)
                if len(content) > MAX_RESPONSE:
                    raise APIError("Hardcase API response exceeds 16 MiB")
                return json.loads(content)
        except HTTPError as error:
            content = error.read(64 * 1024).decode("utf-8", errors="replace")
            # Never include request headers or the fresh session token in logs.
            raise APIError(
                f"HTTP {error.code} {path}: {content}",
                transient=error.code in {408, 429, 500, 502, 503, 504},
                mutation_sent=token is not None and error.code >= 500,
            ) from error
        except (URLError, OSError, http.client.HTTPException) as error:
            raise APIError(
                f"{type(error).__name__} {path}: {error}",
                transient=True,
                mutation_sent=token is not None,
            ) from error
        except (ValueError, UnicodeError) as error:
            raise APIError(
                f"Invalid JSON from {path}: {error}",
                transient=True,
                mutation_sent=token is not None,
            ) from error

    def get(self, path: str):
        return self.request(path)

    def post(self, path: str, *, body: dict | None = None):
        # A server restart rotates this token. Fetch it immediately before every
        # mutation and never blindly replay an ambiguous POST after a disconnect.
        for attempt in range(2):
            session = self.get("/api/session")
            if (
                not isinstance(session, dict)
                or not isinstance(session.get("token"), str)
                or not session["token"]
            ):
                raise APIError("Hardcase session did not contain a token")
            try:
                if body is None:
                    return self.request(path, token=session["token"])
                return self.request(path, token=session["token"], body=body)
            except APIError as error:
                if (
                    attempt == 0
                    and str(error).startswith("HTTP 403 ")
                    and "session token" in str(error).lower()
                ):
                    continue
                raise
        raise APIError("Hardcase rejected a fresh session token twice")


def launch_kind(run: dict) -> str | None:
    """Inspect only this run's manifest, with no argv execution or shell parsing."""
    workspace_value = run.get("workspace")
    if not isinstance(workspace_value, str):
        raise ValueError("Run detail does not provide its workspace")
    workspace = Path(workspace_value)
    if not workspace.is_absolute() or workspace.is_symlink() or not workspace.is_dir():
        raise ValueError("Run workspace must be an absolute real directory")
    root_fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            descriptor = os.open(
                "hardcase-app.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd
            )
        except FileNotFoundError:
            manifest = (run.get("case_snapshot") or {}).get("launch")
        else:
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
                    raise ValueError("App manifest must be a regular file no larger than 64 KiB")
                content = handle.read(64 * 1024 + 1)
                if len(content) > 64 * 1024:
                    raise ValueError("App manifest exceeds 64 KiB")
                manifest = json.loads(content)
    finally:
        os.close(root_fd)
    if manifest is None:
        presentation = run.get("presentation") or {}
        if presentation.get("kind") == "web" and presentation.get("source") == "inferred_vite":
            return "web"
        return None
    if not isinstance(manifest, dict):
        raise ValueError("App manifest must be an object")
    command = manifest.get("command")
    if (
        not isinstance(command, list)
        or not command
        or len(command) > 128
        or any(
            not isinstance(arg, str) or not arg or "\x00" in arg or len(arg) > 8192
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
    if (
        not target.is_dir()
        or not target.resolve().is_relative_to(workspace.resolve())
        or any(
            path.is_symlink()
            for path in [target, *target.parents]
            if path.is_relative_to(workspace)
        )
    ):
        raise ValueError("App cwd must be a real directory inside its workspace")
    port = manifest.get("port", 0)
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("App port must be an integer from 0 to 65535")
    kind = manifest.get("kind", "web")
    if kind not in {"web", "terminal"}:
        raise ValueError("App kind must be web or terminal")
    return kind


def browser_checks(run: dict) -> list:
    return (run.get("validation") or {}).get("browser_checks") or []


def runtime_evidence(run: dict) -> list:
    preview_ids = {
        check.get("evidence_id") or check.get("id")
        for check in browser_checks(run)
        if isinstance(check, dict)
        and check.get("scope") == "offline_initial_view_only"
        and (check.get("evidence_id") or check.get("id"))
    }
    return [
        item
        for item in run.get("evidence") or []
        if not isinstance(item, dict) or item.get("id") not in preview_ids
    ]


def runtime_checks(run: dict) -> list:
    return [
        check
        for check in browser_checks(run)
        if not isinstance(check, dict) or check.get("scope") != "offline_initial_view_only"
    ]


class Watcher:
    def __init__(
        self,
        client: Client,
        *,
        interval: float,
        start_apps: bool,
        defer_cases: Iterable[str] = (),
        profiles: Iterable[str] = (),
        run_ids: Iterable[str] | None = None,
    ):
        self.client = client
        self.interval = interval
        self.start_apps = start_apps
        self.defer_cases = frozenset(case_id(value) for value in defer_cases)
        self.profiles = frozenset(profiles)
        self.run_ids = (
            tuple(dict.fromkeys(case_id(value) for value in run_ids))
            if run_ids is not None
            else None
        )
        self.outcomes: dict[str, str] = {}
        self.states: dict[str, str] = {}
        self.cleanup: set[str] = set()
        self.cleanup_failures: dict[str, int] = {}

    def selected(self, rows):
        """Leave other campaigns' historical runs untouched."""
        if not self.profiles or not isinstance(rows, list):
            return rows
        return [
            row for row in rows if isinstance(row, dict) and row.get("profile_id") in self.profiles
        ]

    def listing(self):
        if self.run_ids is not None:
            return [self.detail(run_id) for run_id in self.run_ids]
        # The unfiltered listing reached 3.7 MB, so each watched profile is listed separately.
        if not self.profiles:
            return self.client.get("/api/runs")
        rows = []
        for profile in sorted(self.profiles):
            result = self.client.get(f"/api/runs?profile_id={quote(profile, safe='')}")
            if not isinstance(result, list):
                return result
            rows.extend(result)
        return rows

    def detail(self, run_id: str) -> dict:
        result = self.client.get(f"/api/runs/{quote(run_id, safe='')}")
        if not isinstance(result, dict) or result.get("id") != run_id:
            raise APIError(f"Invalid detail response for run {run_id}", transient=True)
        return result

    def stop_owned_apps(self) -> None:
        for run_id in list(self.cleanup):
            try:
                app = self.detail(run_id).get("app") or {}
                if app.get("status") in {"stopped", "terminal"} or not app.get("pid"):
                    self.cleanup.remove(run_id)
                    continue
                result = self.client.post(f"/api/runs/{quote(run_id, safe='')}/app/stop")
                if result.get("status") == "stopped" or result.get("cleanup_complete"):
                    self.cleanup.remove(run_id)
                    emit("app_stopped", run_id=run_id, status=result.get("status"))
                else:
                    raise APIError(
                        f"Managed app cleanup remains incomplete: status={result.get('status')}; error={result.get('error')}",
                        transient=True,
                    )
            except APIError as error:
                self.cleanup_failures[run_id] = self.cleanup_failures.get(run_id, 0) + 1
                emit(
                    "app_stop_retry",
                    run_id=run_id,
                    error=str(error),
                    failures=self.cleanup_failures[run_id],
                )
                if self.cleanup_failures[run_id] >= MAX_FAILED_POLLS:
                    raise APIError(
                        f"App cleanup could not be verified for {run_id} after {MAX_FAILED_POLLS} polls"
                    ) from error

    def review_reason(self, row: dict) -> str | None:
        if row.get("case_id") in self.defer_cases:
            return "Manual review required before runtime capture"
        if self.run_ids is not None:
            case = row.get("case_snapshot") or {}
            if case.get("data_scope") == "internal" or "internal-data" in (
                case.get("tags") or []
            ):
                return "Internal-data app needs launch review"
            presentation = row.get("presentation") or {}
            if (
                not self.start_apps
                and presentation.get("kind") == "web"
                and presentation.get("can_capture") is False
            ):
                return "Start the reviewed web app before runtime capture"
        return None

    def process(self, row: dict) -> None:
        run_id = row["id"]
        if row.get("status") not in TERMINAL:
            return
        if (row.get("portability") or {}).get("published_archive"):
            # Served from its results/ zip with reviewed evidence. Opening it would unpack it.
            self.outcomes[run_id] = "published_archive"
            return
        if review_reason := self.review_reason(row):
            # Listing metadata is sufficient. Even a running app must not be
            # visited before manual review, since navigation can trigger work.
            evidence = runtime_evidence(row)
            if evidence:
                if self.outcomes.get(run_id) == "deferred_for_review":
                    emit(
                        "deferred_evidence_available",
                        run_id=run_id,
                        case_id=row.get("case_id"),
                        outcome="existing_evidence",
                        evidence_count=len(evidence),
                    )
                self.outcomes[run_id] = "existing_evidence"
            elif run_id not in self.outcomes:
                self.outcomes[run_id] = "deferred_for_review"
                emit(
                    "capture_deferred",
                    run_id=run_id,
                    case_id=row.get("case_id"),
                    outcome="deferred_for_review",
                    reason=review_reason,
                    run_status=row.get("status"),
                )
            return
        if run_id in self.outcomes:
            return
        if runtime_evidence(row):
            self.outcomes[run_id] = "existing_evidence"
            return
        if runtime_checks(row):
            self.outcomes[run_id] = "existing_capture_attempt"
            emit("capture_already_attempted", run_id=run_id, checks=runtime_checks(row))
            return
        if not row.get("artifacts"):
            self.outcomes[run_id] = "no_artifacts"
            emit(
                "capture_skipped",
                run_id=run_id,
                reason="No archived artifacts",
                run_status=row.get("status"),
            )
            return
        presentation = row.get("presentation") or {}
        if (
            self.run_ids is not None
            and not self.start_apps
            and presentation.get("can_capture") is False
        ):
            self.outcomes[run_id] = "capture_unavailable"
            emit(
                "capture_skipped",
                run_id=run_id,
                reason=presentation.get("reason")
                or "Saved output does not support runtime capture",
                run_status=row.get("status"),
            )
            return
        run = row if self.run_ids is not None else self.detail(run_id)
        if run.get("status") not in TERMINAL:
            return
        if runtime_evidence(run) or runtime_checks(run):
            self.outcomes[run_id] = "existing_capture_attempt"
            return
        try:
            kind = launch_kind(run)
        except (OSError, ValueError) as error:
            # Runtime capture records the authoritative manifest failure in the
            # run's persisted browser checks. Do not start invalid commands.
            kind = None
            emit("manifest_invalid", run_id=run_id, error=f"{type(error).__name__}: {error}")
        app_before = run.get("app") or {}
        try:
            if kind == "web" and self.start_apps and app_before.get("status") != "running":
                self.cleanup.add(run_id)
                self.outcomes[run_id] = "app_start_attempted"
                emit("app_start", run_id=run_id)
                app = self.client.post(f"/api/runs/{quote(run_id, safe='')}/app/start")
                emit(
                    "app_start_result",
                    run_id=run_id,
                    status=app.get("status"),
                    error=app.get("error"),
                )
                if app.get("status") != "running":
                    self.outcomes[run_id] = "app_start_failed"
                    return
            self.outcomes[run_id] = "capture_attempted"
            emit("capture_start", run_id=run_id, source=kind or "artifact")
            result = self.client.post(f"/api/runs/{quote(run_id, safe='')}/capture")
            checks = runtime_checks(result)
            evidence = runtime_evidence(result)
            self.outcomes[run_id] = "captured" if evidence else "capture_failed"
            emit(
                "capture_result",
                run_id=run_id,
                evidence_count=len(evidence),
                evidence=[
                    {key: item.get(key) for key in ("name", "kind", "url", "sha256")}
                    for item in evidence
                ],
                checks=checks,
            )
        except APIError as error:
            if error.transient and not error.mutation_sent:
                # A failed session fetch did not dispatch the mutation. Retry on
                # the next poll with a fresh token instead of losing this run.
                self.outcomes.pop(run_id, None)
                raise
            # The mutation may already have committed. Do not duplicate PTY or
            # browser captures after a dropped connection; report the ambiguity.
            self.outcomes[run_id] = "mutation_response_unavailable"
            emit(
                "capture_api_error",
                run_id=run_id,
                error=str(error),
                transient=error.transient,
                automatic_replay=False,
            )
        finally:
            self.stop_owned_apps()

    def run(self) -> int:
        failed_polls = 0
        emit(
            "watch_start",
            url=self.client.origin,
            interval_seconds=self.interval,
            start_apps=self.start_apps,
            defer_cases=sorted(self.defer_cases),
            profiles=sorted(self.profiles),
            run_ids=self.run_ids,
        )
        while True:
            try:
                rows = self.listing()
                if not isinstance(rows, list) or any(
                    not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows
                ):
                    raise APIError("Run listing is not a list of run records", transient=True)
                rows = self.selected(rows)
                counts = collections.Counter(row.get("status", "unknown") for row in rows)
                for row in rows:
                    if self.outcomes.get(row["id"]) == "mutation_response_unavailable":
                        evidence, checks = runtime_evidence(row), runtime_checks(row)
                        if evidence or checks:
                            self.outcomes[row["id"]] = "captured" if evidence else "capture_failed"
                            emit(
                                "capture_reconciled",
                                run_id=row["id"],
                                evidence_count=len(evidence),
                                checks=checks,
                            )
                    if self.states.get(row["id"]) != row.get("status"):
                        emit(
                            "run_state",
                            run_id=row["id"],
                            case_id=row.get("case_id"),
                            profile_id=row.get("profile_id"),
                            status=row.get("status"),
                            error=row.get("error"),
                        )
                        self.states[row["id"]] = row.get("status")
                emit("poll", counts=dict(sorted(counts.items())), pending_cleanup=len(self.cleanup))
                self.stop_owned_apps()
                for row in rows:
                    self.process(row)
                failed_polls = 0
                if all(row.get("status") in TERMINAL for row in rows) and not self.cleanup:
                    # Refresh after mutations, so newly queued runs are not lost
                    # behind the earlier, all-terminal listing.
                    fresh = self.selected(self.listing())
                    if isinstance(fresh, list):
                        for row in fresh:
                            if isinstance(row, dict) and self.review_reason(row):
                                self.process(row)
                    if isinstance(fresh, list) and all(
                        row.get("status") in TERMINAL and row.get("id") in self.outcomes
                        for row in fresh
                    ):
                        emit(
                            "watch_complete",
                            terminal_counts=dict(
                                sorted(collections.Counter(row["status"] for row in fresh).items())
                            ),
                            archive_outcomes=dict(
                                sorted(collections.Counter(self.outcomes.values()).items())
                            ),
                            runs=len(fresh),
                            note="Evidence and browser checks are observations, not proof of full task quality.",
                        )
                        return 0
            except APIError as error:
                failed_polls += 1
                emit(
                    "api_poll_error",
                    error=str(error),
                    transient=error.transient,
                    consecutive_failures=failed_polls,
                )
                if not error.transient or failed_polls >= MAX_FAILED_POLLS:
                    emit(
                        "watch_blocked",
                        error=str(error),
                        pending_cleanup=sorted(self.cleanup),
                        last_states=self.states,
                    )
                    return 2
            time.sleep(self.interval)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8420")
    parser.add_argument(
        "--interval",
        type=float,
        default=15,
        help="Poll interval in seconds, from 1 through 30 (default: 15)",
    )
    parser.add_argument(
        "--no-app-start",
        action="store_true",
        help="Capture existing apps or static/terminal artifacts without starting web apps",
    )
    parser.add_argument(
        "--defer-case",
        action="append",
        type=case_id,
        default=[],
        metavar="CASE_ID",
        help="Defer all runtime capture for this case until manual review (repeatable)",
    )
    parser.add_argument(
        "--profile",
        action="append",
        default=[],
        metavar="PROFILE_ID",
        help="Only watch runs submitted with this profile (repeatable; default: all runs)",
    )
    parser.add_argument(
        "--run-id",
        action="append",
        type=case_id,
        metavar="RUN_ID",
        help="Only watch this run ID (repeatable)",
    )
    args = parser.parse_args()
    if not 1 <= args.interval <= 30:
        parser.error("--interval must be from 1 through 30 seconds")
    try:
        client = Client(args.url)
    except ValueError as error:
        parser.error(str(error))
    return Watcher(
        client,
        interval=args.interval,
        start_apps=not args.no_app_start,
        defer_cases=args.defer_case,
        profiles=args.profile,
        run_ids=args.run_id,
    ).run()


if __name__ == "__main__":
    raise SystemExit(main())
