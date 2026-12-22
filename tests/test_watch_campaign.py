import copy
import json
import sys

import pytest

from scripts import watch_campaign as campaign


def row(**changes):
    return {
        "id": "finished-run",
        "case_id": "03-dictate",
        "status": "completed",
        "artifacts": [{"name": "app.py"}],
        "app": {"status": "running", "pid": 123},
        **changes,
    }


class NoRequests:
    origin = "http://127.0.0.1:8420"

    def get(self, path):
        pytest.fail(f"Unexpected detail or API read: {path}")

    def post(self, path):
        pytest.fail(f"Unexpected API mutation: {path}")


@pytest.fixture
def no_manifest(monkeypatch):
    def reject(run):
        pytest.fail("Deferred case manifest must not be inspected")

    monkeypatch.setattr(campaign, "launch_kind", reject)


@pytest.mark.parametrize("start_apps", [True, False])
def test_deferred_running_app_gets_no_detail_manifest_start_capture_or_failed_check(
    no_manifest, capsys, start_apps
):
    watcher = campaign.Watcher(
        NoRequests(), interval=1, start_apps=start_apps, defer_cases=["03-dictate"]
    )
    candidate = row(validation={"browser_checks": [{"status": "failed", "name": "old check"}]})
    original = copy.deepcopy(candidate)
    watcher.process(candidate)
    watcher.process(candidate)
    assert candidate == original
    assert watcher.outcomes == {candidate["id"]: "deferred_for_review"}
    assert watcher.cleanup == set()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(events) == 1
    assert events[0]["event"] == "capture_deferred"
    assert events[0]["outcome"] == "deferred_for_review"


def test_deferred_case_with_no_artifacts_still_reports_review_deferral(no_manifest):
    watcher = campaign.Watcher(
        NoRequests(), interval=1, start_apps=True, defer_cases=["03-dictate"]
    )
    candidate = row(status="failed", artifacts=[])
    watcher.process(candidate)
    assert watcher.outcomes[candidate["id"]] == "deferred_for_review"


@pytest.mark.parametrize("already_present", [False, True])
def test_deferred_case_accepts_existing_or_later_manual_evidence_without_api_calls(
    no_manifest, capsys, already_present
):
    watcher = campaign.Watcher(
        NoRequests(), interval=1, start_apps=True, defer_cases=["03-dictate"]
    )
    candidate = row()
    if not already_present:
        watcher.process(candidate)
        assert watcher.outcomes[candidate["id"]] == "deferred_for_review"
    candidate["evidence"] = [{"name": "manual-review.png"}]
    watcher.process(candidate)
    watcher.process(candidate)
    assert watcher.outcomes[candidate["id"]] == "existing_evidence"
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert sum(event["event"] == "deferred_evidence_available" for event in events) == (
        0 if already_present else 1
    )


@pytest.mark.parametrize(
    "start_apps,app_status,expected_posts",
    [
        (True, "stopped", ["app/start", "capture", "app/stop"]),
        (False, "stopped", ["capture"]),
        (True, "running", ["capture"]),
    ],
)
def test_default_nondeferred_capture_and_no_app_start_behavior_are_unchanged(
    monkeypatch, start_apps, app_status, expected_posts
):
    candidate = row(case_id="02-quick", app={"status": app_status, "pid": 123})

    class Client(NoRequests):
        def __init__(self):
            self.posts = []
            self.gets = []

        def get(self, path):
            assert path == "/api/runs/finished-run"
            self.gets.append(path)
            return copy.deepcopy(candidate)

        def post(self, path):
            action = path.removeprefix("/api/runs/finished-run/")
            self.posts.append(action)
            if action == "app/start":
                candidate["app"] = {"status": "running", "pid": 456}
                return candidate["app"]
            if action == "app/stop":
                return {"status": "stopped"}
            assert action == "capture"
            return {"evidence": [{"name": "capture.png"}]}

    client = Client()
    monkeypatch.setattr(campaign, "launch_kind", lambda run: "web")
    watcher = campaign.Watcher(client, interval=1, start_apps=start_apps)
    watcher.process(candidate)
    assert client.posts == expected_posts
    assert len(client.gets) == (2 if "app/stop" in expected_posts else 1)
    assert watcher.outcomes[candidate["id"]] == "captured"
    assert watcher.cleanup == set()


def test_startup_reports_selected_cases_and_final_listing_upgrades_manual_evidence(
    no_manifest, capsys
):
    class Client(NoRequests):
        def __init__(self):
            self.calls = 0

        def get(self, path):
            assert path == "/api/runs"
            self.calls += 1
            return [row(**({"evidence": [{"name": "manual.png"}]} if self.calls == 2 else {}))]

    client = Client()
    watcher = campaign.Watcher(
        client,
        interval=1,
        start_apps=True,
        defer_cases=["09-private", "03-dictate", "08-shinbone", "03-dictate"],
    )
    assert watcher.run() == 0
    assert client.calls == 2
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[0]["event"] == "watch_start"
    assert events[0]["defer_cases"] == ["03-dictate", "08-shinbone", "09-private"]
    assert events[-1]["event"] == "watch_complete"
    assert events[-1]["archive_outcomes"] == {"existing_evidence": 1}


def test_profile_watch_lists_only_its_profiles_instead_of_every_run(no_manifest):
    class Client(NoRequests):
        def __init__(self):
            self.paths = []

        def get(self, path):
            self.paths.append(path)
            evidence = {"evidence": [{"name": "manual.png"}]} if len(self.paths) == 2 else {}
            return [row(profile_id="wanted", **evidence)]

    client = Client()
    watcher = campaign.Watcher(
        client, interval=1, start_apps=True, defer_cases=["03-dictate"], profiles=["wanted"]
    )
    assert watcher.run() == 0
    # The unfiltered listing is several megabytes, so each watched profile is listed separately.
    assert client.paths == ["/api/runs?profile_id=wanted"] * 2


