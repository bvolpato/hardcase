from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hc.portable import export_results, hydrate_results, pack_results
from hc.server import make_app, make_artifact_app
from hc.store import Store

ORIGIN = "http://127.0.0.1:8420"
CASE = """---
id: example
title: Example
tags: [toy, no-internal-data]
data_scope: none
timeout_seconds: 600
---
Build an app.
"""
PROFILE = {"id": "test", "harness": "codex", "model": "test-model", "effort": "high"}
PAGE = b"<!doctype html><html><body><p>published output</p></body></html>"


@pytest.fixture
def published(tmp_path, monkeypatch):
    """A checkout that holds one run only as a results/ zip, as a fresh clone does."""
    monkeypatch.setenv("HARDCASE_PUBLISHED_CACHE", str(tmp_path / "cache"))
    author = Store(tmp_path / "author")
    case = author.save_case("example", CASE)
    run = author.new_run(case, PROFILE)
    directory = author.run_dir(run["id"])
    (directory / "workspace" / "app.py").write_bytes(b"print('generated')\n")
    (directory / "workspace" / "app.py").chmod(0o755)
    (directory / "events.jsonl").write_bytes(b'{"type":"thread.started"}\n')
    (directory / "artifacts" / "index.html").write_bytes(PAGE)
    (directory / "evidence" / "capture.txt").write_text("observed\n")
    author.update_run(
        run["id"],
        status="completed",
        artifacts=[{"path": "index.html", "sha256": hashlib.sha256(PAGE).hexdigest()}],
        evidence=[{"path": "evidence/capture.txt"}],
        app={"status": "running", "pid": 123},
    )
    export_results(author, tmp_path / "tree")
    viewer = Store(tmp_path / "viewer")
    viewer.save_case("example", CASE)
    (viewer.root / "profiles.yaml").write_text(json.dumps({"profiles": [PROFILE], "pricing": {}}))
    (viewer.root / "suites.yaml").write_text("quick: [example]\n")
    pack_results(author, tmp_path / "tree", viewer.root / "results")
    return viewer, run["id"]


def archive_of(viewer: Store, run_id: str) -> Path:
    return next((viewer.root / "results").rglob(f"{run_id}.zip"))


def test_published_run_is_listed_from_its_zip_and_unpacked_only_when_its_files_are_needed(
    published,
):
    viewer, run_id = published
    assert viewer.runs() == []
    [listed] = viewer.runs(published=True)
    assert listed["id"] == run_id and listed["app"] is None
    assert listed["portability"]["published_archive"] is True

    evidence = viewer.published.member(run_id, "evidence/capture.txt")
    assert evidence.read_text() == "observed\n"
    assert viewer.published.member(run_id, "evidence/../run.json") is None
    assert viewer.published.member(run_id, "evidence/missing.txt") is None
    assert viewer.published.unpacked(run_id) is None

    directory = viewer.run_dir(run_id)
    assert not directory.is_relative_to(viewer.data)
    assert (directory / "workspace" / "app.py").read_bytes() == b"print('generated')\n"
    assert (directory / "workspace" / "app.py").stat().st_mode & 0o777 == 0o755
    assert viewer.run(run_id)["workspace"] == str(directory / "workspace")
    # Changes land in the temporary copy, as a capture or app start would.
    assert viewer.update_run(run_id, error="note")["error"] == "note"
    assert viewer.run(run_id)["error"] == "note"


def test_local_archive_wins_and_lfs_pointer_files_are_not_served(published):
    viewer, run_id = published
    hydrate_results(viewer, viewer.root / "results")
    assert not viewer.is_published_only(run_id)
    assert viewer.run_dir(run_id).is_relative_to(viewer.data)
    assert [run["id"] for run in viewer.runs(published=True)] == [run_id]

    fresh = Store(viewer.root, data_dir=viewer.root / "empty-state")
    archive_of(fresh, run_id).write_text("version https://git-lfs.github.com/spec/v1\n")
    assert fresh.published.ids() == []
    assert fresh.runs(published=True) == []


