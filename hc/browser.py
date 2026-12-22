"""A headless Chrome that Hardcase owns, so validation and captures open no windows."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright

LOG = logging.getLogger("hardcase.browser")
DEFAULT_PORT = 9334
RESTART_DELAY_SECONDS = 5.0
HEALTH_GRACE_SECONDS = 15.0
HEALTH_FAILURE_LIMIT = 3


def owned_cdp_url(port: int = DEFAULT_PORT) -> str:
    return f"http://127.0.0.1:{port}"


def _responds(url: str) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{url}/json/version", timeout=1.5) as response:
            return "webSocketDebuggerUrl" in json.load(response)
    except (OSError, ValueError):
        return False


def cdp_url() -> str:
    """Pick the CDP endpoint for agent validation and evidence capture.

    An explicit HARDCASE_BROWSER_CDP_URL wins. Otherwise use only Hardcase's headless
    browser, even during recovery. Never silently open the operator's visible browser.
    """
    explicit = os.environ.get("HARDCASE_BROWSER_CDP_URL")
    if explicit:
        return explicit
    return owned_cdp_url()


@contextmanager
def _lock(path: Path, *, blocking: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n")
            handle.flush()
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _port_lock_path(kind: str, port: int = DEFAULT_PORT) -> Path:
    return Path("/tmp") / f"hardcase-browser-{os.getuid()}-{port}-{kind}.lock"


def _supervisor_running(data_dir: Path) -> bool:
    for path in (_port_lock_path("supervisor"), data_dir / "browser" / "supervisor.lock"):
        try:
            with _lock(path):
                pass
        except BlockingIOError:
            return True
    return False


def ensure_browser(data_dir: Path, *, startup_timeout: float = 30.0) -> str:
    """Restore the singleton headless service and wait for CDP before starting work.

    The detached supervisor survives UI and worker restarts. File locks serialize
    concurrent startup and prevent duplicate owners of the browser profile.
    Explicit endpoints belong to their operator and are never launched or stopped.
    """
    if not math.isfinite(startup_timeout) or startup_timeout <= 0:
        raise ValueError("Browser startup timeout must be finite and positive")
    endpoint = cdp_url()
    if os.environ.get("HARDCASE_BROWSER_CDP_URL"):
        if not _responds(endpoint):
            raise RuntimeError(f"The explicit browser endpoint is unavailable: {endpoint}")
        return endpoint
    data_dir = data_dir.resolve()
    with _lock(_port_lock_path("startup"), blocking=True):
        if _responds(endpoint):
            return endpoint
        process = None
        log_path = data_dir / "logs" / "browser.log"
        if not _supervisor_running(data_dir):
            find_chrome()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("ab") as log:
                process = subprocess.Popen(
                    [sys.executable, "-m", "hc.browser", "--data-dir", str(data_dir)],
                    cwd=Path(__file__).resolve().parent.parent,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            LOG.info("Restoring headless browser: supervisor pid=%s, log=%s", process.pid, log_path)
        deadline = time.monotonic() + startup_timeout
        while not _responds(endpoint):
            if process is not None and process.poll() is not None:
                if not _supervisor_running(data_dir):
                    raise RuntimeError(f"Headless browser supervisor exited; see {log_path}")
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Headless browser did not become ready at {endpoint}; see {log_path}"
                )
            time.sleep(0.2)
    LOG.info("Headless browser ready: %s", endpoint)
    return endpoint


def find_chrome() -> Path:
    explicit = os.environ.get("HARDCASE_BROWSER_PATH")
    if explicit:
        candidates = [Path(explicit)]
    else:
        with sync_playwright() as playwright:
            candidates = [Path(playwright.chromium.executable_path)]
            # Complete driver initialization before stopping a metadata-only connection.
            request = playwright.request.new_context()
            request.dispose()
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise FileNotFoundError(
        "No Chrome found. Install Playwright's Chromium or set HARDCASE_BROWSER_PATH."
    )


def chrome_argv(chrome: Path, profile: Path, port: int) -> list[str]:
    return [
        str(chrome),
        "--headless=new",
        "--mute-audio",
        f"--user-data-dir={profile}",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        *_rendering_flags(),
        "about:blank",
    ]


def _rendering_flags() -> list[str]:
    if sys.platform == "darwin":
        return [
            "--disable-features=MacAppCodeSignClone",
            # Headless Chrome otherwise renders WebGL deliverables with the software rasterizer.
            "--enable-gpu",
            "--use-angle=metal",
        ]
    # Metal exists only on macOS; asking for it elsewhere leaves WebGL unavailable, so pages
    # render black. Linux hosts such as a Workspace have no GPU: use software WebGL, and keep
    # shared memory off /dev/shm, which is too small in a container for large pages.
    return ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"]


def run_browser(
    data_dir: Path, port: int = DEFAULT_PORT, *, stop_event: threading.Event | None = None
) -> None:
    """Keep one headless Chrome alive on a loopback CDP port until signalled."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ValueError("Browser port must be an integer between 1024 and 65535")
    with (
        _lock(_port_lock_path("supervisor", port)),
        _lock(data_dir / "browser" / "supervisor.lock"),
    ):
        if _responds(owned_cdp_url(port)):
            raise RuntimeError(f"A browser already answers on {owned_cdp_url(port)}")
        chrome = find_chrome()
        profile = data_dir / "browser" / "profile"
        profile.mkdir(parents=True, exist_ok=True)
        stop = stop_event if stop_event is not None else threading.Event()
        previous_handlers = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous_handlers[signum] = signal.signal(signum, lambda *_: stop.set())
        try:
            while not stop.is_set():
                process = subprocess.Popen(
                    chrome_argv(chrome, profile, port),
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                LOG.info(
                    "Hardcase browser started: pid=%s, endpoint=%s",
                    process.pid,
                    owned_cdp_url(port),
                )
                health_deadline = time.monotonic() + HEALTH_GRACE_SECONDS
                failures = 0
                try:
                    while process.poll() is None and not stop.is_set():
                        stop.wait(1.0)
                        if stop.is_set() or time.monotonic() < health_deadline:
                            continue
                        failures = 0 if _responds(owned_cdp_url(port)) else failures + 1
                        if failures >= HEALTH_FAILURE_LIMIT:
                            LOG.warning("Hardcase browser is unresponsive; restarting owned Chrome")
                            break
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                if not stop.is_set():
                    LOG.warning("Hardcase browser exited with %s; restarting", process.returncode)
                    stop.wait(RESTART_DELAY_SECONDS)
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            LOG.info("Hardcase browser stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_browser(args.data_dir, args.port)
