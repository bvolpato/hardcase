from __future__ import annotations

import hashlib
import json
import threading
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from hc import maintenance
from hc.portable import export_results, merge_results, pack_results
from hc.runner import Runner
from hc.store import Store

PROFILE = {"id": "test", "harness": "codex", "model": "test-model", "effort": "high"}


@pytest.fixture
def publication(tmp_path, monkeypatch):
    monkeypatch.setenv("HARDCASE_PUBLISHED_CACHE", str(tmp_path / "cache"))
    store = Store(tmp_path / "project")
    case = store.save_case(
        "example",
        "---\nid: example\ntags: [toy, no-internal-data]\ndata_scope: none\n---\nBuild an app.\n",
    )
    count = 0

    def publish(*, run_id=None):
        nonlocal count
        count += 1
        run = store.run(run_id) if run_id else store.new_run(case, PROFILE)
        workspace = store.run_dir(run["id"]) / "workspace"
        (workspace / "index.html").write_text(f"<!doctype html><p>Output {count}</p>")
        store.update_run(run["id"], status="completed")
        tree, packed = tmp_path / f"tree-{count}", tmp_path / f"packed-{count}"
        export_results(store, tree, run_ids=[run["id"]])
        if not (store.root / "results").exists():
            pack_results(store, tree, store.root / "results")
            return run["id"], None
        pack_results(store, tree, packed)
        report = merge_results(store, store.root / "results", packed, replace=run_id is not None)
        return run["id"], report

    return store, publish


def test_publication_automatically_keeps_latest_backup_and_retains_previous_metadata(publication):
    store, publish = publication
    publish()
    _, previous = publish()
    old_manifest = (Path(previous["backup"]) / "manifest.json").read_bytes()
    local_records = store.runs()
    _, latest = publish()
    assert previous["backup"] != latest["backup"]
    assert latest["maintenance"]["removed"]
    assert len(list((store.data / "migrations").iterdir())) == 1
    [retained] = (store.data / "retention/migrations").glob("*.zip")
    with zipfile.ZipFile(retained) as handle:
        assert handle.read("original/manifest.json") == old_manifest
    assert store.runs()[1:] == local_records
    assert len(store.published.ids()) == 3


def test_replaced_run_version_is_retained_once_and_the_duplicate_backup_is_removed(publication):
    store, publish = publication
    first, _ = publish()
    _, initial = publish()
    old = next(Path(initial["backup"]).rglob(f"{first}.zip")).read_bytes()
    _, replaced = publish(run_id=first)
    # Both backups hold the replaced version of the first run. Each new publication prunes.
    _, latest = publish()
    assert latest["maintenance"]["retained_archives"] == 1
    assert [path.name for path in (store.data / "migrations").iterdir()] == [
        Path(latest["backup"]).parent.name
    ]
    [retained] = (store.data / "retention/migrations/archives").iterdir()
    assert retained.read_bytes() == old
    assert retained.name == f"{hashlib.sha256(old).hexdigest()}.zip"
    assert next((store.root / "results").rglob(f"{first}.zip")).read_bytes() != old
    assert not Path(replaced["backup"]).exists()
    assert len(store.published.ids()) == 3


@pytest.mark.parametrize("reason", ["corrupt_backup", "corrupt_live", "incomplete"])
def test_maintenance_preserves_corrupt_and_incomplete_backups(publication, reason):
    store, publish = publication
    first, _ = publish()
    _, report = publish()
    backup = Path(report["backup"]).parent
    if reason == "corrupt_backup":
        next((backup / "original").rglob("*.zip")).write_bytes(b"corrupt")
    elif reason == "corrupt_live":
        next((store.root / "results").rglob(f"{first}.zip")).write_bytes(b"corrupt")
    elif reason == "incomplete":
        (backup / "completed.json").unlink()
    if reason == "corrupt_live":
        # A newer receipt makes the old backup eligible without attempting a corrupt merge.
        latest = store.data / "migrations/newer"
        latest.mkdir()
        (latest / "completed.json").write_text(
            json.dumps({"target": str(store.root / "results"), "completed_at": "9999"})
        )
    else:
        publish()
    result = maintenance.maintain(store)
    assert backup.is_dir()
    assert result["migrations"]["kept"]
    assert report["backup"] == str(backup / "original")


def test_dry_run_preserves_eligible_backup_and_does_not_write_report(publication, monkeypatch):
    store, publish = publication
    publish()
    publish()
    with monkeypatch.context() as patched:
        patched.setattr(maintenance, "_prune_migrations", lambda *args, **kwargs: {})
        publish()
    preview = maintenance.maintain(store, dry_run=True)
    assert len(preview["migrations"]["removed"]) == 1
    assert preview["bytes_freed"] > 0
    assert len(list((store.data / "migrations").iterdir())) == 2
    assert not (store.data / "maintenance.json").exists()
    assert not (store.data / "retention").exists()
    applied = maintenance.maintain(store)
    assert applied["migrations"]["removed"] == preview["migrations"]["removed"]
    assert json.loads((store.data / "maintenance.json").read_text())["bytes_freed"] > 0


def test_maintenance_cannot_race_publication_or_another_cleanup(publication):
    store, _ = publication
    with maintenance.maintenance_lock(store):
        with pytest.raises(BlockingIOError):
            maintenance.maintain(store)
    assert not (store.data / "maintenance.json").exists()


def test_maintenance_loop_runs_immediately_and_retries_after_failure(publication, monkeypatch):
    store, _ = publication
    calls = Mock(side_effect=[ValueError("temporary failure"), {"bytes_freed": 0}])
    stop = threading.Event()
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            stop.set()

    monkeypatch.setattr(maintenance, "maintain", calls)
    monkeypatch.setattr(stop, "wait", wait)
    maintenance.maintenance_loop(store, stop)
    assert calls.call_count == 2
    assert waits == [maintenance.INTERVAL_SECONDS] * 2


def test_runner_owns_and_stops_automatic_maintenance(publication, monkeypatch):
    store, _ = publication
    called, ended = threading.Event(), threading.Event()

    def loop(store, stop):
        called.set()
        stop.wait(5)
        ended.set()

    monkeypatch.setattr("hc.runner.maintenance_loop", loop)
    runner = Runner(store, workers=1)
    try:
        runner.start()
        assert called.wait(2)
    finally:
        runner.shutdown()
    assert ended.is_set()
    assert not runner.maintenance_thread.is_alive()