def test_tampered_archive_is_rejected_without_leaving_an_unpacked_copy(published):
    viewer, run_id = published
    archive = archive_of(viewer, run_id)
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 0xFF
    archive.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="differs from its manifest"):
        viewer.run_dir(run_id)
    assert viewer.published.unpacked(run_id) is None


def test_listing_and_single_files_do_not_unpack_but_opening_the_run_does(published):
    viewer, run_id = published
    with TestClient(make_app(viewer, manage_runner=False), base_url=ORIGIN) as client:
        [listed] = client.get("/api/overview").json()["runs"]
        assert listed["id"] == run_id
        assert listed["presentation"]["kind"] == "unavailable"
        assert "Published run" in listed["presentation"]["reason"]
        with TestClient(make_artifact_app(viewer)) as artifacts:
            assert artifacts.get(f"/artifacts/{run_id}/index.html").content == PAGE
            assert artifacts.get(f"/evidence/{run_id}/capture.txt").text == "observed\n"
            assert artifacts.get(f"/evidence/{run_id}/%2e%2e/run.json").status_code == 404
        assert viewer.published.unpacked(run_id) is None

        detail = client.get(f"/api/runs/{run_id}").json()
        assert detail["presentation"]["kind"] == "page"
        assert viewer.published.unpacked(run_id) is not None


def test_single_file_preview_evicts_old_files_without_unpacking(published, monkeypatch):
    viewer, run_id = published
    cache = Path(os.environ["HARDCASE_PUBLISHED_CACHE"])
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache.chmod(0o700)
    old = cache / "old.files"
    old.mkdir(parents=True)
    (old / "large.png").write_bytes(b"old capture" * 100)
    monkeypatch.setattr("hc.published._cache_limit", lambda: 20)
    preview = viewer.published.member(run_id, "evidence/capture.txt")
    assert preview.read_text() == "observed\n"
    assert not old.exists()
    assert viewer.published.unpacked(run_id) is None


def test_preview_cache_hits_refresh_lru_order(published, monkeypatch):
    viewer, run_id = published
    preview = viewer.published.member(run_id, "evidence/capture.txt")
    directory = preview.parents[1]
    os.utime(directory, (1, 1))
    old = directory.parent / "other.files"
    old.mkdir()
    (old / "file").write_bytes(b"123456789")
    os.utime(old, (2, 2))
    viewer.published.member(run_id, "evidence/capture.txt")
    monkeypatch.setattr("hc.published._cache_limit", lambda: 10)
    viewer.published.trim_cache()
    assert preview.exists()
    assert not old.exists()


def test_cache_eviction_preserves_live_apps_but_not_stale_app_records(published, monkeypatch):
    viewer, _ = published
    cache = Path(os.environ["HARDCASE_PUBLISHED_CACHE"])
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache.chmod(0o700)
    for name, alive in (("stale", False), ("live", True)):
        directory = cache / name
        directory.mkdir(parents=True)
        (directory / "run.json").write_text(
            json.dumps({"app": {"status": "running", "alive": alive}})
        )
    monkeypatch.setattr("hc.published.app_alive", lambda app: app["alive"])
    monkeypatch.setattr("hc.published._cache_limit", lambda: 1)
    preview = viewer.published.trim_cache(dry_run=True)
    assert (cache / "stale").exists()
    assert preview["removed"] == [str(cache / "stale")]
    viewer.published.trim_cache()
    assert not (cache / "stale").exists()
    assert (cache / "live").exists()


def test_cache_pin_protects_dependency_restore_and_capture_before_app_ownership(
    published, monkeypatch
):
    viewer, run_id = published
    directory = viewer.run_dir(run_id)
    monkeypatch.setattr("hc.published._cache_limit", lambda: 1)
    with viewer.published.pin(run_id):
        assert viewer.published.trim_cache()["removed"] == []
        assert (directory / "workspace/app.py").exists()
    viewer.published.trim_cache()
    assert not directory.exists()
