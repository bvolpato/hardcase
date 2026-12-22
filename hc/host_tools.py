"""A per-run broker that runs declared host tools outside the harness sandbox.

Some tools cannot work inside a Seatbelt sandbox. Blender, for example, crashes
at startup when GPU access is blocked. A case lists such tools under
``host_tools``. Hardcase puts a shim for each one first on the harness PATH. The
shim forwards argv, the current directory, and the tool's own environment
variables (``BLENDER_*`` for ``blender``) to this broker on loopback, which runs
the real executable on the host and streams its output back.

This is trusted local execution, like Start app: the tool runs with the user's
permissions, and a tool that executes scripts (Blender Python) is not confined.
The broker enforces what it can check: which executables may run, that they
start inside the run workspace, credential-free environments, concurrency, and
the run's time budget. Every invocation is logged.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .schema import CREDENTIAL_ENV, utc_now

TOOL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
MAX_TOOLS = 16
MAX_REQUEST_BYTES = 256 * 1024
MAX_ARGS = 512
MAX_CONCURRENT = 4
LOCALE_ENV = {"LANG", "LC_ALL", "LC_CTYPE"}
CLIENT = Path(__file__).with_name("host_tool_client.py")


def validate_tools(value) -> list[dict]:
    """Normalize ``host_tools``: executable names, or ``{name, env}`` mappings with defaults."""
    if not isinstance(value, list) or not value or len(value) > MAX_TOOLS:
        raise ValueError("host_tools must be a nonempty list of names or {name, env} entries")
    specs = []
    for entry in value:
        spec = {"name": entry} if isinstance(entry, str) else entry
        if not isinstance(spec, dict) or set(spec) - {"name", "env"}:
            raise ValueError("host_tools entries must be names or {name, env} mappings")
        name, env = spec.get("name"), spec.get("env") or {}
        if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
            raise ValueError(f"host_tools has an invalid executable name: {name!r}")
        prefix = env_prefix(name)
        if not isinstance(env, dict) or any(
            not isinstance(key, str)
            or not key.startswith(prefix)
            or not isinstance(default, str)
            or len(default) > 4096
            or "\x00" in default
            for key, default in env.items()
        ):
            raise ValueError(f"host_tools env for {name} may only set {prefix}* text variables")
        specs.append({"name": name, "env": dict(env)})
    if len({spec["name"] for spec in specs}) != len(specs):
        raise ValueError("host_tools names must be unique")
    return specs


def env_prefix(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_"


def resolve_tools(names) -> dict[str, str]:
    """Resolve declared names on the host PATH, never through Hardcase's own shims."""
    path = os.environ.get("PATH", os.defpath)
    entries = os.pathsep.join(
        entry for entry in path.split(os.pathsep) if entry and Path(entry).name != ".hardcase-tools"
    )
    tools = {}
    for name in (spec["name"] for spec in validate_tools(names)):
        found = shutil.which(name, path=entries)
        if not found:
            raise ValueError(f"Host tool not found on PATH: {name}")
        tools[name] = str(Path(found).resolve())
    return tools


def scrub_credentials(environment, keep=()) -> tuple[dict[str, str], int]:
    """Copy an environment without credential-like variables; return it and how many were removed.

    A model's commands run in these environments, so no operator credential is inherited
    unless its own process needs it.
    """
    kept = set(keep)
    removed = {key for key in environment if CREDENTIAL_ENV.search(key) and key not in kept}
    return {key: value for key, value in environment.items() if key not in removed}, len(removed)


def _host_environment() -> dict[str, str]:
    environment, _ = scrub_credentials(os.environ)
    return {key: value for key, value in environment.items() if not key.startswith("HARDCASE_")}


def _stop(process: subprocess.Popen) -> None:
    """Stop the tool's whole process group.

    A shell that receives SIGTERM between two commands can still fork the next one before it
    exits, and that child never saw the signal. It keeps the output pipes open, so the group
    is killed after the leader's grace period even when the leader exited in time.
    """
    # macOS reports EPERM, not ESRCH, for a group whose last members are already dead.
    gone = (ProcessLookupError, PermissionError)
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=3)
    except gone:
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(*gone):
        os.killpg(process.pid, signal.SIGKILL)


