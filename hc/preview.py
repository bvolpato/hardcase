"""Capture a saved HTML page without starting its app or allowing network access."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import mimetypes
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import zlib
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from .artifacts import MAX_FILE_SIZE, _png, read_artifact
from .outputs import resolve_output
from .schema import ACTIVE_STATUSES, CREDENTIAL_ENV, utc_now

ORIGIN = "http://127.0.0.1:8421"
CAPTURE_TIMEOUT = 35.0
LOCK_TIMEOUT = 120.0
MAX_REQUESTS = 256
MAX_ASSET_BYTES = 96 * 1024 * 1024
WARNINGS = [
    "This image shows the initial viewport of archived HTML. Network requests and live APIs were blocked.",
    "This capture does not verify application behavior or content beyond the initial viewport.",
]


def _target(store, run, case):
    output = resolve_output(store.run_dir(run["id"]), run, case, allow_root_resources=True)
    target = (output.get("artifact") or {}).get("path")
    if output["kind"] == "page":
        return target
    if (
        output["kind"] == "web"
        and target
        and case.get("data_scope") in {"none", "public"}
        and "internal-data" not in (case.get("tags") or [])
    ):
        artifact = PurePosixPath(target)
        if artifact.parent.name == "dist" and artifact.name.lower() == "index.html":
            return target
    return None


def _artifact_path(check, run_id):
    if check.get("source") != "artifact":
        return None
    if isinstance(check.get("artifact_path"), str):
        return check["artifact_path"]
    try:
        url = urlsplit(check.get("url") or "")
        if url.scheme not in {"http", "https"} or url.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            return None
        parts = [unquote(part) for part in url.path.split("/") if part]
        if parts[:2] == ["artifacts", run_id]:
            return "/".join(parts[2:])
    except (TypeError, ValueError):
        pass
    return None


def _has_capture(store, run, target):
    evidence = {item.get("id"): item for item in run.get("evidence") or []}
    for check in (run.get("validation") or {}).get("browser_checks") or []:
        if (
            not isinstance(check, dict)
            or check.get("status") not in {"passed", "partial"}
            or _artifact_path(check, run["id"]) != target
        ):
            continue
        image = evidence.get(check.get("evidence_id") or check.get("id"))
        if not isinstance(image, dict) or not str(image.get("mime", "")).startswith("image/"):
            continue
        relative = str(image.get("path") or "").removeprefix("evidence/")
        try:
            content, _ = read_artifact(store.run_dir(run["id"]) / "evidence", relative)
            if image.get("mime") == "image/png":
                _png(content)
        except (OSError, ValueError, zlib.error):
            continue
        if image.get("sha256") == hashlib.sha256(content).hexdigest():
            return True
    return False


@contextmanager
def _capture_lock(store, should_stop):
    store.data.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(store.data / "preview.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    started = time.monotonic()
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if should_stop() or time.monotonic() - started > LOCK_TIMEOUT:
                    raise TimeoutError("The preview capture lock was not available")
                time.sleep(0.1)
        yield
    finally:
        os.close(descriptor)


def _sandbox():
    if sys.platform == "darwin" and (executable := shutil.which("sandbox-exec")):
        # Chromium creates a local Unix-domain singleton socket at startup.
        # Permit local socket files while still denying every IP connection, so
        # the archived page cannot reach the network.
        profile = (
            "(version 1)(allow default)(deny network*)"
            "(allow network-bind (local unix-socket))"
            "(allow network-outbound (local unix-socket))"
        )
        return [executable, "-p", profile], None
    if sys.platform.startswith("linux") and (executable := shutil.which("unshare")):
        parent_netns = os.stat("/proc/self/ns/net").st_ino
        return [executable, "--user", "--map-root-user", "--net", "--"], parent_netns
    raise RuntimeError("No supported network sandbox is available")


def _sandboxed_capture(payload, should_stop):
    prefix, parent_netns = _sandbox()
    payload["parent_netns"] = parent_netns
    environment = {
        key: value for key, value in os.environ.items() if not CREDENTIAL_ENV.search(key)
    }
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    command = [*prefix, sys.executable, "-m", "hc.preview", "--render"]
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=environment,
        start_new_session=True,
    )
    deadline = time.monotonic() + CAPTURE_TIMEOUT
    data = json.dumps(payload).encode()
    try:
        while True:
            try:
                stdout, _ = process.communicate(data, timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                data = None
                if should_stop() or time.monotonic() >= deadline:
                    raise TimeoutError("The isolated browser did not finish in time")
        if process.returncode:
            raise RuntimeError(
                f"The network sandbox or browser exited with status {process.returncode}"
            )
        result = json.loads(stdout)
        if not isinstance(result, dict):
            raise RuntimeError("The isolated browser returned an invalid result")
        if result.get("error"):
            raise RuntimeError(
                f"The isolated browser could not capture the page: {result['error']}"
            )
        return result
    finally:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.communicate(timeout=2)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()


def _save_image(run_dir, capture_id, checked_at, content):
    if len(content) > MAX_FILE_SIZE:
        raise ValueError("The browser did not produce a bounded PNG image")
    _png(content)
    directory = run_dir / "evidence"
    if directory.is_symlink():
        raise ValueError("The evidence directory must not be a symlink")
    directory.mkdir(exist_ok=True)
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + f"-{capture_id}.png"
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(
            name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
    finally:
        os.close(parent)
    return {
        "id": capture_id,
        "path": f"evidence/{name}",
        "name": name,
        "kind": "image",
        "mime": "image/png",
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "created_at": checked_at,
    }


def _capture(store, run, target, should_stop):
    capture_id, checked_at = secrets.token_hex(8), utc_now()
    check = {
        "id": capture_id,
        "checked_at": checked_at,
        "status": "unavailable",
        "scope": "offline_initial_view_only",
        "source": "artifact",
        "artifact_path": target,
        "url": f"{ORIGIN}/artifacts/{quote(run['id'], safe='')}/{quote(target, safe='/')}",
        "warnings": list(WARNINGS),
    }
    started = time.monotonic()
    image = None
    try:
        artifacts = {
            entry["path"]: entry["sha256"]
            for entry in run.get("artifacts") or []
            if isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and isinstance(entry.get("sha256"), str)
        }
        if target not in artifacts:
            raise ValueError("The selected HTML is not registered with a SHA-256 digest")
        run_dir = store.run_dir(run["id"])
        with tempfile.TemporaryDirectory(prefix="hardcase-preview-") as temporary:
            screenshot = Path(temporary) / "preview.png"
            result = _sandboxed_capture(
                {
                    "archive": str(run_dir / "artifacts"),
                    "run_id": run["id"],
                    "target": target,
                    "artifacts": artifacts,
                    "screenshot": str(screenshot),
                },
                should_stop,
            )
            image = _save_image(run_dir, capture_id, checked_at, screenshot.read_bytes())
        check.update(result)
        check["evidence_id"] = image["id"]
    except (OSError, ValueError, RuntimeError, zlib.error) as error:
        check["error"] = f"Automatic preview unavailable: {error}"
    check["duration_seconds"] = round(time.monotonic() - started, 3)
    return check, image


def capture_static_preview(store, run, case, *, should_stop=lambda: False):
    if run.get("status") in ACTIVE_STATUSES:
        return None
    target = _target(store, run, case)
    if not target:
        return None
    try:
        with _capture_lock(store, should_stop):
            return _capture(store, run, target, should_stop)
    except TimeoutError:
        return None


def backfill_static_preview(store, run_id):
    if store.is_published_only(run_id):
        raise ValueError("Import the published run locally before adding a preview")
    with _capture_lock(store, lambda: False):
        run = store.run(run_id)
        if run.get("status") in ACTIVE_STATUSES:
            raise ValueError("Wait for the run to finish before adding a preview")
        case = run.get("case_snapshot") or store.case(run["case_id"])
        target = _target(store, run, case)
        if not target:
            return "not_applicable", run
        if _has_capture(store, run, target):
            return "existing", run
        check, image = _capture(store, run, target, lambda: False)

        def save(current):
            current.setdefault("validation", {}).setdefault("browser_checks", []).append(check)
            if image:
                current.setdefault("evidence", []).append(image)

        updated = store.modify_run(run_id, save)
        return ("captured" if image else "unavailable"), updated


def _require_sandbox(parent_netns):
    if sys.platform == "darwin":
        try:
            with socket.create_connection(("127.0.0.1", 9), timeout=1):
                raise RuntimeError("Network access is not blocked")
        except OSError as error:
            if error.errno not in {errno.EPERM, errno.EACCES}:
                raise RuntimeError("Network isolation could not be verified") from error
    elif sys.platform.startswith("linux"):
        if parent_netns is None or os.stat("/proc/self/ns/net").st_ino == parent_netns:
            raise RuntimeError("A separate network namespace is required")
    else:
        raise RuntimeError("No supported network sandbox is available")


def _render(payload):
    from playwright.sync_api import TimeoutError as BrowserTimeout
    from playwright.sync_api import sync_playwright

    archive = Path(payload["archive"])
    artifacts, target, run_id = payload["artifacts"], payload["target"], payload["run_id"]
    blocked, errors, loaded = Counter(), Counter(), {}
    prefix = f"/artifacts/{run_id}/"
    url = f"{ORIGIN}{prefix}{quote(target, safe='/')}"
    requests = 0
    total_bytes = 0

    def route_request(route):
        nonlocal requests, total_bytes
        request = route.request
        parsed = urlsplit(request.url)
        requests += 1
        if requests > MAX_REQUESTS or request.method not in {"GET", "HEAD"}:
            blocked["method_or_limit"] += 1
            route.abort("blockedbyclient")
            return
        if (parsed.scheme, parsed.hostname, parsed.port) != ("http", "127.0.0.1", 8421):
            blocked["external"] += 1
            route.abort("blockedbyclient")
            return
        path = unquote(parsed.path)
        if path.startswith(prefix):
            relative = path.removeprefix(prefix)
        elif request.resource_type in {"script", "stylesheet", "font", "image", "media"}:
            root_path = PurePosixPath(path.lstrip("/"))
            candidates = [
                str(PurePosixPath("workspace") / root_path),
                str(PurePosixPath(target).parent / root_path),
            ]
            relative = next((candidate for candidate in candidates if candidate in artifacts), "")
        else:
            relative = ""
        if relative not in artifacts:
            blocked["unarchived"] += 1
            route.abort("blockedbyclient")
            return
        try:
            if relative not in loaded:
                content, _ = read_artifact(archive, relative)
                if hashlib.sha256(content).hexdigest() != artifacts[relative]:
                    raise ValueError("Archived bytes do not match their recorded digest")
                total_bytes += len(content)
                if total_bytes > MAX_ASSET_BYTES:
                    raise ValueError("The preview asset limit was reached")
                loaded[relative] = content
            content_type = mimetypes.guess_type(relative)[0] or "application/octet-stream"
            route.fulfill(
                status=200,
                body=loaded[relative],
                content_type=content_type,
                headers={
                    "Content-Security-Policy": "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; style-src 'self' 'unsafe-inline'; connect-src 'self'; worker-src 'none'; object-src 'none'; form-action 'none'; base-uri 'self'",
                    "Cache-Control": "no-store",
                },
            )
        except (OSError, ValueError):
            blocked["unreadable"] += 1
            route.abort("blockedbyclient")

    with sync_playwright() as playwright:
        # Playwright prefers a separately packaged headless shell here, but the
        # locked install and this repository's readiness checks use the full
        # Chromium build. Name that executable explicitly so a missing shell
        # does not silently disable every automatic preview.
        browser = playwright.chromium.launch(
            headless=True,
            executable_path=playwright.chromium.executable_path,
        )
        try:
            context = browser.new_context(
                viewport={"width": 1440, "height": 1000},
                device_scale_factor=1,
                accept_downloads=False,
                service_workers="block",
            )
            try:
                context.route("**/*", route_request)
                context.route_web_socket("**/*", lambda websocket: websocket.close())
                page = context.new_page()
                page.on("pageerror", lambda _: errors.update(["page"]))
                page.on(
                    "console",
                    lambda message: errors.update(["console"]) if message.type == "error" else None,
                )
                response = page.goto(url, wait_until="domcontentloaded", timeout=15_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=2000)
                    page.wait_for_function(
                        "Array.from(document.images).every(image => image.complete)", timeout=3000
                    )
                except BrowserTimeout:
                    errors["loading_timeout"] += 1
                metrics = page.evaluate("""() => ({
                    ready_state: document.readyState,
                    width: Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0),
                    height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0),
                    text_characters: document.body?.innerText?.trim().length || 0,
                    images: {
                        total: document.images.length,
                        loaded: [...document.images].filter(image => image.complete && image.naturalWidth > 0).length,
                        broken: [...document.images].filter(image => image.complete && image.naturalWidth === 0).length,
                        pending: [...document.images].filter(image => !image.complete).length
                    },
                    svg: document.querySelectorAll('svg').length,
                    canvas: document.querySelectorAll('canvas').length
                })""")
                page.screenshot(path=payload["screenshot"], full_page=False, timeout=15_000)
            finally:
                context.close()
        finally:
            browser.close()
    status = response.status if response is not None else None
    clean = (
        status is not None
        and 200 <= status < 400
        and not blocked
        and not errors
        and not metrics["images"]["broken"]
        and not metrics["images"]["pending"]
        and (
            metrics["text_characters"]
            or metrics["images"]["loaded"]
            or metrics["svg"]
            or metrics["canvas"]
        )
    )
    return {
        "status": "passed" if clean else "partial",
        "http_status": status,
        "images": metrics["images"],
        "visual_elements": {"svg": metrics["svg"], "canvas": metrics["canvas"]},
        "ready_state": metrics["ready_state"],
        "viewport": {"width": 1440, "height": 1000},
        "page_dimensions": {"width": metrics["width"], "height": metrics["height"]},
        "screenshot_truncated": metrics["height"] > 1000 or metrics["width"] > 1440,
        "blocked_requests": dict(blocked),
        "browser_errors": dict(errors),
    }


def _main():
    if sys.argv[1:] != ["--render"]:
        raise SystemExit("This module is an internal preview worker")
    try:
        payload = json.load(sys.stdin)
        _require_sandbox(payload.get("parent_netns"))
        result = _render(payload)
    except Exception as error:
        result = {"error": f"{type(error).__name__}: {error}"}
    print(json.dumps(result))


if __name__ == "__main__":
    _main()
