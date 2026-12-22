"""Explicitly launched, process-owned apps and factual browser evidence.

Generated commands are trusted local code, not a sandbox. Terminal capture runs
the command briefly in a real PTY. A browser check is never a task-quality score.
"""

from __future__ import annotations

import fcntl
import hashlib
import html
import ipaddress
import os
import pty
import re
import secrets
import select
import shlex
import signal
import socket
import struct
import subprocess
import termios
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

import psutil

from . import process_table
from .artifacts import load_app_manifest, read_artifact
from .browser import cdp_url
from .cleanup import restore_plan
from .media import MAX_VIDEO_BYTES, record_page_video
from .media import video_seconds as validate_video_seconds
from .outputs import INFERRED_VITE_SOURCE, resolve_output
from .schema import ACTIVE_STATUSES, APP_BUSY_STATUSES, CREDENTIAL_ENV, utc_now

# Cold native imports can exceed 20 seconds on a busy Mac after dependencies
# are restored. Process exit and unsafe-listener checks still fail immediately.
READY_TIMEOUT = 120.0
# Most servers answer within seconds. A slower start does not need the same polling rate.
READY_POLL_SECONDS = 0.15
READY_SLOW_POLL_SECONDS = 0.5
READY_SLOW_POLL_AFTER_SECONDS = 5.0
STOP_TIMEOUT = 3.0
STOP_POLL_SECONDS = 0.05
STOP_POLL_MAX_SECONDS = 0.4
MAX_ERROR = 8000
MAX_PAGE_HEIGHT = 20_000
SCROLL_BUDGET_SECONDS = 20.0
SCROLL_MAX_STEPS = 40
SCROLL_SETTLE_MS = 650
SCROLL_RESTORE_RESERVE_SECONDS = 1.5
TERMINAL_CAPTURE_SECONDS = 6.0
TERMINAL_MAX_BYTES = 1024 * 1024
TERMINAL_MEMBER_SCAN_SECONDS = 0.15
DEPENDENCY_RESTORE_TIMEOUT = 600.0
_MODEL_ENV_PREFIXES = (
    "HARDCASE_GATEWAY_",
    "AI_GATEWAY_",
    "GATEWAY_",
    "MODEL_",
    "LLM_",
    "OPENAI_",
    "AZURE_OPENAI_",
    "ANTHROPIC_",
    "CLAUDE_",
    "GEMINI_",
    "GOOGLE_",
    "VERTEX_",
    "CURSOR_",
    "OPENCODE_",
    "LITELLM_",
    "OPENROUTER_",
    "COHERE_",
    "MISTRAL_",
    "TOGETHER_",
    "FIREWORKS_",
    "XAI_",
    "GROQ_",
    "DEEPSEEK_",
    "PERPLEXITY_",
    "CEREBRAS_",
    "REPLICATE_",
    "HF_",
    "HUGGINGFACE_",
    "HUGGING_FACE_",
)


def _terminal_html(screen) -> str:
    palette = {
        "black": "#000000",
        "red": "#cd3131",
        "green": "#0dbc79",
        "brown": "#e5e510",
        "blue": "#2472c8",
        "magenta": "#bc3fbc",
        "cyan": "#11a8cd",
        "white": "#e5e5e5",
        "brightblack": "#666666",
        "brightred": "#f14c4c",
        "brightgreen": "#23d18b",
        "brightbrown": "#f5f543",
        "brightblue": "#3b8eea",
        "brightmagenta": "#d670d6",
        "brightcyan": "#29b8db",
        "brightwhite": "#ffffff",
    }

    def color(value: str, fallback: str) -> str:
        return (
            "#" + value if re.fullmatch(r"[0-9a-fA-F]{6}", value) else palette.get(value, fallback)
        )

    rows = []
    for row in range(screen.lines):
        cells = []
        for column in range(screen.columns):
            char = screen.buffer[row][column]
            foreground, background = color(char.fg, "#d7dae0"), color(char.bg, "#14161b")
            if char.reverse:
                foreground, background = background, foreground
            style = f"color:{foreground};background:{background}"
            if char.bold:
                style += ";font-weight:bold"
            if char.underscore:
                style += ";text-decoration:underline"
            cells.append(f'<span style="{style}">{html.escape(char.data)}</span>')
        rows.append("".join(cells))
    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>Actual terminal capture</title>'
        "<style>body{margin:24px;background:#0d0f13;color:#d7dae0;font:14px system-ui}"
        "pre{background:#14161b;padding:16px;width:max-content;font:15px/1.3 ui-monospace,monospace;white-space:pre}"
        "p{color:#a3a9b5}</style></head><body>"
        f"<p>Actual terminal rendering · {screen.columns} × {screen.lines}</p><pre>"
        + "\n".join(rows)
        + "</pre><p>Captured from the generated program in a PTY. Mouse interactions were not verified.</p></body></html>"
    )


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_status(url: str, timeout: float = 1.0) -> int:
    # A local app's redirect must not turn readiness into an external request.
    opener = build_opener(ProxyHandler({}), _NoRedirects())
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status
    except HTTPError as exc:
        status = exc.code
        exc.close()
        return status


def _free_port(requested: int = 0) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", requested))
        return listener.getsockname()[1]


def _process_identity(pid: int) -> dict:
    process = psutil.Process(pid)
    if process.status() == psutil.STATUS_ZOMBIE:
        raise psutil.NoSuchProcess(pid)
    return {
        "pid": pid,
        "create_time": process.create_time(),
        "process_command": process.cmdline(),
        "cwd": str(Path(process.cwd()).resolve()),
        "pgid": os.getpgid(pid),
    }


def _exec_equivalent(recorded, actual) -> bool:
    """An ``env NAME=value command`` launcher execs its command in place, keeping pid and birth time."""
    if not isinstance(recorded, list) or not recorded or Path(str(recorded[0])).name != "env":
        return False
    remainder = recorded[1:]
    while remainder and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", str(remainder[0])):
        remainder = remainder[1:]
    return bool(remainder) and actual == remainder