class HostToolBroker:
    def __init__(self, workspace: Path, names, log_path: Path, *, max_seconds: float):
        self.workspace = Path(workspace).resolve()
        specs = validate_tools(names)
        self.tools = resolve_tools(specs)
        # Defaults let agents call a tool as one plain command, which Claude Code can allow.
        self.defaults = {
            spec["name"]: {
                key: value.replace("{workspace}", str(self.workspace))
                for key, value in spec["env"].items()
            }
            for spec in specs
        }
        self.log_path = Path(log_path)
        self.max_seconds = max_seconds
        self.token = secrets.token_urlsafe(32)
        self.server: ThreadingHTTPServer | None = None
        self.lock = threading.Lock()
        self.processes: dict[int, subprocess.Popen] = {}
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT)
        self.invocations = 0
        self.closed = False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self) -> dict:
        broker = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                broker._handle(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(
            target=self.server.serve_forever, name="hardcase-host-tools", daemon=True
        ).start()
        return self.summary()

    def summary(self) -> dict:
        return {
            "tools": dict(self.tools),
            "invocations": self.invocations,
            "log": self.log_path.name,
        }

    def write_shims(self, directory: Path) -> list[Path]:
        directory.mkdir(exist_ok=True)
        shims = []
        for name in self.tools:
            shim = directory / name
            shim.write_text(
                "#!/bin/sh\n"
                f"export HARDCASE_HOST_TOOL_URL={shlex.quote(self.url)}\n"
                f"export HARDCASE_HOST_TOOL_CAPABILITY={shlex.quote(self.token)}\n"
                f'exec {shlex.quote(sys.executable)} {shlex.quote(str(CLIENT))} {shlex.quote(name)} "$@"\n'
            )
            shim.chmod(0o700)
            shims.append(shim)
        return shims

    def close(self) -> None:
        with self.lock:
            self.closed = True
            processes = list(self.processes.values())
        for process in processes:
            _stop(process)
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()

    def _log(self, record: dict) -> None:
        with self.lock, self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    @staticmethod
    def _reply(request, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode()
        request.send_response(status)
        request.send_header("Content-Type", "application/json")
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)

    @staticmethod
    def _emit(request, message: dict) -> bool:
        try:
            request.wfile.write((json.dumps(message) + "\n").encode())
            request.wfile.flush()
            return True
        except OSError:
            return False

    def _validate(self, payload) -> tuple[str, list[str], Path, dict[str, str]]:
        if not isinstance(payload, dict):
            raise ValueError("Request must be a JSON object")
        name = payload.get("tool")
        if name not in self.tools:
            raise ValueError(f"Host tool is not declared for this case: {name!r}")
        args = payload.get("args")
        if (
            not isinstance(args, list)
            or len(args) > MAX_ARGS
            or any(not isinstance(arg, str) or "\x00" in arg for arg in args)
        ):
            raise ValueError("args must be a list of strings")
        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            raise ValueError("cwd must be an absolute path")
        resolved = Path(cwd).resolve()
        if not resolved.is_dir() or not resolved.is_relative_to(self.workspace):
            raise ValueError("Host tools must start inside this run's workspace")
        env = payload.get("env") or {}
        prefix = env_prefix(name)
        if not isinstance(env, dict) or any(
            not isinstance(key, str)
            or not isinstance(value, str)
            or "\x00" in value
            or not (key.startswith(prefix) or key in LOCALE_ENV)
            for key, value in env.items()
        ):
            raise ValueError(f"Only {prefix}* and locale variables may be forwarded")
        return name, [self.tools[name], *args], resolved, env

    def _handle(self, request) -> None:
        supplied = request.headers.get("Authorization", "")
        if request.path != "/run" or not secrets.compare_digest(supplied, f"Bearer {self.token}"):
            self._reply(request, 403, "Invalid host tool capability")
            return
        try:
            length = int(request.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_REQUEST_BYTES:
                raise ValueError("Invalid request size")
            name, argv, cwd, env = self._validate(json.loads(request.rfile.read(length)))
        except (ValueError, TypeError) as error:
            self._reply(request, 400, str(error))
            return
        if not self.slots.acquire(blocking=False):
            self._reply(request, 429, f"At most {MAX_CONCURRENT} host tool invocations at once")
            return
        try:
            self._run(request, name, argv, cwd, env)
        finally:
            self.slots.release()

    def _run(self, request, name: str, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        started = time.monotonic()
        record = {
            "tool": name,
            "args": argv[1:],
            "cwd": cwd.relative_to(self.workspace).as_posix(),
            "started_at": utc_now(),
        }
        request.send_response(200)
        request.send_header("Content-Type", "application/x-ndjson")
        request.end_headers()
        with self.lock:
            refused = self.closed
        if refused:
            self._emit(
                request, {"exit": 125, "error": "The run has finished; host tools are closed"}
            )
            return
        try:
            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env={**_host_environment(), **self.defaults.get(name, {}), **env},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as error:
            record.update(exit_code=127, error=str(error)[:500])
            self._emit(request, {"exit": 127, "error": f"{name} could not start: {error}"})
            self._log(record)
            return
        with self.lock:
            self.processes[process.pid] = process
            self.invocations += 1
        output: queue.Queue = queue.Queue()

        def pump(stream, label):
            for chunk in iter(lambda: stream.read1(65536), b""):
                output.put((label, chunk))
            output.put((label, None))

        for stream, label in ((process.stdout, "out"), (process.stderr, "err")):
            threading.Thread(target=pump, args=(stream, label), daemon=True).start()
        open_streams, connected, timed_out, size = 2, True, False, 0
        deadline = started + self.max_seconds
        while open_streams:
            if not timed_out and time.monotonic() > deadline:
                timed_out = True
                threading.Thread(target=_stop, args=(process,), daemon=True).start()
            try:
                label, chunk = output.get(timeout=0.5)
            except queue.Empty:
                continue
            if chunk is None:
                open_streams -= 1
                continue
            size += len(chunk)
            if connected:
                message = {"stream": label, "data": base64.b64encode(chunk).decode("ascii")}
                connected = self._emit(request, message)
                if not connected:
                    # The caller went away (for example, the agent interrupted the command).
                    threading.Thread(target=_stop, args=(process,), daemon=True).start()
        exit_code = process.wait()
        with self.lock:
            self.processes.pop(process.pid, None)
        record.update(
            exit_code=exit_code,
            duration_seconds=round(time.monotonic() - started, 3),
            output_bytes=size,
            timed_out=timed_out,
        )
        if connected:
            self._emit(request, {"exit": exit_code, "timed_out": timed_out})
        self._log(record)
