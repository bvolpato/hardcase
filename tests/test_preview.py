import hashlib
import os
import shutil
import socket
import struct
import sys
import zlib
from pathlib import Path

import pytest

from hc import preview
from hc.store import Store

CASE = """---
id: example
title: Preview fixture
data_scope: none
artifact_patterns: [index.html]
---

Render the page.
"""
PROFILE = {"id": "fixture", "harness": "custom", "model": "fixture", "effort": "high"}


def png():
    def chunk(kind, content):
        return (
            struct.pack(">I", len(content))
            + kind
            + content
            + struct.pack(">I", zlib.crc32(kind + content) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff"))
        + chunk(b"IEND", b"")
    )


PNG = png()


def saved_page(
    tmp_path, html=b"<html><body>Saved page</body></html>", assets=None, *, entry="index.html"
):
    store = Store(tmp_path)
    store.save_case("example", CASE)
    run = store.new_run(store.case("example"), PROFILE)
    artifacts = []
    for name, content in {entry: html, **(assets or {})}.items():
        relative = f"workspace/{name}"
        target = store.run_dir(run["id"]) / "artifacts" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        artifacts.append(
            {
                "path": relative,
                "name": name,
                "mime": "text/html" if name.endswith(".html") else "image/svg+xml",
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    run = store.update_run(
        run["id"],
        status="completed",
        artifacts=artifacts,
        validation={"status": "passed", "checks": [{"name": "content", "status": "passed"}]},
    )
    return store, run


def fake_capture(payload, _should_stop):
    Path(payload["screenshot"]).write_bytes(PNG)
    return {"status": "passed", "images": {"loaded": 1, "broken": 0}}


def test_backfill_records_a_same_run_preview_and_repairs_changed_evidence(tmp_path, monkeypatch):
    store, run = saved_page(tmp_path)
    monkeypatch.setattr(preview, "_sandboxed_capture", fake_capture)

    outcome, updated = preview.backfill_static_preview(store, run["id"])
    assert outcome == "captured"
    check = updated["validation"]["browser_checks"][0]
    image = updated["evidence"][0]
    assert check["scope"] == "offline_initial_view_only"
    assert check["artifact_path"] == "workspace/index.html"
    assert check["evidence_id"] == image["id"]
    assert image["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert updated["validation"]["status"] == "passed"
    assert updated["status"] == "completed"

    assert preview.backfill_static_preview(store, run["id"])[0] == "existing"
    (store.run_dir(run["id"]) / image["path"]).write_bytes(b"changed")
    outcome, repaired = preview.backfill_static_preview(store, run["id"])
    assert outcome == "captured"
    assert len(repaired["validation"]["browser_checks"]) == 2
    assert repaired["evidence"][-1]["sha256"] == hashlib.sha256(PNG).hexdigest()


def test_capture_does_not_execute_generated_app_or_fabricate_a_screenshot(tmp_path, monkeypatch):
    store, run = saved_page(tmp_path)
    case = {**run["case_snapshot"], "launch": {"kind": "web", "command": ["python", "server.py"]}}
    monkeypatch.setattr(preview, "_sandboxed_capture", lambda *_: pytest.fail("No app should run"))
    assert preview.capture_static_preview(store, run, case) is None


def test_capture_uses_archived_dist_page_for_a_launchable_web_app(tmp_path, monkeypatch):
    store, run = saved_page(
        tmp_path,
        b'<html><body><img src="/assets/icon.svg"></body></html>',
        {"dist/assets/icon.svg": b"<svg></svg>"},
        entry="dist/index.html",
    )
    case = {**run["case_snapshot"], "launch": {"kind": "web", "command": ["python", "server.py"]}}
    monkeypatch.setattr(preview, "_sandboxed_capture", fake_capture)

    check, image = preview.capture_static_preview(store, run, case)

    assert check["artifact_path"] == "workspace/dist/index.html"
    assert check["evidence_id"] == image["id"]
    assert preview.capture_static_preview(store, run, {**case, "data_scope": "internal"}) is None


def test_missing_network_sandbox_records_unavailable_without_an_image(tmp_path, monkeypatch):
    store, run = saved_page(tmp_path)

    def unavailable(*_args):
        raise RuntimeError("No supported network sandbox is available")

    monkeypatch.setattr(preview, "_sandboxed_capture", unavailable)
    outcome, updated = preview.backfill_static_preview(store, run["id"])
    assert outcome == "unavailable"
    assert updated["evidence"] == []
    assert updated["validation"]["browser_checks"][0]["status"] == "unavailable"
    assert updated["status"] == "completed"


@pytest.mark.parametrize("status", ["failed", "timed_out", "cancelled"])
def test_finished_attempt_preview_is_not_limited_to_completed_status(tmp_path, monkeypatch, status):
    store, run = saved_page(tmp_path)
    run = store.update_run(run["id"], status=status)
    monkeypatch.setattr(preview, "_sandboxed_capture", fake_capture)

    check, image = preview.capture_static_preview(store, run, run["case_snapshot"])

    assert check["status"] == "passed"
    assert image is not None


def test_active_attempt_does_not_get_a_preview(tmp_path, monkeypatch):
    store, run = saved_page(tmp_path)
    run = store.update_run(run["id"], status="running")
    monkeypatch.setattr(preview, "_sandboxed_capture", lambda *_: pytest.fail("Run is active"))

    assert preview.capture_static_preview(store, run, run["case_snapshot"]) is None


@pytest.mark.skipif(
    sys.platform != "darwin"
    or not shutil.which("sandbox-exec")
    or not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
    reason="This real-browser check requires the macOS network sandbox and browser cache",
)
def test_real_preview_loads_archived_image_and_blocks_network(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.5)
        port = listener.getsockname()[1]
        html = (
            f'<html><body>Visual fixture<img src="logo.svg"><img src="/logo.svg">'
            f'<img src="http://127.0.0.1:{port}/external.png">'
            f'<script>fetch("http://127.0.0.1:{port}/api").catch(() => {{}})</script>'
            "</body></html>"
        ).encode()
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="red"/></svg>'
        store, run = saved_page(tmp_path, html, {"logo.svg": svg})
        check, image = preview.capture_static_preview(store, run, run["case_snapshot"])
        assert check["status"] == "partial", check.get("error")
        assert check["images"]["loaded"] == 2
        assert check["images"]["broken"] == 1
        assert image and (store.run_dir(run["id"]) / image["path"]).is_file()
        (store.run_dir(run["id"]) / "artifacts/workspace/logo.svg").write_text("changed")
        changed, _ = preview.capture_static_preview(store, run, run["case_snapshot"])
        assert changed["status"] == "partial"
        assert changed["images"]["loaded"] == 0
        assert changed["blocked_requests"]["unreadable"] > 0
        with pytest.raises(TimeoutError):
            listener.accept()