def _identity_matches(identity: dict, app: dict) -> bool:
    try:
        pid = identity["pid"]
        if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
            return False
        actual = _process_identity(pid)
        recorded = identity["process_command"]
        if {**actual, "process_command": recorded, "cwd": identity["cwd"]} != identity or actual[
            "pgid"
        ] != app["pgid"]:
            return False
        if actual["pgid"] <= 1 or actual["pgid"] == os.getpgrp():
            return False
        # A foreground launcher can exec its server in a workspace subdirectory.
        # The owner token proves that transition; pid, birth time, and group still match.
        # When macOS hides the environment, retain the strict argv check.
        environment = psutil.Process(pid).environ()
        if environment:
            if environment.get("HARDCASE_OWNER_TOKEN") != app["owner_token"]:
                return False
            if actual["cwd"] != identity["cwd"]:
                base = Path(app["cwd"]).resolve()
                return Path(identity["cwd"]).resolve().is_relative_to(base) and Path(
                    actual["cwd"]
                ).resolve().is_relative_to(base)
            return True
        if actual["cwd"] != identity["cwd"]:
            return False
        return actual["process_command"] == recorded or _exec_equivalent(
            recorded, actual["process_command"]
        )
    except (KeyError, TypeError, ValueError, OSError, psutil.Error):
        return False


def _owned_members(app: dict) -> list[dict]:
    return [identity for identity in app.get("identities", []) if _identity_matches(identity, app)]


def _group_processes(app: dict) -> list[psutil.Process]:
    """Only enumerate an isolated group after at least one birth identity matches."""
    if not _owned_members(app):
        return []
    result = []
    for pid in process_table.group_pids(app["pgid"]):
        try:
            process = psutil.Process(pid)
            if process.status() != psutil.STATUS_ZOMBIE:
                result.append(process)
        except (OSError, psutil.Error):
            continue
    return result


def _remember_members(app: dict) -> None:
    identities = []
    for process in _group_processes(app):
        try:
            identities.append(_process_identity(process.pid))
        except (OSError, psutil.Error):
            continue
    if identities:
        app["identities"] = identities


class _UnsafeListenerError(ValueError):
    pass


def _owns_listener(app: dict) -> bool:
    """Reject exposed sockets on any owned port; verify the primary endpoint."""
    owns_capture_address = False
    for process in _group_processes(app):
        try:
            for connection in process.net_connections(kind="inet"):
                if connection.status == psutil.CONN_LISTEN:
                    host = connection.laddr.ip
                    port = connection.laddr.port
                    try:
                        address = ipaddress.ip_address(host)
                        address = getattr(address, "ipv4_mapped", None) or address
                        loopback = address.is_loopback
                    except ValueError:
                        loopback = False
                    if not loopback:
                        endpoint = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                        raise _UnsafeListenerError(
                            f"Owned app PID {process.pid} binds {endpoint}, which is not loopback. "
                            "Bind the generated server explicitly to 127.0.0.1."
                        )
                    # The runtime probes 127.0.0.1. An IPv6-only loopback server
                    # must not take credit for an unrelated IPv4 listener.
                    owns_capture_address |= port == app["port"] and str(address) == "127.0.0.1"
        except (OSError, psutil.Error):
            continue
    return owns_capture_address


def _natural_scroll(page) -> dict:
    """Reveal only what real viewport scrolling reveals, with finite limits.

    Wheel events drive the traversal. Normal scrollTo restores position without
    changing CSS, observer registrations, classes, opacity, or motion settings.
    """
    started = time.monotonic()
    deadline = started + SCROLL_BUDGET_SECONDS
    traversal_deadline = max(started, deadline - SCROLL_RESTORE_RESERVE_SECONDS)
    original = state = None
    moved = False
    result = {
        "method": "wheel",
        "step_viewport_fraction": 0.75,
        "steps": 0,
        "max_steps": SCROLL_MAX_STEPS,
        "budget_seconds": SCROLL_BUDGET_SECONDS,
        "settle_ms": SCROLL_SETTLE_MS,
        "height_cap_px": MAX_PAGE_HEIGHT,
        "max_scroll_y": 0,
        "reached_bottom": False,
        "restored": False,
        "stop_reason": "error",
        "limits_reached": [],
    }

    def measure() -> dict:
        return page.evaluate("""() => ({
            x: window.scrollX, y: window.scrollY,
            viewport_height: window.innerHeight,
            document_height: Math.max(
                document.scrollingElement?.scrollHeight || 0,
                document.documentElement.scrollHeight, document.body?.scrollHeight || 0,
                window.innerHeight
            )
        })""")

    def settle(until: float) -> None:
        milliseconds = min(SCROLL_SETTLE_MS, max(0, int((until - time.monotonic()) * 1000)))
        if milliseconds:
            page.wait_for_timeout(milliseconds)

    def scroll_to(position: dict) -> None:
        page.evaluate("({x, y}) => window.scrollTo(x, y)", position)

    try:
        state = measure()
        original = {"x": state["x"], "y": state["y"]}
        result.update(
            initial_position=original,
            viewport_height=state["viewport_height"],
            document_height_initial=state["document_height"],
            max_scroll_y=state["y"],
        )
        if state["y"] != 0:
            moved = True
            scroll_to({"x": original["x"], "y": 0})
            settle(traversal_deadline)
            state = measure()
        while True:
            viewport_height = max(1, int(state["viewport_height"]))
            capped_bottom = max(0, min(state["document_height"], MAX_PAGE_HEIGHT) - viewport_height)
            result["max_scroll_y"] = max(result["max_scroll_y"], state["y"])
            if state["y"] >= capped_bottom - 1:
                if state["document_height"] > MAX_PAGE_HEIGHT:
                    result["stop_reason"] = "height_cap"
                else:
                    result.update(stop_reason="bottom", reached_bottom=True)
                break
            if result["steps"] >= SCROLL_MAX_STEPS:
                result["stop_reason"] = "step_limit"
                break
            if time.monotonic() >= traversal_deadline:
                result["stop_reason"] = "time_budget"
                break
            distance = min(max(1, int(viewport_height * 0.75)), capped_bottom - state["y"])
            previous_y = state["y"]
            moved = True
            page.mouse.wheel(0, distance)
            result["steps"] += 1
            settle(traversal_deadline)
            state = measure()
            if state["y"] <= previous_y + 0.5:
                result["stop_reason"] = "stalled"
                break
        result["document_height_traversed"] = state["document_height"]
        if result["stop_reason"] in {"height_cap", "step_limit", "time_budget", "stalled"}:
            result["limits_reached"].append(result["stop_reason"])
    except Exception as exc:
        result.update(stop_reason="error", error=f"{type(exc).__name__}: {exc}"[:2000])
    finally:
        if original is not None:
            try:
                if moved:
                    scroll_to(original)
                    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                    if remaining_ms:
                        try:
                            page.wait_for_function(
                                "({x, y}) => Math.abs(window.scrollX - x) <= 1 && Math.abs(window.scrollY - y) <= 1",
                                arg=original,
                                timeout=min(1000, remaining_ms),
                            )
                        except Exception as exc:
                            result["restore_wait_error"] = f"{type(exc).__name__}: {exc}"[:2000]
                    settle(deadline)
                final = measure()
                result.update(
                    final_position={"x": final["x"], "y": final["y"]},
                    document_height_final=final["document_height"],
                    restored=abs(final["x"] - original["x"]) <= 1
                    and abs(final["y"] - original["y"]) <= 1,
                )
            except Exception as exc:
                result["restore_error"] = f"{type(exc).__name__}: {exc}"[:2000]
    result["duration_seconds"] = round(time.monotonic() - started, 3)
    return result


