from __future__ import annotations

import fcntl
import os
import queue
import signal
import subprocess
import sys
import threading

import pytest

from hc import service_worker
from hc.store import Store

PROFILE = {"id": "test", "harness": "custom", "model": "unpaid-test-model", "effort": "high"}


class SteppedStop:
    """Advance a fixed number of poll cycles without real sleeps."""

    def __init__(self, cycles=2, callback=None):
        self.cycles = cycles
        self.callback = callback
        self.waits = []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, interval):
        self.waits.append(interval)
        if self.callback:
            self.callback(len(self.waits))
        if len(self.waits) >= self.cycles:
            self.set()
        return self.stopped


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path)
    result.save_case("example", "---\nid: example\ntimeout_seconds: 60\n---\nA test task.\n")
    return result


def new_run(store, status="queued"):
    run = store.new_run(store.case("example"), PROFILE)
    return store.update_run(run["id"], status=status)


@pytest.fixture
def fake_runner(monkeypatch):
    instances = []

    class FakeRunner:
        start_hook = None
        shutdown_hook = None

        def __init__(self, store, workers):
            self.store, self.workers = store, workers
            self.lock = threading.RLock()
            self.cancellations = {}
            self.queue = queue.Queue()
            self.start_calls = 0
            self.shutdown_calls = 0
            self.cancel_calls = []
            instances.append(self)

        def start(self):
            self.start_calls += 1
            if self.start_hook:
                self.start_hook()
            for record in self.store.runs():
                if isinstance(record, dict) and record.get("status") == "queued":
                    self.cancellations[record["id"]] = threading.Event()
                    self.queue.put(record["id"])

        def cancel(self, run_id):
            self.cancel_calls.append(run_id)
            self.cancellations.setdefault(run_id, threading.Event()).set()
            if self.store.run(run_id)["status"] == "queued":
                self.store.update_run(run_id, status="cancelled")

        def shutdown(self):
            self.shutdown_calls += 1
            if self.shutdown_hook:
                self.shutdown_hook()

    monkeypatch.setattr(service_worker, "Runner", FakeRunner)
    return FakeRunner, instances


def queued_ids(runner):
    result = []
    while not runner.queue.empty():
        result.append(runner.queue.get_nowait())
    return result


def test_startup_recovery_is_once_and_new_persisted_submissions_are_queued_once(store, fake_runner):
    _, instances = fake_runner
    existing = new_run(store)
    added = []

    def after_wait(cycle):
        if cycle == 1:
            added.append(new_run(store))

    stop = SteppedStop(cycles=3, callback=after_wait)
    service_worker.run_worker(store, workers=7, stop_event=stop, interval=0.025)
    runner = instances[0]
    assert runner.workers == 7
    assert runner.start_calls == runner.shutdown_calls == 1
    assert queued_ids(runner) == [existing["id"], added[0]["id"]]
    assert stop.waits == [0.025, 0.025, 0.025]
    assert all(isinstance(event, threading.Event) for event in runner.cancellations.values())
    # Service shutdown delegates process cleanup; it must not rewrite pending work.
    assert {run["status"] for run in store.runs()} == {"queued"}


def test_pending_cancel_marker_is_applied_before_startup_can_queue_it(store, fake_runner):
    _, instances = fake_runner
    run = new_run(store)
    (store.run_dir(run["id"]) / "cancel.requested").touch()
    service_worker.run_worker(store, stop_event=SteppedStop(cycles=3), interval=0.1)
    runner = instances[0]
    assert runner.cancel_calls == [run["id"]]
    assert queued_ids(runner) == []
    assert store.run(run["id"])["status"] == "cancelled"


def test_running_cancel_marker_is_applied_once_across_polls(store, fake_runner):
    _, instances = fake_runner
    active = new_run(store, status="running")
    finished = new_run(store, status="completed")
    (store.run_dir(finished["id"]) / "cancel.requested").touch()

    def after_wait(cycle):
        if cycle == 1:
            (store.run_dir(active["id"]) / "cancel.requested").touch()

    service_worker.run_worker(
        store, stop_event=SteppedStop(cycles=4, callback=after_wait), interval=0.1
    )
    runner = instances[0]
    assert runner.cancel_calls == [active["id"]]
    assert runner.cancellations[active["id"]].is_set()
    assert queued_ids(runner) == []
    assert store.run(finished["id"])["status"] == "completed"


