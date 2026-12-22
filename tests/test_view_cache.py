import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from hc.view_cache import ViewCache, file_version, record_version


def test_file_changes_refresh_views_and_returned_mutations_do_not_leak(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text("original")
    cache = ViewCache()
    reads = []

    def read():
        reads.append(1)
        return {"text": [path.read_text()]}

    first = cache.get(("audit",), (file_version(path),), read)
    first["text"].append("caller mutation")
    assert cache.get(("audit",), (file_version(path),), read) == {"text": ["original"]}
    assert len(reads) == 1
    replacement = tmp_path / "replacement"
    replacement.write_text("updated")
    replacement.replace(path)
    assert cache.get(("audit",), (file_version(path),), read) == {"text": ["updated"]}
    assert len(reads) == 2


def test_concurrent_requests_build_once():
    cache = ViewCache()
    started = threading.Event()
    release = threading.Event()
    calls = []

    def build():
        calls.append(1)
        started.set()
        assert release.wait(5)
        return {"count": 1}

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(cache.get, ("run",), (1,), build)
        assert started.wait(5)
        second = pool.submit(cache.get, ("run",), (1,), build)
        release.set()
        assert first.result() == second.result() == {"count": 1}
    assert calls == [1]


def test_failed_build_is_retried_and_old_entries_are_evicted():
    cache = ViewCache(limit=1)

    def fail():
        raise ValueError("unreadable")

    with pytest.raises(ValueError, match="unreadable"):
        cache.get(("a",), (1,), fail)
    assert cache.get(("a",), (1,), lambda: "a") == "a"
    assert cache.get(("b",), (1,), lambda: "b") == "b"
    assert cache.get(("a",), (1,), lambda: "rebuilt") == "rebuilt"


def test_snapshot_content_and_ttl_refresh_independent_edits(monkeypatch):
    assert record_version({"status": "running"}) != record_version({"status": "completed"})
    cache = ViewCache()
    current = [0]
    monkeypatch.setattr("hc.view_cache.time.monotonic", lambda: current[0])
    assert cache.get(("page",), (1,), lambda: "old", ttl=30) == "old"
    current[0] = 31
    assert cache.get(("page",), (1,), lambda: "changed", ttl=30) == "changed"
