"""Durable file-backed execution queue. A completed process is not a quality score."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

import psutil

from . import process_table
from .artifacts import snapshot_artifacts, snapshot_external, validate_artifacts
from .browser import cdp_url
from .cleanup import clean_workspace, create_episode_tmpdir, episode_tmpdir, remove_episode_tmpdir
from .dependencies import DependencyError, run_dependency_script, script_path
from .harnesses import build_invocation, canonical_harness, prepare_codex_home
from .host_tools import HostToolBroker, scrub_credentials
from .maintenance import maintenance_loop
from .preview import capture_static_preview
from .prompts import effective_prompt
from .schema import CREDENTIAL_ENV, MAX_WORKERS, TERMINAL_STATUSES, utc_now
from .telemetry import collect_session_provenance, parse_events

LOG = logging.getLogger("hardcase.runner")
# The only credentials a harness keeps: its own CLI login. Codex reads its auth.json, and OpenCode
# gets a per-run gateway token.
# Keyed by canonical harness name, so an alias such as `cursor` keeps the same login.
HARNESS_CREDENTIALS = {
    "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"),
    "cursor-agent": ("CURSOR_API_KEY",),
    "grok": ("XAI_API_KEY", "GROK_API_KEY", "CURSOR_API_KEY"),
}
# Their OS sandboxes allow writes beneath /tmp. Claude's sandbox manages its own TMPDIR.
EPISODE_TMPDIR_HARNESSES = {"agy", "codex", "grok", "opencode"}
REFRESH_INTERVAL_SECONDS = 5.0
# A harness can print its final result and then stay alive, because a process that it started
# is still running. Such a run held its worker slot until the case time limit. After a final
# error nothing more can follow. After a final success a background task can still start a new
# turn, so that wait is longer. Both waits count only time with no new event.
LINGER_GRACE_SECONDS = {"error": 60.0, "success": 600.0}
TERMINATE_GRACE_SECONDS = 3.0
KILL_GRACE_SECONDS = 1.0
DESCENDANT_SCAN_INTERVAL_SECONDS = 1.0
DESCENDANT_INSPECTION_INTERVAL_SECONDS = 15.0
MAX_TRACKED_PROCESSES = 512
_PROCESS_TRACKING_LOCK = threading.Lock()


class Runner:
    def __init__(self, store, workers: int = 4):
        if not 1 <= workers <= MAX_WORKERS:
            raise ValueError(f"Run concurrency must be between 1 and {MAX_WORKERS}")
        self.store = store
        self.workers = workers
        self.queue: queue.Queue[str | None] = queue.Queue()
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.case_locks: dict[str, threading.Lock] = {}
        self.cancellations: dict[str, threading.Event] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        self.threads: list[threading.Thread] = []
        self.maintenance_thread: threading.Thread | None = None

    def start(self) -> None:
        for run in self.store.runs():
            if run["status"] == "running":
                # A restart must never label an unfinished process as completed.
                self._stop_persisted_process(run)
                self.store.update_run(
                    run["id"],
                    status="interrupted",
                    finished_at=utc_now(),
                    error="Hardcase restarted before a terminal harness result was archived.",
                )
            elif run["status"] == "queued":
                self.cancellations[run["id"]] = threading.Event()
                self.queue.put(run["id"])
        for index in range(self.workers):
            thread = threading.Thread(
                target=self._worker, name=f"hardcase-runner-{index}", daemon=True
            )
            thread.start()
            self.threads.append(thread)
        self.maintenance_thread = threading.Thread(
            target=maintenance_loop,
            args=(self.store, self.stop_event),
            name="hardcase-maintenance",
            daemon=True,
        )
        self.maintenance_thread.start()

    def submit(
        self,
        case_ids: list[str],
        profiles: list[dict],
        *,
        timeout_seconds: int | None = None,
        retry_of: str | None = None,
        retry_reason: str | None = None,
    ) -> list[dict]:
        if not case_ids or not profiles:
            raise ValueError("Choose at least one case and one model profile")
        if len(case_ids) * len(profiles) > 100:
            raise ValueError("One submission is limited to 100 runs")
        cases = [self.store.case(case_id) for case_id in dict.fromkeys(case_ids)]
        if retry_of is not None:
            original = self.store.run(retry_of)
            if len(cases) != 1 or len(profiles) != 1 or original["case_id"] != cases[0]["id"]:
                raise ValueError(
                    "A retry resubmits exactly the original case with one configuration"
                )
        # Validate the entire batch before creating any persisted run.
        for case in cases:
            if case.get("dependency_script"):
                script_path(self.store.root, case["dependency_script"])
            for profile in profiles:
                options = dict(profile.get("options") or {})
                options["timeout_seconds"] = timeout_seconds or case["timeout_seconds"]
                if profile["harness"] == "opencode":
                    options.setdefault("gateway_base_url", "http://127.0.0.1:1/v1")
                build_invocation(
                    profile["harness"],
                    profile["model"],
                    profile["effort"],
                    self.store.data / "validation",
                    "",
                    self.store.data / "validation",
                    options,
                )
        records = []
        with self.lock:
            for case in cases:
                for profile in profiles:
                    run = self.store.new_run(case, profile, timeout_seconds=timeout_seconds)
                    if retry_of is not None:
                        run = self.store.update_run(
                            run["id"], retry_of=retry_of, retry_reason=retry_reason
                        )
                        self.store.update_run(
                            retry_of, recovery={"retry_run_id": run["id"], "reason": retry_reason}
                        )
                    self.cancellations[run["id"]] = threading.Event()
                    records.append(run)
                    self.queue.put(run["id"])
        return records

    def cancel(self, run_id: str) -> dict:
        with self.lock:
            run = self.store.run(run_id)
            if run["status"] in TERMINAL_STATUSES:
                return run
            (self.store.run_dir(run_id) / "cancel.requested").write_text(utc_now())
            self.cancellations.setdefault(run_id, threading.Event()).set()
            if run["status"] == "queued":
                return self.store.update_run(
                    run_id,
                    status="cancelled",
                    finished_at=utc_now(),
                    error="Cancelled before execution.",
                )
            process = self.processes.get(run_id)
            if process:
                self._terminate(process)
        return self.store.run(run_id)

    def reconcile(self, run_id: str) -> dict:
        run = self.store.run(run_id)
        if run["status"] not in TERMINAL_STATUSES:
            raise ValueError("Only finished runs can be reconciled without racing the harness")
        parsed = self._refresh(run_id, run.get("duration_seconds") or 0)
        session = collect_session_provenance(
            run["harness"],
            parsed.get("session_id"),
            run.get("started_at"),
            self.store.run_dir(run_id) / "workspace",
        )
        # Refresh metadata without replacing unrelated fields written while the
        # native logs were being scanned (for example, reviewed QA evidence).
        run = self.store.run(run_id)
        if run["status"] not in TERMINAL_STATUSES:
            raise ValueError("Run is no longer finished; reconciliation cannot change its status")
        models = list(
            dict.fromkeys(parsed.get("reported_models", []) + session.get("reported_models", []))
        )
        efforts = session.get("reported_efforts", [])
        mismatch = any(model != run["model"] for model in models) or any(
            effort != run["effort"] for effort in efforts
        )
        audit_incomplete = (parsed.get("event_stream") or {}).get("complete") is False or (
            session.get("event_stream") or {}
        ).get("complete") is False
        provenance = dict(run.get("provenance") or {})
        provenance.update(
            reported_models=models,
            reported_efforts=efforts,
            session_provenance={key: value for key, value in session.items() if key != "usage"},
            model_audit="mismatch"
            if mismatch
            else "incomplete"
            if audit_incomplete
            else "reported_match"
            if models
            else "not_reported",
        )
        status, error = run["status"], run.get("error")
        reason = None
        if status == "completed" and mismatch:
            violations = []
            wrong_models = [model for model in models if model != run["model"]]
            wrong_efforts = [effort for effort in efforts if effort != run["effort"]]
            if wrong_models:
                violations.append(
                    f"Model policy violation: requested {run['model']}, observed {wrong_models}."
                )
            if wrong_efforts:
                violations.append(
                    f"Effort policy violation: requested {run['effort']}, observed {wrong_efforts}."
                )
            status, error = "failed", " ".join(violations)
            reason = "full_stream_model_or_effort_mismatch"
        elif status == "failed":
            validation = run.get("validation") or {}
            checks = validation.get("checks", []) if isinstance(validation, dict) else None
            archive_failed = (
                not isinstance(checks, list)
                or any(
                    isinstance(check, dict)
                    and check.get("name") == "archive"
                    and check.get("status") in {"failed", "error"}
                    for check in checks or []
                )
                or (isinstance(error, str) and "artifact archive failed:" in error.lower())
            )
            synthetic_violation = (
                f"Model policy violation: requested {run['model']}, observed ['<synthetic>']."
            )
            if (
                run["harness"] == "claude"
                and type(run.get("exit_code")) is int
                and run["exit_code"] != 0
                and run.get("finished_at")
                and error == synthetic_violation
                and parsed.get("synthetic_error_count", 0) > 0
                and parsed.get("completed") is False
                and parsed.get("terminal_reason") == "api_error"
                and isinstance(parsed.get("error"), str)
                and parsed.get("synthetic_terminal_error") is True
                and (parsed.get("event_stream") or {}).get("complete") is True
                and provenance["model_audit"] == "reported_match"
                and not archive_failed
            ):
                error = parsed["error"]
                reason = "claude_synthetic_diagnostic_error_correction"
            elif (
                type(run.get("exit_code")) is int
                and run["exit_code"] == 0
                and run.get("finished_at")
                and parsed.get("completed") is True
                and not parsed.get("error")
                and (parsed.get("event_stream") or {}).get("complete") is True
                and provenance["model_audit"] == "reported_match"
                and not archive_failed
            ):
                status, error = "completed", None
                reason = "full_stream_native_terminal_success"
        fields = {"provenance": provenance}
        if reason is not None:
            history = list(provenance.get("reconciliation_history") or [])
            history.append(
                {
                    "timestamp": utc_now(),
                    "reason": reason,
                    "previous_status": run["status"],
                    "previous_error": run.get("error"),
                    "status": status,
                    "error": error,
                    "exit_code": run.get("exit_code"),
                    "reported_models": models,
                    "reported_efforts": efforts,
                }
            )
            provenance["reconciliation_history"] = history
            fields.update(status=status, error=error)
        return self.store.update_run(run_id, **fields)

    def shutdown(self) -> None:
        self.stop_event.set()
        with self.lock:
            for cancel in self.cancellations.values():
                cancel.set()
            for process in self.processes.values():
                self._terminate(process)
        for _ in self.threads:
            self.queue.put(None)
        for thread in self.threads:
            thread.join(timeout=5)
        if self.maintenance_thread is not None:
            self.maintenance_thread.join(timeout=5)

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        targets = Runner._track_descendants(process, force=True)
        Runner._terminate_identities(targets, process)

    @staticmethod
    def _track_descendants(
        process: subprocess.Popen, *, force: bool = False, owner: dict | None = None
    ) -> list[dict]:
        """Keep a bounded in-memory registry before poll can observe root exit.

        Retain previously verified descendants after reparenting, but never
        search for unknown orphans. A persistent birth anchor prevents a reused
        root PID from lending its new children to this run's registry.
        """
        with _PROCESS_TRACKING_LOCK:
            tracking = getattr(process, "_hardcase_process_tracking", None)
            if tracking is None:
                root = None
                if owner and owner.get("create_time"):
                    root = {"pid": owner["pid"], "create_time": owner["create_time"]}
                tracking = {
                    "root": root,
                    "targets": {},
                    "last_scan": None,
                    "tree": None,
                    "pending": set(),
                    "last_inspection": 0.0,
                    "lock": threading.RLock(),
                    "limit_logged": False,
                }
                process._hardcase_process_tracking = tracking
        with tracking["lock"]:
            if tracking["root"] is None and owner and owner.get("create_time"):
                tracking["root"] = {"pid": owner["pid"], "create_time": owner["create_time"]}
            observed_at = time.monotonic()
            if not force and tracking["last_scan"] is not None:
                if observed_at - tracking["last_scan"] < DESCENDANT_SCAN_INTERVAL_SECONDS:
                    return list(tracking["targets"].values())
                if Runner._tree_unchanged(process, tracking, observed_at):
                    tracking["last_scan"] = observed_at
                    return list(tracking["targets"].values())
            tracking["last_scan"] = observed_at
            tracking["tree"] = None
            tracking["targets"] = {
                pid: identity
                for pid, identity in tracking["targets"].items()
                if Runner._process_at_birth(identity) is not None
            }
            known = tracking["targets"]
            # A birth-anchored root is inspected before polling/reaping. An
            # unanchored handle must first be checked for an already-exited child.
            if getattr(process, "returncode", None) is not None:
                return list(known.values())
            if tracking["root"] is None and process.poll() is not None:
                return list(known.values())
            try:
                root_process = psutil.Process(process.pid)
                identity = {"pid": root_process.pid, "create_time": root_process.create_time()}
                if (
                    root_process.pid <= 1
                    or root_process.pid == os.getpid()
                    or root_process.ppid() != os.getpid()
                    or os.getpgid(root_process.pid) != root_process.pid
                    or (tracking["root"] is not None and identity != tracking["root"])
                ):
                    return list(known.values())
                if tracking["root"] is None:
                    tracking["root"] = identity
                # List before the inspection, so that the next tick sees a change made during it.
                tree = process_table.tree_pids(process.pid, limit=MAX_TRACKED_PROCESSES)
                snapshot = Runner._snapshot_tree(root_process, limit=MAX_TRACKED_PROCESSES)
                for identity in snapshot:
                    if identity["pid"] not in known and len(known) >= MAX_TRACKED_PROCESSES:
                        break
                    known[identity["pid"]] = identity
                tracking["last_inspection"] = observed_at
                # A listed PID without an identity, such as a process still forking, gets another
                # inspection on the next tick. A zombie never gets an identity, so accept a repeat.
                pending = set() if tree is None else tree - known.keys()
                if pending == tracking["pending"]:
                    tracking["tree"] = tree
                tracking["pending"] = pending
                if len(known) >= MAX_TRACKED_PROCESSES and not tracking["limit_logged"]:
                    LOG.warning(
                        "Runner process tracking reached its %s-identity cap for root %s",
                        MAX_TRACKED_PROCESSES,
                        process.pid,
                    )
                    tracking["limit_logged"] = True
            except (OSError, psutil.Error):
                pass
            return list(known.values())

    @staticmethod
    def _tree_unchanged(process: subprocess.Popen, tracking: dict, observed_at: float) -> bool:
        """Report whether a cheap listing shows the tree that the last inspection saw.

        The listing keeps the scan interval, so a new process is still inspected on the next tick.
        Only the inspection of an unchanged tree waits. Termination always forces an inspection.
        """
        return (
            tracking["tree"] is not None
            and observed_at - tracking["last_inspection"] < DESCENDANT_INSPECTION_INTERVAL_SECONDS
            and getattr(process, "returncode", None) is None
            and process_table.tree_pids(process.pid, limit=MAX_TRACKED_PROCESSES)
            == tracking["tree"]
        )

    @staticmethod
    def _process_at_birth(identity: dict) -> psutil.Process | None:
        """Re-resolve a snapshot PID without accepting a replacement process."""
        try:
            pid = identity["pid"]
            if type(pid) is not int or pid <= 1 or pid == os.getpid():
                return None
            process = psutil.Process(pid)
            if process.create_time() != identity["create_time"]:
                return None
            if process.status() == psutil.STATUS_ZOMBIE:
                return None
            return process
        except (KeyError, OSError, psutil.Error):
            return None

    @staticmethod
    def _terminate_tree(root: psutil.Process) -> None:
        Runner._terminate_identities(Runner._snapshot_tree(root))

    @staticmethod
    def _snapshot_tree(root: psutil.Process, *, limit: int | None = None) -> list[dict]:
        """Snapshot a verified root and its descendant birth identities.

        Descendants may create separate sessions or become reparented when the
        root exits. Unknown processes already orphaned before observation cannot
        be safely discovered here. Periodic scans bound per-process inspections.
        """
        try:
            root_identity = {"pid": root.pid, "create_time": root.create_time()}
            if Runner._process_at_birth(root_identity) is None:
                return []
            try:
                descendants = process_table.descendants(root)
            except (OSError, psutil.Error):
                descendants = []
            targets = [root_identity]
            seen = {root.pid}
            candidates = descendants if limit is None else descendants[: max(0, limit - 1)]
            for descendant in candidates:
                try:
                    identity = {"pid": descendant.pid, "create_time": descendant.create_time()}
                    if (
                        descendant.pid not in seen
                        and identity["create_time"] >= root_identity["create_time"]
                        and Runner._process_at_birth(identity) is not None
                    ):
                        targets.append(identity)
                        seen.add(descendant.pid)
                except (OSError, psutil.Error):
                    continue
            # A dead root is expected during cancellation, but a replaced root
            # makes the ancestry snapshot ambiguous and must not be adopted.
            try:
                if psutil.Process(root.pid).create_time() != root_identity["create_time"]:
                    return []
            except psutil.NoSuchProcess:
                pass
        except (OSError, psutil.Error):
            return []
        return targets

    @staticmethod
    def _terminate_identities(targets: list[dict], child: subprocess.Popen | None = None) -> None:
        """Signal only recorded birth identities, even if their root has exited."""

        def send(targets: list[dict], signum: int) -> None:
            for identity in targets:
                process = Runner._process_at_birth(identity)
                if process is not None:
                    try:
                        # psutil also checks PID reuse immediately before the
                        # signal, narrowing the gap after our birth-time check.
                        process.send_signal(signum)
                    except (OSError, psutil.Error):
                        continue

        def wait(targets: list[dict], seconds: float) -> list[dict]:
            deadline = time.monotonic() + seconds
            while True:
                if child is not None:
                    child.poll()  # Let Popen, not psutil.wait(), reap its root.
                alive = [
                    identity
                    for identity in targets
                    if Runner._process_at_birth(identity) is not None
                ]
                remaining = deadline - time.monotonic()
                if not alive or remaining <= 0:
                    return alive
                time.sleep(min(0.05, remaining))

        send(targets, signal.SIGTERM)
        survivors = wait(targets, TERMINATE_GRACE_SECONDS)
        if survivors:
            send(survivors, signal.SIGKILL)
            survivors = wait(survivors, KILL_GRACE_SECONDS)
        if survivors:
            LOG.warning(
                "Verified runner processes survived bounded cleanup: %s",
                [item["pid"] for item in survivors],
            )

    @staticmethod
    def _stop_persisted_process(run: dict) -> None:
        owner = run.get("process") or {}
        if not owner.get("pid") or not owner.get("create_time"):
            return
        try:
            process = psutil.Process(owner["pid"])
            if abs(
                process.create_time() - owner["create_time"]
            ) < 0.01 and process.cmdline() == owner.get("argv"):
                if os.getpgid(process.pid) == process.pid:
                    Runner._terminate_tree(process)
        except (OSError, psutil.Error):
            pass

    def _worker(self) -> None:
        while not self.stop_event.is_set():
            run_id = self.queue.get()
            try:
                if run_id is None:
                    return
                run = self.store.run(run_id)
                if run["status"] != "queued":
                    continue
                case_lock = None
                if (run.get("case_snapshot") or {}).get("concurrency", "serial") == "serial":
                    with self.lock:
                        case_lock = self.case_locks.setdefault(run["case_id"], threading.Lock())
                # Shared-resource cases remain serialized; isolated cases may opt into parallelism.
                if case_lock is not None and not case_lock.acquire(blocking=False):
                    # Waiting on one case must not reserve a worker while
                    # independent cases remain queued behind it.
                    if not self.stop_event.is_set() and not self.cancellations[run_id].is_set():
                        self.queue.put(run_id)
                        self.stop_event.wait(0.1)
                    continue
                try:
                    if not self.cancellations[run_id].is_set() and not self.stop_event.is_set():
                        self._execute(run_id)
                finally:
                    if case_lock is not None:
                        case_lock.release()
            except Exception as exc:
                LOG.exception("Run %s failed", run_id)
                if run_id is not None:
                    self.store.update_run(
                        run_id, status="failed", finished_at=utc_now(), error=str(exc)
                    )
            finally:
                self.queue.task_done()

    def _setup(self, case: dict, run_dir: Path, workspace: Path) -> dict:
        repository = case.get("repository")
        provenance = {}
        with (run_dir / "setup.log").open("a") as output:
            if repository:
                url = repository.get("url", "") if isinstance(repository, dict) else repository
                if not re.fullmatch(
                    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?", url
                ):
                    raise ValueError("Repository setup accepts HTTPS GitHub repository URLs only")
                argv = ["git", "clone", "--depth", "1"]
                if isinstance(repository, dict) and repository.get("ref"):
                    argv.extend(["--branch", str(repository["ref"])])
                argv.extend(["--", url, str(workspace)])
                env = os.environ.copy()
                env["GIT_TERMINAL_PROMPT"] = "0"
                result = subprocess.run(
                    argv, env=env, stdout=output, stderr=output, timeout=180, check=False
                )
                if result.returncode:
                    raise RuntimeError(
                        f"Repository checkout failed (exit {result.returncode}): "
                        + (run_dir / "setup.log").read_text()[-4000:]
                    )
                revision = subprocess.check_output(
                    ["git", "-C", str(workspace), "rev-parse", "HEAD"], text=True
                ).strip()
                provenance["repository"] = {"url": url, "revision": revision}
            else:
                subprocess.run(
                    ["git", "init", "-q", str(workspace)],
                    stdout=output,
                    stderr=output,
                    check=True,
                    timeout=15,
                )
        return provenance

    def _execute(self, run_id: str) -> None:
        run = self.store.run(run_id)
        case = run.get("case_snapshot") or self.store.case(run["case_id"])
        profile = run.get("profile") or {key: run[key] for key in ("harness", "model", "effort")}
        profile.setdefault("options", (run.get("settings") or {}).get("options", {}))
        run_dir, started = self.store.run_dir(run_id), time.monotonic()
        workspace = run_dir / "workspace"
        cancel = self.cancellations[run_id]
        cancel_path = run_dir / "cancel.requested"
        if cancel_path.exists():
            self.store.update_run(
                run_id,
                status="cancelled",
                finished_at=utc_now(),
                error="Cancelled before execution.",
            )
            return
        self.store.update_run(run_id, status="running", started_at=utc_now())
        LOG.info("Starting %s %s / %s / %s", run_id, run["case_id"], run["model"], run["effort"])
        exit_code, error, status = None, None, "failed"
        before_external = snapshot_external(case)
        gateway = None
        episode_tmp = None
        broker = None
        try:
            dependency = self._prepare_dependencies(run_id, case, run_dir, cancel, cancel_path)
            if dependency:
                # Preparing host tools does not spend the case's execution budget.
                started += dependency["waited_seconds"] + dependency["duration_seconds"]
            setup_provenance = self._setup(case, run_dir, workspace)
            if case.get("host_tools"):
                broker = HostToolBroker(
                    workspace,
                    case["host_tools"],
                    run_dir / "host-tools.jsonl",
                    max_seconds=case["timeout_seconds"],
                )
                broker.start()
                broker.write_shims(workspace / ".hardcase-tools")
            browser_url = cdp_url()
            prompt, path_overrides = effective_prompt(case, profile, workspace, browser_url)
            (run_dir / "prompt.txt").write_text(prompt)
            policy = f"# Hardcase isolated execution\n\nHardcase selected {run['model']} at reasoning effort {run['effort']}. Prefer the same model and effort for any subagents.\nOnly modify this run workspace. Do not inspect sibling Hardcase runs.\nNo external writes, pushes, deployments, or production mutations.\nFor browser validation in this run, attach over CDP to {browser_url} and to no other browser.\n"
            for filename in ("AGENTS.md", "CLAUDE.md"):
                path = workspace / filename
                previous = path.read_text() if path.is_file() else ""
                path.write_text(
                    policy
                    + ("\n## Original repository instructions\n\n" + previous if previous else "")
                )
            options = dict(profile.get("options") or {})
            options["timeout_seconds"] = case["timeout_seconds"]
            if case.get("network_domains"):
                options["network_domains"] = list(
                    dict.fromkeys([*options.get("network_domains", []), *case["network_domains"]])
                )
            if run["harness"] == "opencode":
                from .gateway import GatewayProxy

                gateway = GatewayProxy(
                    run["model"],
                    run_id,
                    provider=options.get("gateway_provider", "openai"),
                    base_url=options.get("gateway_upstream_url"),
                    api_key_env=options.get("gateway_upstream_api_key_env"),
                    effort=run["effort"],
                    log_path=run_dir / "gateway-usage.jsonl",
                )
                gateway_connection = gateway.start()
                options["gateway_base_url"] = gateway_connection["base_url"]
                options["gateway_api_key_env"] = "HARDCASE_GATEWAY_API_KEY"
            elif run["harness"] == "agy" and options.get("vertex_project"):
                from .vertex_gateway import VertexGateway

                gateway = VertexGateway(
                    run["model"],
                    run_id,
                    project=options["vertex_project"],
                    effort=run["effort"],
                    log_path=run_dir / "gateway-usage.jsonl",
                )
                gateway_connection = gateway.start()
            if run["case_id"] == "03-dictate":
                options["network_domains"] = list(
                    dict.fromkeys(
                        [
                            *options.get("network_domains", []),
                            "huggingface.co",
                            "hf.co",
                            "cdn-lfs.huggingface.co",
                            "cdn-lfs-us-1.hf.co",
                            # Model files now redirect to these CDN hosts; without them weights 403.
                            "cdn-lfs.hf.co",
                            "us.aws.cdn.hf.co",
                            "cas-bridge.xethub.hf.co",
                            "cas-server.xethub.hf.co",
                            "transfer.xethub.hf.co",
                        ]
                    )
                )
            if broker is not None:
                port = broker.server.server_address[1]
                options["host_tool_broker"] = {
                    "tools": list(broker.tools),
                    "loopback": [f"127.0.0.1:{port}", f"localhost:{port}"],
                }
            if run["harness"] == "opencode":
                options["state_directory"] = str(episode_tmpdir(run_id) / "hardcase-opencode")
            invocation = build_invocation(
                run["harness"], run["model"], run["effort"], workspace, prompt, run_dir, options
            )
            provenance = {
                **invocation["provenance"],
                **setup_provenance,
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                "path_overrides": path_overrides,
                "browser_cdp_url": browser_url,
                "workspace": str(workspace),
                "case_revision": run.get("case_revision"),
                "permission_policy": "Harness sandbox enabled; no dangerous bypass flags.",
                "concurrency_limit": self.workers,
                "same_case_serialized": case.get("concurrency", "serial") == "serial",
            }
            if dependency:
                provenance["dependency_script"] = dependency
            task_env = {
                **invocation["env"],
                "HARDCASE_RUN_ID": run_id,
                "HARDCASE_WORKSPACE": str(workspace),
                "UV_CACHE_DIR": str(workspace / "tmp" / "uv-cache"),
            }
            if run["harness"] in EPISODE_TMPDIR_HARNESSES:
                # mktemp, browser profiles, and test servers land in a short per-run
                # directory that is deleted with the episode instead of piling up in /tmp.
                episode_tmp = create_episode_tmpdir(run_id)
                task_env.update(
                    TMPDIR=str(episode_tmp), TMP=str(episode_tmp), TEMP=str(episode_tmp)
                )
                provenance["episode_tmpdir"] = str(episode_tmp)
                if run["harness"] == "codex":
                    task_env["CODEX_HOME"] = str(
                        prepare_codex_home(episode_tmp, run_dir / "codex-sessions")
                    )
                if run["harness"] == "agy" and gateway is not None:
                    # agy always reads ~/.gemini/GEMINI.md, skills, plugins, and hooks, and has no
                    # setting to skip them. The bridge replaces its login, so it needs no real home.
                    agy_home = episode_tmp / "agy-home"
                    agy_home.mkdir(mode=0o700)
                    task_env["HOME"] = str(agy_home)
            if broker is not None:
                task_env["PATH"] = (
                    str(workspace / ".hardcase-tools") + os.pathsep + os.environ.get("PATH", "")
                )
                provenance["host_tools"] = broker.summary()
            if gateway is not None:
                if run["harness"] == "agy":
                    task_env["GEMINI_API_KEY"] = gateway_connection["api_key"]
                    task_env["GOOGLE_GEMINI_BASE_URL"] = gateway_connection["base_url"]
                else:
                    task_env["HARDCASE_GATEWAY_API_KEY"] = gateway_connection["api_key"]
                provenance["gateway"] = gateway.provenance()
            safe_env = {
                key: "[redacted: runtime-only]" if CREDENTIAL_ENV.search(key) else value
                for key, value in task_env.items()
            }
            command_record = {
                "argv": invocation["argv"],
                "env_overrides": safe_env,
                "stdin_file": "prompt.txt" if invocation["stdin"] is not None else None,
            }
            (run_dir / "invocation.json").write_text(json.dumps(command_record, indent=2) + "\n")
            # The harness shell runs the model's commands, so it inherits no operator credential
            # except its own CLI login and names the profile passes on purpose.
            passthrough = options.get("env_passthrough") or []
            if not isinstance(passthrough, list) or any(
                not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                for name in passthrough
            ):
                raise ValueError("options.env_passthrough must list environment variable names")
            env, removed = scrub_credentials(
                os.environ,
                keep=[
                    *HARNESS_CREDENTIALS.get(canonical_harness(run["harness"]), ()),
                    *passthrough,
                ],
            )
            env.update(task_env)
            provenance["inherited_credentials"] = {
                "removed": removed,
                "kept": sorted(
                    name for name in env if CREDENTIAL_ENV.search(name) and name not in task_env
                ),
            }
            self.store.update_run(run_id, provenance=provenance)
            if cancel.is_set() or cancel_path.exists():
                status, error = "cancelled", "Execution cancelled."
                return
            with (
                (run_dir / "events.jsonl").open("w") as stdout,
                (run_dir / "stderr.log").open("w") as stderr,
            ):
                process = subprocess.Popen(
                    invocation["argv"],
                    cwd=workspace,
                    env=env,
                    stdin=subprocess.PIPE
                    if invocation["stdin"] is not None
                    else subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=True,
                    text=True,
                )
                with self.lock:
                    self.processes[run_id] = process
                try:
                    observed = psutil.Process(process.pid)
                    owner = {
                        "pid": process.pid,
                        "create_time": observed.create_time(),
                        "argv": observed.cmdline(),
                    }
                except psutil.Error:
                    owner = {"pid": process.pid}
                self._track_descendants(process, force=True, owner=owner)
                self.store.update_run(run_id, process=owner)
                if invocation["stdin"] is not None:
                    try:
                        process.stdin.write(invocation["stdin"])
                        process.stdin.close()
                    except BrokenPipeError:
                        pass
                last_refresh = 0.0
                events_path = run_dir / "events.jsonl"
                quiet_size, quiet_since, lingered = None, 0.0, None
                while True:
                    self._track_descendants(process)
                    if process.poll() is not None:
                        break
                    elapsed = time.monotonic() - started
                    if cancel.is_set() or cancel_path.exists() or self.stop_event.is_set():
                        status, error = "cancelled", "Execution cancelled."
                        self._terminate(process)
                        break
                    if elapsed > case["timeout_seconds"]:
                        status, error = (
                            "timed_out",
                            f"Exceeded case time limit ({case['timeout_seconds']} seconds).",
                        )
                        self._terminate(process)
                        break
                    if elapsed - last_refresh >= REFRESH_INTERVAL_SECONDS:
                        outcome = self._refresh(run_id, elapsed).get("terminal_event")
                        last_refresh = elapsed
                        size = events_path.stat().st_size
                        if outcome is None or size != quiet_size:
                            quiet_size, quiet_since = size, elapsed
                        elif elapsed - quiet_since >= LINGER_GRACE_SECONDS[outcome]:
                            lingered = outcome
                            LOG.warning(
                                "Stopping %s: the harness stayed alive after its final %s",
                                run_id,
                                outcome,
                            )
                            self._terminate(process)
                            break
                    cancel.wait(0.3)
                exit_code = process.wait(timeout=10)
                # Normal native exits can leave observed servers or browser
                # helpers behind just as cancellation can. Preserve root status.
                self._terminate(process)
            parsed = self._refresh(run_id, time.monotonic() - started)
            if cancel.is_set() or cancel_path.exists() or self.stop_event.is_set():
                status, error = "cancelled", "Execution cancelled."
            if status not in {"cancelled", "timed_out"}:
                # A stopped harness has a signal exit code. Its final result decides the status.
                exited = exit_code == 0 or lingered is not None
                if exited and parsed.get("completed") and not parsed.get("error"):
                    status = "completed"
                else:
                    status = "failed"
                    error = (
                        parsed.get("error")
                        or (run_dir / "stderr.log").read_text(errors="replace")[-5000:]
                        or f"Harness exited {exit_code} without a successful terminal event."
                    )
            session_provenance = collect_session_provenance(
                run["harness"],
                parsed.get("session_id"),
                self.store.run(run_id)["started_at"],
                workspace,
            )
            observed_models = list(
                dict.fromkeys(
                    parsed.get("reported_models", [])
                    + session_provenance.get("reported_models", [])
                )
            )
            unexpected = [model for model in observed_models if model != run["model"]]
            observed_efforts = session_provenance.get("reported_efforts", [])
            wrong_effort = [effort for effort in observed_efforts if effort != run["effort"]]
            audit_incomplete = (parsed.get("event_stream") or {}).get("complete") is False or (
                session_provenance.get("event_stream") or {}
            ).get("complete") is False
            current = self.store.run(run_id)
            provenance = dict(current.get("provenance") or {})
            provenance.update(
                reported_models=observed_models,
                reported_efforts=observed_efforts,
                session_provenance=session_provenance,
                model_audit="mismatch"
                if unexpected or wrong_effort
                else "incomplete"
                if audit_incomplete
                else "reported_match"
                if observed_models
                else "not_reported",
            )
            if lingered is not None:
                provenance["stopped_after_final_result"] = {
                    "result": lingered,
                    "quiet_seconds": LINGER_GRACE_SECONDS[lingered],
                    "exit_code": exit_code,
                }
            if unexpected:
                status, error = (
                    "failed",
                    f"Model policy violation: requested {run['model']}, observed {unexpected}.",
                )
            if wrong_effort:
                status, error = (
                    "failed",
                    f"Effort policy violation: requested {run['effort']}, observed {wrong_effort}.",
                )
            self.store.update_run(run_id, provenance=provenance)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            if cancel.is_set() or cancel_path.exists() or self.stop_event.is_set():
                status, error = "cancelled", "Execution cancelled."
            LOG.exception("Execution error for %s", run_id)
        finally:
            if gateway is not None:
                gateway.close()
            if broker is not None:
                broker.close()
                current = dict(self.store.run(run_id).get("provenance") or {})
                current["host_tools"] = broker.summary()
                self.store.update_run(run_id, provenance=current)
            with self.lock:
                process = self.processes.pop(run_id, None)
                if process:
                    self._terminate(process)
            capture: dict = {}
            try:
                artifacts = snapshot_artifacts(
                    run_dir, case, before_external=before_external, report=capture
                )
                validation = validate_artifacts(run_dir, case, artifacts)
            except Exception as exc:
                artifacts = []
                validation = {
                    "status": "unverified",
                    "checks": [{"name": "archive", "status": "failed", "detail": str(exc)}],
                }
                error = (error + "\n" if error else "") + f"Artifact archive failed: {exc}"
                if status == "completed":
                    status = "failed"
            finished_at, duration = utc_now(), round(time.monotonic() - started, 3)
            # Still "running" while pruning, so no app start can race the removal.
            workspace_cleanup = self._clean_episode(run_id, run_dir, episode_tmp)
            preview = None
            if status in TERMINAL_STATUSES:
                preview_run = {
                    **self.store.run(run_id),
                    "status": status,
                    "artifacts": artifacts,
                    "workspace_cleanup": workspace_cleanup,
                }
                try:
                    preview = capture_static_preview(
                        self.store,
                        preview_run,
                        case,
                        should_stop=lambda: cancel.is_set() or self.stop_event.is_set(),
                    )
                except Exception:
                    LOG.exception("Automatic preview failed for %s", run_id)
            if preview is not None:
                check, image = preview
                validation["browser_checks"] = [*(validation.get("browser_checks") or []), check]
                evidence = [*(self.store.run(run_id).get("evidence") or [])]
                if image:
                    evidence.append(image)
            else:
                evidence = None
            self.store.update_run(
                run_id,
                status=status,
                finished_at=finished_at,
                duration_seconds=duration,
                exit_code=exit_code,
                error=error,
                artifacts=artifacts,
                validation=validation,
                workspace_cleanup=workspace_cleanup,
                **({"evidence": evidence} if evidence is not None else {}),
                # Recorded only when the file limit left matching files out of the archive.
                **({"artifact_capture": capture} if capture.get("omitted") else {}),
            )
            LOG.info(
                "Finished %s: %s, %d artifacts, exit %s", run_id, status, len(artifacts), exit_code
            )

    def _prepare_dependencies(self, run_id, case, run_dir, cancel, cancel_path) -> dict | None:
        if not case.get("dependency_script"):
            return None
        try:
            return run_dependency_script(
                self.store.root,
                case,
                run_dir / "dependencies.log",
                lock_dir=self.store.data / "locks",
                env={**os.environ, "HARDCASE_RUN_ID": run_id},
                should_cancel=lambda: (
                    cancel.is_set() or cancel_path.exists() or self.stop_event.is_set()
                ),
            )
        except DependencyError as error:
            provenance = dict(self.store.run(run_id).get("provenance") or {})
            provenance["dependency_script"] = error.record
            self.store.update_run(run_id, provenance=provenance)
            raise

    @staticmethod
    def _clean_episode(run_id: str, run_dir: Path, episode_tmp: Path | None) -> dict:
        """Deliverables are archived by now; drop scratch, caches, and dependency installs."""
        try:
            report = clean_workspace(run_dir)
        except Exception as exc:
            LOG.exception("Workspace cleanup failed for %s", run_id)
            report = {
                "at": utc_now(),
                "dry_run": False,
                "bytes_freed": 0,
                "paths": [],
                "paths_truncated": False,
                "dependency_dirs": [],
                "errors": [{"path": "workspace", "error": f"{type(exc).__name__}: {exc}"[:500]}],
            }
        if episode_tmp is not None:
            record = remove_episode_tmpdir(episode_tmp)
            if record:
                report["episode_tmpdir"] = record
        return report

    def _refresh(self, run_id: str, duration: float) -> dict:
        run = self.store.run(run_id)
        parsed = parse_events(run["harness"], self.store.iter_events(run_id), run["model"])
        streams = {}
        if isinstance(parsed.get("event_stream"), dict):
            streams["events.jsonl"] = parsed["event_stream"]
        if run["harness"] == "codex":
            session = collect_session_provenance(
                run["harness"],
                parsed.get("session_id"),
                run.get("started_at"),
                self.store.run_dir(run_id) / "workspace",
            )
            recovered = session.get("usage")
            if isinstance(session.get("event_stream"), dict):
                streams["codex_session"] = session["event_stream"]
            if recovered:
                if parsed["usage"].get("input_tokens") is None:
                    parsed["usage"] = recovered
                else:
                    for key in (
                        "request_usage",
                        "request_usage_reconciled",
                        "request_usage_coverage",
                    ):
                        if key in recovered:
                            parsed["usage"][key] = recovered[key]
        if streams:
            parsed["event_stream"] = {
                "complete": all(stream.get("complete") is True for stream in streams.values()),
                "sources": streams,
            }
            parsed["usage"]["event_stream"] = parsed["event_stream"]
            if (
                not parsed["event_stream"]["complete"]
                and parsed["usage"].get("coverage") != "unknown"
            ):
                parsed["usage"]["coverage"] = "partial"
        self.store.update_run(
            run_id,
            usage=parsed["usage"],
            messages=parsed.get("messages", []),
            session_id=parsed.get("session_id"),
            api_errors=parsed.get("api_errors") or [],
            duration_seconds=round(duration, 3),
            telemetry={
                key: parsed.get(key)
                for key in (
                    "warnings",
                    "subagent_stats",
                    "permission_denials",
                    "terminal_reason",
                    "execution_metrics",
                    "event_stream",
                    "transcript_truncated",
                )
            },
        )
        return parsed
