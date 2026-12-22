import copy

import pytest

from scripts.backfill_previews import backfill, has_image


class Client:
    origin = "http://127.0.0.1:8420"

    def __init__(
        self, *, kind="page", fail=False, internal=False, built=False, not_applicable=False
    ):
        self.run = {
            "id": "run",
            "case_id": "case",
            "status": "completed",
            "artifacts": [
                {
                    "path": "workspace/dist/index.html" if built else "index.html",
                    "mime": "text/html",
                }
            ],
            "case_snapshot": {"data_scope": "internal" if internal else "none"},
            "presentation": {
                "kind": kind,
                "can_capture": kind == "page",
                "can_start": kind == "web",
            },
        }
        self.posts = []
        self.fail = fail
        self.not_applicable = not_applicable

    def get(self, path):
        return [copy.deepcopy(self.run)] if path == "/api/runs" else copy.deepcopy(self.run)

    def post(self, path, *, body=None):
        self.posts.append((path, body))
        if path.endswith("/app/start"):
            self.run["app"] = {"status": "running", "pid": 123}
            return self.run["app"]
        if path.endswith("/app/stop"):
            self.run["app"] = {"status": "stopped"}
            return self.run["app"]
        if path.endswith("/preview"):
            if self.not_applicable:
                return {"outcome": "not_applicable", "run": copy.deepcopy(self.run)}
            if self.fail:
                return {"outcome": "unavailable", "run": copy.deepcopy(self.run)}
            if self.run.get("evidence"):
                return {"outcome": "existing", "run": copy.deepcopy(self.run)}
            self.run["evidence"] = [{"path": "poster.png", "mime": "image/png"}]
            return {"outcome": "captured", "run": copy.deepcopy(self.run)}
        assert path.endswith("/capture")
        if not self.fail:
            self.run["evidence"] = [{"path": "poster.png", "mime": "image/png"}]
        return copy.deepcopy(self.run)


def test_preview_plan_does_not_launch_or_capture():
    client = Client(kind="web")
    assert backfill(client, start_apps=True) == 0
    assert client.posts == []


@pytest.mark.parametrize("fail", [False, True])
def test_web_preview_stops_its_app_even_when_capture_fails(fail):
    client = Client(kind="web", fail=fail)
    assert backfill(client, apply=True, start_apps=True) == int(fail)
    assert client.posts == [
        ("/api/runs/run/app/start", None),
        ("/api/runs/run/capture", {"video_seconds": 0}),
        ("/api/runs/run/app/stop", None),
    ]


@pytest.mark.parametrize("change", ["internal", "active", "other_run", "needs_start"])
def test_preview_backfill_skips_outside_its_capture_scope(change):
    client = Client(
        internal=change == "internal",
        kind="web" if change in {"internal", "needs_start"} else "page",
    )
    if change == "active":
        client.run["status"] = "running"
    assert backfill(client, apply=True, run_ids=["other"] if change == "other_run" else []) == 0
    assert client.posts == []


def test_static_capture_is_idempotent_and_preserves_run_status():
    client = Client()
    assert backfill(client, apply=True) == 0
    assert backfill(client, apply=True) == 0
    assert client.posts == [("/api/runs/run/preview", None), ("/api/runs/run/preview", None)]
    assert client.run["status"] == "completed"


def test_static_page_is_captured_even_when_it_has_an_unrelated_image_asset():
    client = Client()
    client.run["artifacts"].append({"path": "logo.svg", "mime": "image/svg+xml"})
    assert backfill(client, apply=True) == 0
    assert client.posts == [("/api/runs/run/preview", None)]


def test_internal_static_page_uses_network_isolated_preview():
    client = Client(internal=True)
    assert backfill(client, apply=True) == 0
    assert client.posts == [("/api/runs/run/preview", None)]


def test_web_app_with_an_existing_image_is_not_started():
    client = Client(kind="web")
    client.run["artifacts"].append({"path": "screenshot.png", "mime": "image/png"})
    assert backfill(client, apply=True, start_apps=True) == 0
    assert client.posts == []


@pytest.mark.parametrize("start_apps", [False, True])
def test_archived_web_build_is_captured_without_starting_the_app(start_apps):
    client = Client(kind="web", built=True)
    assert backfill(client, apply=True, start_apps=start_apps) == 0
    assert client.posts == [("/api/runs/run/preview", None)]
    assert has_image(client.run)


def test_unusable_web_build_falls_back_to_explicit_app_start():
    client = Client(kind="web", built=True, not_applicable=True)
    assert backfill(client, apply=True) == 0
    assert client.posts == [("/api/runs/run/preview", None)]
    client.posts.clear()
    assert backfill(client, apply=True, start_apps=True) == 0
    assert client.posts == [
        ("/api/runs/run/preview", None),
        ("/api/runs/run/app/start", None),
        ("/api/runs/run/capture", {"video_seconds": 0}),
        ("/api/runs/run/app/stop", None),
    ]


def test_internal_web_build_still_requires_review():
    client = Client(kind="web", built=True, internal=True)
    assert backfill(client, apply=True, start_apps=True) == 0
    assert client.posts == []


def test_nonimage_mime_does_not_hide_missing_preview():
    assert not has_image({"artifacts": [{"path": "fake.png", "mime": "text/html"}]})