def test_exact_run_watch_polls_and_captures_only_selected_ids(monkeypatch):
    candidate = row(case_id="02-quick")

    class Client(NoRequests):
        def __init__(self):
            self.paths = []
            self.posts = []

        def get(self, path):
            self.paths.append(path)
            assert path == "/api/runs/finished-run"
            return copy.deepcopy(candidate)

        def post(self, path):
            self.posts.append(path)
            candidate["evidence"] = [{"name": "capture.png"}]
            return copy.deepcopy(candidate)

    client = Client()
    monkeypatch.setattr(campaign, "launch_kind", lambda _run: "terminal")
    watcher = campaign.Watcher(
        client, interval=1, start_apps=False, run_ids=["finished-run", "finished-run"]
    )
    assert watcher.run() == 0
    assert client.paths == ["/api/runs/finished-run"] * 2
    assert client.posts == ["/api/runs/finished-run/capture"]
    assert watcher.outcomes == {"finished-run": "captured"}


def test_empty_explicit_run_scope_does_not_watch_historical_runs():
    watcher = campaign.Watcher(NoRequests(), interval=1, start_apps=False, run_ids=[])
    assert watcher.run() == 0
    assert watcher.outcomes == {}


@pytest.mark.parametrize(
    "changes,outcome",
    [
        (
            {"presentation": {"kind": "web", "can_capture": False}, "app": {"status": "stopped"}},
            "deferred_for_review",
        ),
        ({"case_snapshot": {"data_scope": "internal"}}, "deferred_for_review"),
        ({"presentation": {"kind": "unavailable", "can_capture": False}}, "capture_unavailable"),
    ],
)
def test_exact_run_capture_skips_unavailable_targets(changes, outcome, no_manifest):
    candidate = row(case_id="unreviewed", **changes)
    watcher = campaign.Watcher(
        NoRequests(), interval=1, start_apps=False, run_ids=[candidate["id"]]
    )
    watcher.process(candidate)
    assert watcher.outcomes == {"finished-run": outcome}


def test_watcher_starts_server_resolved_vite_without_a_generated_manifest(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    candidate = row(
        workspace=str(workspace), presentation={"kind": "web", "source": "inferred_vite"}
    )
    assert campaign.launch_kind(candidate) == "web"
    candidate["presentation"]["source"] = "artifact"
    assert campaign.launch_kind(candidate) is None


def test_offline_preview_does_not_prevent_requested_runtime_capture(monkeypatch):
    candidate = row(
        case_id="02-quick",
        evidence=[{"id": "preview", "name": "preview.png"}],
        validation={
            "browser_checks": [
                {"id": "preview", "evidence_id": "preview", "scope": "offline_initial_view_only"}
            ]
        },
    )

    class Client(NoRequests):
        def get(self, _path):
            return copy.deepcopy(candidate)

        def post(self, path):
            assert path.endswith("/capture")
            return {"evidence": [{"id": "runtime"}]}

    monkeypatch.setattr(campaign, "launch_kind", lambda _run: None)
    watcher = campaign.Watcher(Client(), interval=1, start_apps=False)
    watcher.process(candidate)
    assert watcher.outcomes[candidate["id"]] == "captured"


def test_offline_preview_does_not_make_a_failed_runtime_capture_succeed(monkeypatch):
    candidate = row(
        case_id="02-quick",
        evidence=[{"id": "preview", "name": "preview.png"}],
        validation={
            "browser_checks": [
                {"id": "preview", "evidence_id": "preview", "scope": "offline_initial_view_only"}
            ]
        },
    )

    class Client(NoRequests):
        def get(self, _path):
            return copy.deepcopy(candidate)

        def post(self, path):
            assert path.endswith("/capture")
            return {
                **copy.deepcopy(candidate),
                "validation": {
                    "browser_checks": [
                        *candidate["validation"]["browser_checks"],
                        {"id": "runtime", "status": "failed"},
                    ]
                },
            }

    monkeypatch.setattr(campaign, "launch_kind", lambda _run: None)
    watcher = campaign.Watcher(Client(), interval=1, start_apps=False)
    watcher.process(candidate)
    assert watcher.outcomes[candidate["id"]] == "capture_failed"


def test_offline_preview_does_not_replace_deferred_runtime_review(no_manifest):
    watcher = campaign.Watcher(
        NoRequests(), interval=1, start_apps=True, defer_cases=["03-dictate"]
    )
    candidate = row(
        evidence=[{"id": "preview", "name": "preview.png"}],
        validation={
            "browser_checks": [
                {"id": "preview", "evidence_id": "preview", "scope": "offline_initial_view_only"}
            ]
        },
    )
    watcher.process(candidate)
    assert watcher.outcomes[candidate["id"]] == "deferred_for_review"


@pytest.mark.parametrize(
    "invalid_id", ["", "../03-dictate", "/absolute", "two words", "bad\nid", "x" * 152]
)
def test_invalid_case_id_is_rejected_before_constructing_client(monkeypatch, invalid_id):
    monkeypatch.setattr(
        campaign, "Client", lambda url: pytest.fail("Invalid ID must not start API client")
    )
    monkeypatch.setattr(sys, "argv", ["watch_campaign.py", "--defer-case", invalid_id])
    with pytest.raises(SystemExit) as error:
        campaign.main()
    assert error.value.code == 2
