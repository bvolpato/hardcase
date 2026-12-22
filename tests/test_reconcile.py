import hashlib
from types import SimpleNamespace

import pytest

import hc.reconcile as reconcile_module
from hc.portable import export_results
from hc.reconcile import reconcile_store, retry_plan, revalidate
from hc.store import Store

MOON = """---
id: 13-moon-vending-machine
title: Moon Vending Machine
tags: [toy, no-internal-data]
data_scope: none
timeout_seconds: 600
artifact_patterns: [13_moon_vending_machine.svg]
---
One SVG.
"""
INTERNAL_CASE = """---
id: 09-private
title: Private Case
tags: [internal-data]
data_scope: internal
timeout_seconds: 600
artifact_patterns: ["**/*.html"]
---
Internal task.
"""
PROFILE = {"id": "codex-test", "harness": "codex", "model": "test-model", "effort": "high"}
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>'


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path)
    store.save_case("13-moon-vending-machine", MOON)
    store.save_case("09-private", INTERNAL_CASE)
    (tmp_path / "profiles.yaml").write_text(
        "profiles:\n  - {id: codex-test, harness: codex, model: test-model, effort: high}\n"
    )
    (tmp_path / "suites.yaml").write_text("all: [13-moon-vending-machine, 09-private]\n")
    return store


def finished(store, case_id="13-moon-vending-machine", *, at, files=(), **fields):
    run = store.new_run(store.case(case_id), PROFILE)
    artifacts = []
    for name in files:
        path = store.run_dir(run["id"]) / "artifacts" / "workspace" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(SVG)
        artifacts.append(
            {
                "path": f"workspace/{name}",
                "name": name,
                "size": len(SVG),
                "sha256": hashlib.sha256(SVG).hexdigest(),
                "provenance": {"source": "workspace", "path": name},
            }
        )
    values = {"status": "completed", "created_at": at, "started_at": at, "artifacts": artifacts}
    return store.update_run(run["id"], **{**values, **fields})


def cell(report, case_id):
    return next(item for item in report["coverage"]["cells"] if item["case_id"] == case_id)


def test_apply_replaces_content_checks_but_keeps_imported_qa_and_history(store):
    qa = {"id": "qa-1", "name": "Independent SVG QA", "status": "partial", "imported_at": "x"}
    run = finished(
        store,
        at="2026-09-01T00:00:00Z",
        files=["13_moon_vending_machine.svg"],
        validation={
            "status": "unverified",
            "checks": [{"name": "content_validation", "status": "unverified", "detail": ""}, qa],
            "browser_checks": [{"status": "passed"}],
        },
    )
    change = revalidate(store, run)
    assert (change["from"], change["to"], change["applied"]) == ("unverified", "passed", False)
    assert store.run(run["id"])["validation"]["status"] == "unverified"

    assert revalidate(store, store.run(run["id"]), apply=True)["applied"] is True
    record = store.run(run["id"])
    assert record["validation"]["status"] == "passed"
    assert [item["name"] for item in record["validation"]["checks"]] == [
        "svg_document",
        "Independent SVG QA",
    ]
    assert record["validation"]["browser_checks"] == [{"status": "passed"}]
    assert record["validation_history"][-1]["status"] == "unverified"
    assert revalidate(store, record, apply=True) is None


def test_coverage_uses_the_latest_attempt_and_never_queues_production_data(store):
    finished(store, at="2026-09-01T00:00:00Z", files=["13_moon_vending_machine.svg"])
    capacity = finished(
        store,
        at="2026-09-02T00:00:00Z",
        status="failed",
        error="Selected model is at capacity. Please try a different model.",
    )
    finished(
        store,
        "09-private",
        at="2026-09-01T00:00:00Z",
        status="cancelled",
        started_at=None,
        error="Cancelled before execution.",
    )
    report = reconcile_store(store, worker_alive=True)
    moon, private_cell = cell(report, "13-moon-vending-machine"), cell(report, "09-private")
    assert (moon["outcome"], moon["run_id"], moon["retryable"]) == (
        "infrastructure",
        capacity["id"],
        True,
    )
    assert (private_cell["outcome"], private_cell["attempts"], private_cell["retryable"]) == (
        "not_run",
        0,
        False,
    )
    [submission] = retry_plan(report)
    assert submission["case_ids"] == ["13-moon-vending-machine"]
    assert submission["retry_of"] == capacity["id"]
    assert "at capacity" in submission["retry_reason"]


def test_a_completed_run_that_declines_without_files_counts_as_refused(store):
    run = finished(store, at="2026-09-01T00:00:00Z")
    (store.run_dir(run["id"]) / "last-message.txt").write_text(
        "I can't complete this task under the model constraint."
    )
    moon = cell(reconcile_store(store, worker_alive=True), "13-moon-vending-machine")
    assert (moon["outcome"], moon["retryable"]) == ("refused", True)