def test_singleton_lock_rejects_second_worker_before_constructing_runner(store, fake_runner):
    _, instances = fake_runner
    store.data.mkdir(parents=True, exist_ok=True)
    path = store.data / "worker.lock"
    with path.open("w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="worker is already running"):
            service_worker.run_worker(store, stop_event=SteppedStop(cycles=1))
    assert instances == []
    service_worker.run_worker(store, stop_event=SteppedStop(cycles=1))
    assert len(instances) == 1
    assert instances[0].shutdown_calls == 1


def test_lock_excludes_other_process_until_owned_runner_shutdown_finishes(store, fake_runner):
    runner_type, instances = fake_runner
    observations = []
    code = (
        "import fcntl, sys\n"
        "with open(sys.argv[1], 'r+') as lock:\n"
        "    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    except BlockingIOError: sys.exit(23)\n"
    )

    def probe():
        return subprocess.run(
            [sys.executable, "-c", code, str(store.data / "worker.lock")],
            capture_output=True,
            timeout=5,
            check=False,
        ).returncode

    runner_type.start_hook = lambda self: observations.append(probe())
    runner_type.shutdown_hook = lambda self: observations.append(probe())
    service_worker.run_worker(store, stop_event=SteppedStop(cycles=1))
    path = store.data / "worker.lock"
    inode = path.stat().st_ino
    assert observations == [23, 23]
    assert probe() == 0
    assert path.read_text().strip() == str(os.getpid())
    service_worker.run_worker(store, stop_event=SteppedStop(cycles=1))
    assert path.stat().st_ino == inode
    assert len(instances) == 2


def test_worker_lock_does_not_follow_symlink_or_overwrite_target(store, fake_runner, tmp_path):
    _, instances = fake_runner
    store.data.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "unrelated.txt"
    target.write_text("Do not modify")
    (store.data / "worker.lock").symlink_to(target)
    with pytest.raises(OSError):
        service_worker.run_worker(store, stop_event=SteppedStop(cycles=1))
    assert target.read_text() == "Do not modify"
    assert instances == []


def test_malformed_poll_is_logged_and_waits_before_retrying_healthy_work(
    store, fake_runner, monkeypatch, caplog
):
    _, instances = fake_runner
    original_runs = store.runs
    scans = []
    added = []

    def flaky_runs():
        scans.append(1)
        if len(scans) == 3:
            raise ValueError("Invalid run record: malformed JSON")
        return original_runs()

    monkeypatch.setattr(store, "runs", flaky_runs)

    def after_wait(cycle):
        if cycle == 1:
            added.append(new_run(store))

    stop = SteppedStop(cycles=3, callback=after_wait)
    service_worker.run_worker(store, stop_event=stop, interval=0.25)
    assert queued_ids(instances[0]) == [added[0]["id"]]
    assert stop.waits == [0.25, 0.25, 0.25]
    assert "Invalid run record: malformed JSON" in caplog.text
    assert "retrying on the next worker poll" in caplog.text


def test_malformed_individual_record_does_not_prevent_healthy_queue_discovery(
    store, fake_runner, monkeypatch, caplog
):
    runner_type, instances = fake_runner
    healthy = new_run(store)
    monkeypatch.setattr(store, "runs", lambda: [{"id": "malformed"}, healthy])
    # Recovery is separately covered by Runner tests; isolate the poll boundary.
    runner_type.start = lambda self: setattr(self, "start_calls", self.start_calls + 1)
    stop = SteppedStop(cycles=2)
    service_worker.run_worker(store, stop_event=stop, interval=0.25)
    assert queued_ids(instances[0]) == [healthy["id"]]
    assert stop.waits == [0.25, 0.25]
    assert "Cannot process persisted run" in caplog.text


def test_startup_failure_shuts_down_once_restores_handlers_and_releases_lock(store, fake_runner):
    runner_type, instances = fake_runner
    originals = {value: signal.getsignal(value) for value in (signal.SIGINT, signal.SIGTERM)}

    def fail(self):
        raise ValueError("Malformed persisted startup record")

    runner_type.start_hook = fail
    with pytest.raises(ValueError, match="Malformed persisted startup record"):
        service_worker.run_worker(store, stop_event=SteppedStop(cycles=1))
    assert instances[0].start_calls == instances[0].shutdown_calls == 1
    assert all(signal.getsignal(value) is handler for value, handler in originals.items())
    runner_type.start_hook = None
    service_worker.run_worker(store, stop_event=SteppedStop(cycles=1))
    assert len(instances) == 2


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_signal_handler_stops_only_owned_runner_and_is_restored(store, fake_runner, signum):
    runner_type, instances = fake_runner
    originals = {
        value: signal.getsignal(value) for value in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    stop = threading.Event()

    def request_signal(self):
        # Invoke the installed handler directly. Never signal pytest or another process.
        signal.getsignal(signum)(signum, None)

    runner_type.start_hook = request_signal
    service_worker.run_worker(store, stop_event=stop)
    assert stop.is_set()
    assert instances[0].shutdown_calls == 1
    assert instances[0].cancel_calls == []
    assert all(signal.getsignal(value) is handler for value, handler in originals.items())


def test_injected_stop_event_interrupts_background_worker_poll_wait(store, fake_runner):
    runner_type, instances = fake_runner
    started, stop = threading.Event(), threading.Event()
    errors = []
    runner_type.start_hook = lambda self: started.set()

    def execute():
        try:
            service_worker.run_worker(store, stop_event=stop, interval=30)
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=execute, daemon=True)
    thread.start()
    try:
        assert started.wait(2)
    finally:
        stop.set()
        thread.join(timeout=2)
    assert not thread.is_alive()
    assert errors == []
    assert instances[0].shutdown_calls == 1


@pytest.mark.parametrize("interval", [0, -1, float("nan"), float("inf"), True])
def test_invalid_poll_interval_rejects_before_creating_worker_state(store, fake_runner, interval):
    _, instances = fake_runner
    with pytest.raises(ValueError, match="finite positive number"):
        service_worker.run_worker(store, interval=interval)
    assert not (store.data / "worker.lock").exists()
    assert instances == []