class Runtime:
    def __init__(self, store, artifact_origin: str = "http://127.0.0.1:8421"):
        origin = urlsplit(artifact_origin)
        if (
            origin.scheme != "http"
            or origin.hostname not in {"127.0.0.1", "localhost", "::1"}
            or origin.path not in {"", "/"}
            or origin.username
            or origin.password
            or origin.query
            or origin.fragment
        ):
            raise ValueError("artifact_origin must be a loopback HTTP origin")
        self.store = store
        self.artifact_origin = artifact_origin.rstrip("/")
        self._processes: dict[str, subprocess.Popen | None] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()

    def _lock(self, run_id: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(run_id, threading.RLock())

    def _save_app(self, run_id: str, app: dict) -> dict:
        self.store.update_run(run_id, app=app)
        return app

    def _output_case(self, run: dict) -> dict:
        snapshot = run.get("case_snapshot")
        if isinstance(snapshot, dict):
            return snapshot
        try:
            case = self.store.case(run["case_id"])
        except (KeyError, ValueError, OSError):
            return {}
        return case if isinstance(case, dict) else {}

    def _resolve_output(self, run_id: str, run: dict) -> dict:
        case = {} if run.get("status") in ACTIVE_STATUSES else self._output_case(run)
        return resolve_output(
            Path(self.store.run_dir(run_id)), run, case, manifest_loader=load_app_manifest
        )

    def _artifact_url(self, run_id: str, artifact: dict) -> str:
        path = str(artifact.get("path", ""))
        relative = Path(path)
        if not path or relative.is_absolute() or ".." in relative.parts or "\\" in path:
            raise ValueError("Saved output path must remain inside its archive")
        return f"{self.artifact_origin}/artifacts/{quote(run_id, safe='')}/{quote(path, safe='/')}"

    def _app_environment(self, run_id: str, workspace: Path) -> dict[str, str]:
        """Strip model-provider credentials before launching a generated app."""
        run = self.store.run(run_id)
        options = (
            (run.get("profile") or {}).get("options")
            or (run.get("settings") or {}).get("options")
            or {}
        )
        excluded = {"API_KEY", "AWS_BEARER_TOKEN_BEDROCK", "HUGGINGFACEHUB_API_TOKEN"}
        for option in ("gateway_api_key_env", "api_key_env"):
            if isinstance(options.get(option), str):
                excluded.add(options[option])
        return {
            key: value
            for key, value in os.environ.items()
            if key not in excluded
            and not (key.upper().startswith(_MODEL_ENV_PREFIXES) and CREDENTIAL_ENV.search(key))
        }

    def _restore_dependencies(self, run_id: str, workspace: Path) -> list[dict]:
        """Reinstall dependency trees that episode cleanup removed.

        Uses the project's saved lockfile and package manager. Like starting the
        app itself, this executes trusted local tooling, not a sandbox.
        """
        plan = restore_plan(workspace, self.store.run(run_id).get("workspace_cleanup"))
        if not plan:
            return []
        log_path = Path(self.store.run_dir(run_id)).resolve() / "app.log"
        if log_path.is_symlink():
            raise ValueError("App log path must not be a symlink")
        environment = self._app_environment(run_id, workspace)
        records = []
        for step in plan:
            argv, started = step["argv"], time.monotonic()
            with log_path.open("ab") as log:
                log.write(
                    f"\n[hardcase] Restoring removed dependencies: {shlex.join(argv)} "
                    f"(cwd {step['cwd']})\n".encode()
                )
                log.flush()
                try:
                    process = subprocess.Popen(
                        argv,
                        cwd=step["cwd"],
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        shell=False,
                        start_new_session=True,
                        close_fds=True,
                    )
                except FileNotFoundError as error:
                    raise RuntimeError(
                        f"Restoring removed dependencies requires {argv[0]} on PATH"
                    ) from error
                try:
                    exit_code = process.wait(timeout=DEPENDENCY_RESTORE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=5)
                    raise RuntimeError(
                        f"Dependency restore timed out after {DEPENDENCY_RESTORE_TIMEOUT:.0f}s: "
                        + shlex.join(argv)
                    ) from None
            records.append(
                {
                    "argv": argv,
                    "cwd": step["cwd"],
                    "exit_code": exit_code,
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "restored_at": utc_now(),
                }
            )
            if exit_code != 0:
                raise RuntimeError(
                    f"Dependency restore failed (exit {exit_code}): {shlex.join(argv)}\n"
                    + self._log_tail(run_id)
                )
        return records

    def _log_tail(self, run_id: str) -> str:
        path = Path(self.store.run_dir(run_id)) / "app.log"
        try:
            if path.is_symlink():
                return "App log is a symlink and was not read."
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                length = stream.tell()
                stream.seek(max(0, length - MAX_ERROR))
                return stream.read(MAX_ERROR).decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _recover(self, run_id: str, app: dict) -> bool:
        if not app.get("owner_token") or (
            not _owned_members(app) and not self._refresh_live_owner(run_id, app)
        ):
            return False
        self._processes.setdefault(run_id, None)
        return True

    def _refresh_live_owner(self, run_id: str, app: dict) -> bool:
        """Observe launcher execs while our unreaped child handle still proves ownership."""
        process = self._processes.get(run_id)
        if process is None or process.poll() is not None:
            return False
        try:
            original = next(item for item in app["identities"] if item["pid"] == process.pid)
            actual = _process_identity(process.pid)
            environment = psutil.Process(process.pid).environ()
            if environment and environment.get("HARDCASE_OWNER_TOKEN") != app["owner_token"]:
                return False
            base = Path(app["cwd"]).resolve()
            if (
                actual["create_time"] != original["create_time"]
                or actual["pgid"] != original["pgid"]
                or actual["pgid"] != app["pgid"]
                or actual["pgid"] <= 1
                or actual["pgid"] == os.getpgrp()
                or not Path(original["cwd"]).resolve().is_relative_to(base)
                or not Path(actual["cwd"]).resolve().is_relative_to(base)
            ):
                return False
            app["identities"] = [
                actual if item["pid"] == process.pid else item for item in app["identities"]
            ]
            return True
        except (KeyError, TypeError, ValueError, OSError, psutil.Error, StopIteration):
            return False

    def _terminate(self, run_id: str, app: dict) -> bool:
        if not _owned_members(app):
            return False
        try:
            os.killpg(app["pgid"], signal.SIGTERM)
        except ProcessLookupError:
            return True
        process = self._processes.get(run_id)
        deadline = time.monotonic() + STOP_TIMEOUT
        delay = STOP_POLL_SECONDS
        while time.monotonic() < deadline:
            if process is not None:
                process.poll()  # Reap a child before checking for remaining members.
            if not _group_processes(app):
                return True
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
            delay = min(delay * 2, STOP_POLL_MAX_SECONDS)
        if _owned_members(app):
            try:
                os.killpg(app["pgid"], signal.SIGKILL)
            except ProcessLookupError:
                return True
        if process is not None:
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                return False
        deadline = time.monotonic() + 1
        delay = STOP_POLL_SECONDS
        while time.monotonic() < deadline:
            if not _group_processes(app):
                return True
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
            delay = min(delay * 2, STOP_POLL_MAX_SECONDS)
        return False

    def _wait_ready(self, run_id: str, app: dict) -> dict:
        started = time.monotonic()
        deadline = started + READY_TIMEOUT
        last_error = "No HTTP response"
        while time.monotonic() < deadline:
            process = self._processes.get(run_id)
            if process is not None:
                return_code = process.poll()
                if return_code is not None and not _owned_members(app):
                    last_error = f"App process exited with code {return_code}"
                    break
            if not _owned_members(app) and not self._refresh_live_owner(run_id, app):
                last_error = "App process identity no longer matches this run"
                break
            _remember_members(app)
            try:
                # Reject an exposed socket even while its HTTP handler is still
                # starting or returns a non-success response.
                _owns_listener(app)
                status = _http_status(app["url"], min(1.0, max(0.01, deadline - time.monotonic())))
                if 200 <= status < 400:
                    if _owns_listener(app):
                        app.update(
                            status="running", ready_at=utc_now(), http_status=status, error=None
                        )
                        return self._save_app(run_id, app)
                    last_error = f"HTTP {status} came from a listener not owned by this run"
                else:
                    last_error = f"HTTP {status} from {app['url']}"
            except _UnsafeListenerError as exc:
                last_error = str(exc)
                break
            except (OSError, URLError, TimeoutError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            now = time.monotonic()
            slow = now - started >= READY_SLOW_POLL_AFTER_SECONDS
            poll = READY_SLOW_POLL_SECONDS if slow else READY_POLL_SECONDS
            time.sleep(min(poll, max(0, deadline - now)))
        stopped = self._terminate(run_id, app)
        detail = self._log_tail(run_id)
        error = f"App did not become ready: {last_error}"[:MAX_ERROR]
        log_budget = MAX_ERROR - len(error) - 1
        if detail and log_budget > 0:
            error += "\n" + detail[-log_budget:]
        app.update(
            status="failed",
            failed_at=utc_now(),
            error=error,
            cleanup_complete=stopped or not _owned_members(app),
        )
        return self._save_app(run_id, app)

    def start(self, run_id: str) -> dict:
        with self._lock(run_id), self.store.published.pin(run_id):
            run = self.store.run(run_id)
            output = self._resolve_output(run_id, run)
            if output["kind"] == "pending":
                return {"status": "pending", "kind": "pending", "message": output["reason"]}
            if output["kind"] in {"page", "image"} and output["artifact"] is not None:
                # A legacy Start request is also a read-only static-open route.
                # Do not recover, replace, or rewrite any historical app record.
                return {
                    "status": "static",
                    "kind": output["kind"],
                    "url": self._artifact_url(run_id, output["artifact"]),
                    "message": output["reason"],
                    "warnings": output["warnings"],
                }
            previous = dict(run.get("app") or {})
            if self._recover(run_id, previous):
                if previous.get("kind") != "terminal":
                    return self._wait_ready(run_id, previous)
                if not self._terminate(run_id, previous):
                    previous.update(
                        status="failed",
                        error="Previous terminal capture process could not be stopped",
                    )
                    return self._save_app(run_id, previous)
            if previous.get("status") in {"starting", "running"} and previous.get("pid"):
                # Never adopt a port alone, or kill a PID whose identity changed.
                previous.update(
                    status="failed",
                    error="Saved app process is gone or its ownership cannot be verified; no process was signalled.",
                )
                self._save_app(run_id, previous)
            app: dict = {"status": "failed", "started_at": utc_now()}
            try:
                run_dir = Path(self.store.run_dir(run_id)).resolve()
                workspace = (run_dir / "workspace").resolve()
                if (
                    (run_dir / "workspace").is_symlink()
                    or not workspace.is_relative_to(run_dir)
                    or not workspace.is_dir()
                ):
                    raise ValueError("Run workspace must be a real directory confined to the run")
                manifest = output["launch"]
                if not manifest:
                    detail = "; ".join([output["reason"], *output["warnings"]])
                    raise ValueError(detail)
                cwd = Path(manifest["cwd"]).resolve()
                if not cwd.is_dir() or not cwd.is_relative_to(workspace):
                    raise ValueError("App cwd must be a directory inside this run's workspace")
                command = manifest["command"]
                if (
                    not isinstance(command, list)
                    or not command
                    or not all(isinstance(arg, str) and "\x00" not in arg for arg in command)
                    or not command[0]
                ):
                    raise ValueError("App command must be a nonempty argv array of strings")
                app.update(
                    kind=manifest["kind"],
                    command=command,
                    cwd=str(cwd),
                    source=manifest.get("source"),
                )
                if manifest["kind"] == "terminal":
                    app.update(
                        status="terminal",
                        message="Interactive terminal app. Run this argv in the displayed workspace; no browser process was started.",
                    )
                    return self._save_app(run_id, app)
                if manifest["kind"] != "web":
                    raise ValueError(f"Unsupported app kind: {manifest['kind']}")
                restored = self._restore_dependencies(run_id, workspace)
                if restored:
                    app["dependency_restore"] = restored
                requested_port = manifest.get("port", 0)
                if (
                    not isinstance(requested_port, int)
                    or isinstance(requested_port, bool)
                    or not 0 <= requested_port <= 65535
                ):
                    raise ValueError("App port must be an integer from 0 through 65535")
                # A fixed-port command cannot be silently moved: it may ignore PORT.
                port = _free_port(0 if any("{port}" in arg for arg in command) else requested_port)
                argv = [arg.replace("{port}", str(port)) for arg in command]
                owner_token = secrets.token_hex(24)
                environment = {
                    **self._app_environment(run_id, workspace),
                    "PORT": str(port),
                    "HARDCASE_PORT": str(port),
                    "HOST": "127.0.0.1",
                    "HARDCASE_HOST": "127.0.0.1",
                    "HARDCASE_RUN_ID": run_id,
                    "HARDCASE_OWNER_TOKEN": owner_token,
                }
                environment[manifest.get("port_env", "PORT")] = str(port)
                log_path = run_dir / "app.log"
                if log_path.is_symlink():
                    raise ValueError("App log path must not be a symlink")
                with log_path.open("ab") as log:
                    process = subprocess.Popen(
                        argv,
                        cwd=str(cwd),
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        shell=False,
                        start_new_session=True,
                        close_fds=True,
                    )
                self._processes[run_id] = process
                app.update(
                    status="starting",
                    command=argv,
                    port=port,
                    url=f"http://127.0.0.1:{port}",
                    pid=process.pid,
                    pgid=process.pid,
                    owner_token=owner_token,
                    log_path="app.log",
                )
                try:
                    app["identities"] = [_process_identity(process.pid)]
                except (OSError, psutil.Error):
                    return_code = process.poll()
                    if return_code is None:
                        process.terminate()
                        try:
                            process.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=1)
                    raise RuntimeError(
                        f"App exited before its process identity could be recorded (exit code {return_code}).\n{self._log_tail(run_id)}"
                    )
                self._save_app(run_id, app)
                return self._wait_ready(run_id, app)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, psutil.Error) as exc:
                if app.get("identities"):
                    self._terminate(run_id, app)
                app.update(
                    status="failed",
                    failed_at=utc_now(),
                    error=f"{type(exc).__name__}: {exc}"[-MAX_ERROR:],
                )
                return self._save_app(run_id, app)

    def stop(self, run_id: str) -> dict:
        with self._lock(run_id), self.store.published.pin(run_id):
            app = dict(self.store.run(run_id).get("app") or {})
            if self._recover(run_id, app):
                if not self._terminate(run_id, app):
                    app.update(
                        status="failed",
                        error="Owned app process group did not stop within the shutdown deadline",
                    )
                    return self._save_app(run_id, app)
            elif app.get("pid") and app.get("status") in APP_BUSY_STATUSES:
                app.update(
                    status="failed",
                    error="App process ownership could not be verified; no process was signalled.",
                )
                return self._save_app(run_id, app)
            self._processes.pop(run_id, None)
            app.update(status="stopped", stopped_at=utc_now(), error=None)
            return self._save_app(run_id, app)

    @contextmanager
    def opened(self, run_id: str, start_app: bool) -> Iterator[str | None]:
        """Yield the address of a run's real page, or None when it has no page to open.

        Saved pages open from the read-only artifact origin. A web app runs only with `start_app`,
        and stops afterward unless it was already running.
        """
        with self.store.published.pin(run_id):
            run = self.store.run(run_id)
            output = self._resolve_output(run_id, run)
            if output["kind"] == "page" and output["artifact"] is not None:
                yield self._artifact_url(run_id, output["artifact"])
            elif output["kind"] == "web" and start_app:
                already_running = self._recover(run_id, dict(run.get("app") or {}))
                app = self.start(run_id)
                try:
                    if app.get("status") != "running":
                        raise ValueError(app.get("error") or "The app did not start")
                    yield f"http://127.0.0.1:{app['port']}"
                finally:
                    if not already_running:
                        self.stop(run_id)
            else:
                yield None

    def _capture_target(
        self, run_id: str, run: dict, output: dict | None = None
    ) -> tuple[str, str]:
        app = dict(run.get("app") or {})
        if app.get("status") == "running":
            if not self._recover(run_id, app):
                raise ValueError(
                    "Running app ownership or listener cannot be verified; start the app again before capture"
                )
            try:
                owned_listener = _owns_listener(app)
            except _UnsafeListenerError as exc:
                stopped = self._terminate(run_id, app)
                app.update(
                    status="failed",
                    failed_at=utc_now(),
                    error=str(exc),
                    cleanup_complete=stopped or not _owned_members(app),
                )
                self._save_app(run_id, app)
                raise
            if not owned_listener:
                raise ValueError(
                    "Running app ownership or listener cannot be verified; start the app again before capture"
                )
            # Reconstruct rather than trusting a URL persisted by generated code.
            port = app.get("port")
            if not isinstance(port, int) or not 1 <= port <= 65535:
                raise ValueError("Running app has an invalid port")
            return f"http://127.0.0.1:{port}", "app"
        output = output if output is not None else self._resolve_output(run_id, run)
        if output["artifact"] is not None:
            return self._artifact_url(run_id, output["artifact"]), "artifact"
        if output["kind"] == "web" and output["launch"]:
            if output["source"] == INFERRED_VITE_SOURCE:
                raise ValueError(
                    "Use Start app explicitly before capturing this inferred Vite frontend"
                )
            raise ValueError(
                "Start the configured web app before capture; no runnable saved page or image is available"
            )
        raise ValueError(output["reason"])

    def capture(self, run_id: str, *, video_seconds: float | None = None) -> dict:
        with self._lock(run_id), self.store.published.pin(run_id):
            run = self.store.run(run_id)
            active = run.get("status") in ACTIVE_STATUSES
            case = {} if active else self._output_case(run)
            if video_seconds is None:
                capture_settings = case.get("capture")
                if capture_settings is None:
                    capture_settings = {}
                if not isinstance(capture_settings, dict):
                    raise ValueError("Case capture settings must be an object")
                video_seconds = capture_settings.get("video_seconds", 0)
            requested_video_seconds = validate_video_seconds(video_seconds)
            if active:
                raise ValueError(
                    "Run is still queued or running; wait for completion before capture"
                )
            check = {
                "id": secrets.token_hex(8),
                "checked_at": utc_now(),
                "status": "failed",
                "scope": "browser_health_only",
            }
            started = time.monotonic()
            evidence = None
            video_evidence = None
            terminal_evidence = []
            if requested_video_seconds:
                check["video"] = {
                    "status": "failed",
                    "requested_seconds": requested_video_seconds,
                    "error": "Capture did not reach video recording",
                }
            try:
                run_dir = Path(self.store.run_dir(run_id)).resolve()
                output = resolve_output(run_dir, run, case, manifest_loader=load_app_manifest)
                evidence_dir = run_dir / "evidence"
                if evidence_dir.is_symlink():
                    raise ValueError("Evidence directory must not be a symlink")
                evidence_dir.mkdir(exist_ok=True)
                filename = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + f"-{check['id']}.png"
                target = evidence_dir / filename
                video_id = secrets.token_hex(8)
                video_filename = f"{target.stem}-{video_id}.webm"
                video_target = evidence_dir / video_filename
                manifest = output["launch"]
                terminal_check = None
                if manifest and manifest.get("kind") == "terminal":
                    terminal_check, terminal_evidence = self._capture_terminal(
                        run_id, manifest, target.with_suffix("")
                    )
                    url = terminal_check["render_url"]
                    source = "terminal"
                else:
                    url, source = self._capture_target(run_id, run, output)
                check.update(url=url, source=source)
                if requested_video_seconds:
                    check.update(
                        self._capture_page(
                            url,
                            target,
                            video_seconds=requested_video_seconds,
                            video_target=video_target,
                        )
                    )
                else:
                    # Existing still-only integrations and two-argument mocks
                    # retain their previous call contract.
                    check.update(self._capture_page(url, target))
                if output["warnings"]:
                    check["warnings"] = [*output["warnings"], *(check.get("warnings") or [])]
                if terminal_check is not None:
                    check["terminal"] = terminal_check
                    if (
                        terminal_check["exit_code"] not in (None, 0)
                        or not terminal_check["cleanup_complete"]
                        or not terminal_check["screen_nonempty"]
                    ):
                        check["status"] = "failed"
                content = target.read_bytes()
                evidence = {
                    "id": check["id"],
                    "path": f"evidence/{filename}",
                    "name": filename,
                    "kind": "image",
                    "mime": "image/png",
                    "size": len(content),
                    "url": f"{self.artifact_origin}/evidence/{quote(run_id, safe='')}/{filename}",
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "created_at": check["checked_at"],
                }
                check["evidence_id"] = evidence["id"]
                video = check.get("video") or {}
                if requested_video_seconds and video.get("status") == "passed":
                    try:
                        video_bytes, _ = read_artifact(
                            evidence_dir, video_filename, limit=MAX_VIDEO_BYTES
                        )
                        digest = hashlib.sha256(video_bytes).hexdigest()
                        if digest != video.get("sha256") or len(video_bytes) != video.get("size"):
                            raise ValueError("Finalized video changed before archival")
                        video_evidence = {
                            "id": video_id,
                            "path": f"evidence/{video_filename}",
                            "name": video_filename,
                            "kind": "video",
                            "mime": "video/webm",
                            "size": len(video_bytes),
                            "url": f"{self.artifact_origin}/evidence/{quote(run_id, safe='')}/{video_filename}",
                            "sha256": digest,
                            "created_at": video.get("started_at", check["checked_at"]),
                            "duration_seconds": video["duration_seconds"],
                            "poster_id": evidence["id"],
                            "width": video["width"],
                            "height": video["height"],
                        }
                        check["video_evidence_id"] = video_id
                    except Exception as exc:
                        video.update(
                            status="failed",
                            error=f"Video archival failed: {type(exc).__name__}: {exc}"[
                                -MAX_ERROR:
                            ],
                        )
                if (
                    requested_video_seconds
                    and video.get("status") != "passed"
                    and check["status"] == "passed"
                ):
                    check["status"] = "partial"
            except ImportError as exc:
                check.update(
                    status="unavailable",
                    error=f"Browser capture unavailable: {type(exc).__name__}: {exc}. Install the capture dependencies (playwright, pyte) and a Chromium browser.",
                )
            except Exception as exc:
                check.update(status="failed", error=f"{type(exc).__name__}: {exc}"[-MAX_ERROR:])
            check["duration_seconds"] = round(time.monotonic() - started, 3)
            # Refresh so a concurrent worker's validation fields are not replaced
            # by the snapshot taken before browser navigation.
            current = self.store.run(run_id)
            validation = dict(current.get("validation") or {})
            validation["browser_checks"] = [*(validation.get("browser_checks") or []), check]
            records = list(current.get("evidence") or [])
            records.extend(terminal_evidence)
            if evidence is not None:
                records.append(evidence)
            if video_evidence is not None:
                records.append(video_evidence)
            return self.store.update_run(run_id, validation=validation, evidence=records)

    def _capture_terminal(self, run_id: str, manifest: dict, base: Path) -> tuple[dict, list[dict]]:
        import pyte

        workspace = (Path(self.store.run_dir(run_id)).resolve() / "workspace").resolve()
        run_dir = Path(self.store.run_dir(run_id)).resolve()
        cwd = Path(manifest["cwd"]).resolve()
        if (
            (run_dir / "workspace").is_symlink()
            or not workspace.is_relative_to(run_dir)
            or not cwd.is_dir()
            or not cwd.is_relative_to(workspace)
        ):
            raise ValueError("Terminal cwd must be a directory inside this run's workspace")
        command = manifest["command"]
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and "\x00" not in arg for arg in command)
            or not command[0]
        ):
            raise ValueError("Terminal command must be a nonempty argv array of strings")
        restored = self._restore_dependencies(run_id, workspace)
        screen = pyte.Screen(100, 32)
        stream = pyte.ByteStream(screen)
        raw = bytearray()
        master = slave = None
        process = None
        state = {
            "kind": "terminal",
            "status": "capturing",
            "command": command,
            "cwd": str(cwd),
            "owner_token": secrets.token_hex(24),
        }
        if restored:
            state["dependency_restore"] = restored
        started = time.monotonic()
        exit_code = None
        cleanup_complete = False
        try:
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 100, 0, 0))
            environment = {
                **self._app_environment(run_id, workspace),
                "TERM": "xterm-256color",
                "COLORTERM": "truecolor",
                "COLUMNS": "100",
                "LINES": "32",
                "HARDCASE_RUN_ID": run_id,
                "HARDCASE_OWNER_TOKEN": state["owner_token"],
            }
            environment.pop("NO_COLOR", None)
            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                env=environment,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                shell=False,
                start_new_session=True,
                close_fds=True,
            )
            self._processes[run_id] = process
            os.close(slave)
            slave = None
            state.update(
                pid=process.pid, pgid=process.pid, identities=[_process_identity(process.pid)]
            )
            self._save_app(run_id, state)
            deadline = started + TERMINAL_CAPTURE_SECONDS
            remembered_at = None
            while time.monotonic() < deadline and len(raw) < TERMINAL_MAX_BYTES:
                # Output can arrive many times per second. Group membership does not need to.
                now = time.monotonic()
                if remembered_at is None or now - remembered_at >= TERMINAL_MEMBER_SCAN_SECONDS:
                    _remember_members(state)
                    remembered_at = now
                ready, _, _ = select.select(
                    [master], [], [], min(0.15, max(0, deadline - time.monotonic()))
                )
                if ready:
                    try:
                        chunk = os.read(master, min(65536, TERMINAL_MAX_BYTES - len(raw)))
                    except OSError as exc:
                        if exc.errno == 5:  # Linux PTYs report EIO after the slave exits.
                            break
                        raise
                    if not chunk:
                        break
                    raw.extend(chunk)
                    stream.feed(chunk)
                elif process.poll() is not None:
                    break
            exit_code = process.poll()
        finally:
            if state.get("identities"):
                cleanup_complete = self._terminate(run_id, state) or not _owned_members(state)
            elif process is not None:
                if process.poll() is not None:
                    cleanup_complete = True
                else:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                        cleanup_complete = True
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=1)
                        cleanup_complete = True
            for descriptor in (slave, master):
                if descriptor is not None:
                    os.close(descriptor)
            state.update(
                status="terminal" if cleanup_complete else "failed",
                cleanup_complete=cleanup_complete,
            )
            self._save_app(run_id, state)
            if cleanup_complete:
                self._processes.pop(run_id, None)
        # Freeze the screen from actual output before shutdown can clear a TUI.
        transcript_path = base.with_suffix(".ansi.txt")
        html_path = base.with_suffix(".html")
        transcript_path.write_bytes(raw)
        html_path.write_text(_terminal_html(screen), encoding="utf-8")
        metadata = []
        for path, mime, kind in (
            (transcript_path, "text/plain", "text"),
            (html_path, "text/html", "html"),
        ):
            content = path.read_bytes()
            metadata.append(
                {
                    "id": secrets.token_hex(8),
                    "path": f"evidence/{path.name}",
                    "name": path.name,
                    "kind": kind,
                    "mime": mime,
                    "size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "url": f"{self.artifact_origin}/evidence/{quote(run_id, safe='')}/{path.name}",
                    "created_at": utc_now(),
                }
            )
        return {
            "command": command,
            "columns": 100,
            "rows": 32,
            "exit_code": exit_code,
            "capture_seconds": round(time.monotonic() - started, 3),
            "max_seconds": TERMINAL_CAPTURE_SECONDS,
            "transcript_bytes": len(raw),
            "output_truncated": len(raw) >= TERMINAL_MAX_BYTES,
            "cleanup_complete": cleanup_complete,
            "screen_nonempty": any(line.strip() for line in screen.display),
            "render_url": metadata[1]["url"],
            "transcript_evidence_id": metadata[0]["id"],
            "interaction_verified": False,
            "note": "Actual terminal rendering; mouse interactions not verified.",
        }, metadata

    @staticmethod
    def _capture_page(
        url: str, target: Path, *, video_seconds: float = 0, video_target: Path | None = None
    ) -> dict:
        video_seconds = validate_video_seconds(video_seconds)
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright

        errors: list[str] = []
        page_errors: list[str] = []
        http_errors: list[dict] = []
        request_errors: list[dict] = []
        warnings: list[str] = []

        def remember(items: list, item) -> None:
            if len(items) < 100:
                items.append(item)

        with sync_playwright() as playwright:
            browser = context = page = None
            try:
                browser = playwright.chromium.connect_over_cdp(cdp_url(), timeout=15_000)
                context = browser.new_context(
                    viewport={"width": 1440, "height": 1000},
                    device_scale_factor=1,
                    accept_downloads=False,
                    service_workers="block",
                )
                page = context.new_page()
                page.on(
                    "console",
                    lambda message: (
                        remember(errors, message.text[:2000]) if message.type == "error" else None
                    ),
                )
                page.on("pageerror", lambda error: remember(page_errors, str(error)[:2000]))
                page.on(
                    "response",
                    lambda response: (
                        remember(
                            http_errors, {"url": response.url[:2000], "status": response.status}
                        )
                        if response.status >= 400
                        else None
                    ),
                )
                page.on(
                    "requestfailed",
                    lambda request: remember(
                        request_errors,
                        {"url": request.url[:2000], "error": str(request.failure)[:2000]},
                    ),
                )
                allowed = urlsplit(url)

                def local_navigation(route):
                    parsed = urlsplit(route.request.url)
                    if route.request.is_navigation_request() and (
                        parsed.scheme,
                        parsed.hostname,
                        parsed.port,
                    ) != (allowed.scheme, allowed.hostname, allowed.port):
                        remember(
                            warnings,
                            f"Blocked navigation outside capture origin: {route.request.url[:1000]}",
                        )
                        route.abort()
                    else:
                        route.continue_()

                context.route("**/*", local_navigation)
                response = page.goto(url, wait_until="domcontentloaded", timeout=15_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=2000)
                except PlaywrightTimeoutError:
                    warnings.append("Network did not become idle within 2 seconds")
                scroll = _natural_scroll(page)
                if scroll["stop_reason"] != "bottom":
                    warnings.append(f"Natural scroll stopped: {scroll['stop_reason']}")
                if not scroll["restored"]:
                    warnings.append("Natural scroll could not restore the original position")
                try:
                    page.wait_for_function(
                        "Array.from(document.images).every(image => image.complete)", timeout=3000
                    )
                except PlaywrightTimeoutError:
                    warnings.append("Some images were still loading after 3 seconds")
                metrics = page.evaluate("""() => ({
                    ready_state: document.readyState,
                    svg_document: document.documentElement.tagName.toLowerCase() === 'svg',
                    width: Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0),
                    height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0),
                    images: {
                        total: document.images.length,
                        complete: [...document.images].filter(i => i.complete).length,
                        loaded: [...document.images].filter(i => i.complete && i.naturalWidth > 0).length,
                        broken: [...document.images].filter(i => i.complete && i.naturalWidth === 0).length,
                        pending: [...document.images].filter(i => !i.complete).length
                    }
                })""")
                scroll["document_height_after_loading"] = metrics["height"]
                if (
                    scroll["reached_bottom"]
                    and scroll["max_scroll_y"] + scroll.get("viewport_height", 0)
                    < metrics["height"] - 1
                ):
                    scroll["reached_bottom"] = False
                    scroll["limits_reached"].append("document_grew_after_scroll")
                    warnings.append(
                        "Document grew after natural scrolling; later content was not traversed"
                    )
                # Chromium's full-page screenshot hangs on a standalone SVG document; the viewport
                # shot already contains it.
                full_page = (
                    not metrics.get("svg_document")
                    and metrics["height"] <= MAX_PAGE_HEIGHT
                    and metrics["width"] <= 1440
                )
                page.screenshot(path=str(target), full_page=full_page, timeout=15_000)
                video = None
                if video_seconds:
                    if scroll["restored"]:
                        video = record_page_video(
                            page, video_target or target.with_suffix(".webm"), video_seconds
                        )
                    else:
                        video = {
                            "status": "failed",
                            "requested_seconds": video_seconds,
                            "error": "No video recorded because the page did not restore its scroll position",
                        }
                status = response.status if response is not None else None
                passed = (
                    status is not None
                    and 200 <= status < 400
                    and not errors
                    and not page_errors
                    and not http_errors
                    and not request_errors
                    and not metrics["images"]["broken"]
                    and not metrics["images"]["pending"]
                    and scroll["restored"]
                    and scroll["stop_reason"] != "error"
                )
                result = {
                    "status": "passed" if passed else "failed",
                    "http_status": status,
                    "title": page.title(),
                    "final_url": page.url,
                    "console_errors": errors,
                    "page_errors": page_errors,
                    "http_errors": http_errors,
                    "request_errors": request_errors,
                    "warnings": warnings,
                    "images": metrics["images"],
                    "ready_state": metrics["ready_state"],
                    "viewport": {"width": 1440, "height": 1000},
                    "page_dimensions": {"width": metrics["width"], "height": metrics["height"]},
                    "screenshot_truncated": not full_page,
                    "scroll": scroll,
                }
                if video is not None:
                    result["video"] = video
                    if passed and video["status"] != "passed":
                        result["status"] = "partial"
                return result
            finally:
                for resource in (page, context, browser):
                    if resource is not None:
                        try:
                            resource.close()
                        except Exception:
                            pass

    def shutdown(self) -> None:
        for run_id in list(self._processes):
            try:
                self.stop(run_id)
            except (OSError, ValueError, KeyError):
                # Shutdown must attempt every owned group even if one run's
                # persisted metadata is missing or another stop fails.
                continue