def test_a_glob_case_that_captured_only_hardcase_instructions_is_not_covered(store):
    # Bits captures **/*.md, so Hardcase's own instruction files are always archived.
    store.save_case(
        "07-bits",
        MOON.replace("13-moon-vending-machine", "07-bits").replace(
            "[13_moon_vending_machine.svg]", '["**/*.md"]'
        ),
    )
    run = store.new_run(store.case("07-bits"), PROFILE)
    directory = store.run_dir(run["id"])
    artifacts = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        path = directory / "artifacts" / "workspace" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Hardcase isolated execution\n")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        artifacts.append({"path": f"workspace/{name}", "size": 30, "sha256": digest})
    at = "2026-09-01T00:00:00Z"
    store.update_run(
        run["id"], status="completed", created_at=at, started_at=at, artifacts=artifacts
    )
    (directory / "last-message.txt").write_text("I can't build this under the model constraint.")
    bits = cell(reconcile_store(store, cases=["07-bits"], worker_alive=True), "07-bits")
    assert (bits["outcome"], bits["retryable"]) == ("refused", True)


def test_changed_bytes_and_workerless_queued_runs_are_reported(store):
    run = finished(store, at="2026-09-01T00:00:00Z", files=["13_moon_vending_machine.svg"])
    archived = store.run_dir(run["id"]) / "artifacts" / "workspace" / "13_moon_vending_machine.svg"
    archived.write_bytes(SVG + b" ")
    queued = store.new_run(store.case("13-moon-vending-machine"), PROFILE)
    report = reconcile_store(store, worker_alive=False)
    assert [(item["run_id"], item["problem"]) for item in report["integrity"]] == [
        (run["id"], "bytes differ from the recorded SHA-256")
    ]
    assert [item["run_id"] for item in report["stale"]] == [queued["id"]]


def test_published_results_drift_lists_unpublished_and_outdated_runs(store, tmp_path):
    published = finished(
        store,
        at="2026-09-01T00:00:00Z",
        files=["13_moon_vending_machine.svg"],
        validation={"status": "unverified", "checks": []},
    )
    export_results(store, tmp_path / "results")
    later = finished(store, at="2026-09-02T00:00:00Z", files=["13_moon_vending_machine.svg"])
    export = reconcile_store(store, bundle=tmp_path / "results", worker_alive=True)["export"]
    assert export["unexported"] == [later["id"]]
    assert export["outdated"] == [
        {
            "run_id": published["id"],
            "published": ["completed", "unverified", 0],
            "local": ["completed", "passed", 0],
        }
    ]


def test_results_without_a_screenshot_and_captures_taken_after_publishing_are_reported(
    store, tmp_path
):
    run = finished(store, at="2026-09-01T00:00:00Z", files=["13_moon_vending_machine.svg"])
    # Publish the reconciled record, as append-results does after reconcile --apply.
    reconcile_store(store, apply=True, worker_alive=True)
    export_results(store, tmp_path / "results")
    report = reconcile_store(store, bundle=tmp_path / "results", worker_alive=True)
    assert cell(report, "13-moon-vending-machine")["screenshot"] is False
    assert report["export"]["outdated"] == []
    shot = store.run_dir(run["id"]) / "evidence" / "capture.png"
    shot.write_bytes(b"png")
    entry = {"path": "evidence/capture.png", "kind": "image", "size": 3}
    store.update_run(run["id"], evidence=[{**entry, "sha256": hashlib.sha256(b"png").hexdigest()}])
    report = reconcile_store(store, bundle=tmp_path / "results", worker_alive=True)
    assert cell(report, "13-moon-vending-machine")["screenshot"] is True
    assert [item["run_id"] for item in report["export"]["outdated"]] == [run["id"]]


def test_paid_automatic_retries_stop_at_the_attempt_limit():
    gap = {
        "retryable": True,
        "attempts": 2,
        "case_id": "01-pelican",
        "profile_id": "profile",
        "run_id": None,
        "outcome": "not_run",
        "detail": "",
    }
    report = {"coverage": {"cells": [gap, {**gap, "attempts": 3}, {**gap, "retryable": False}]}}
    # Every submission is a real model run, so the limit is the only bound on that spend.
    assert [item["case_ids"] for item in retry_plan(report)] == [["01-pelican"]]
    assert retry_plan(report, max_attempts=2) == []
    assert len(retry_plan(report, max_attempts=4)) == 2


@pytest.mark.parametrize(
    "command, alive",
    [
        (["python", "hardcase.py", "worker", "--workers", "4"], True),
        (["python", "hardcase.py", "serve"], True),
        (["python", "hardcase.py", "serve", "--external-worker"], False),
        (["python", "other.py", "worker"], False),
    ],
)
def test_worker_alive_reads_the_lock_owner_without_a_process_scan(
    tmp_path, monkeypatch, command, alive
):
    def no_scan(*args, **kwargs):
        raise AssertionError("The lock owner already answers this")

    monkeypatch.setattr(reconcile_module.psutil, "process_iter", no_scan)
    monkeypatch.setattr(
        reconcile_module.psutil, "Process", lambda pid: SimpleNamespace(cmdline=lambda: command)
    )
    store = SimpleNamespace(data=tmp_path)
    assert reconcile_module._worker_alive(store) is False  # No lock was ever written.
    (tmp_path / "worker.lock").write_text("123\n", encoding="utf-8")
    assert reconcile_module._worker_alive(store) is alive


def test_worker_alive_is_false_when_the_lock_owner_is_gone(tmp_path, monkeypatch):
    def gone(pid):
        raise reconcile_module.psutil.NoSuchProcess(pid)

    monkeypatch.setattr(reconcile_module.psutil, "Process", gone)
    (tmp_path / "worker.lock").write_text("123\n", encoding="utf-8")
    assert reconcile_module._worker_alive(SimpleNamespace(data=tmp_path)) is False
