from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from hc.server import contained_file, make_app, make_artifact_app
from hc.store import Store

ORIGIN = "http://127.0.0.1:8420"
CASE = """---
id: example
title: Original title
timeout_seconds: 60
tags: [example]
launch:
  command: [uv, run, original.py]
  kind: web
---

Build the original task.
"""
PROFILE = {
    "id": "test-profile",
    "name": "Test profile",
    "harness": "custom",
    "model": "isolated-test-model",
    "effort": "high",
}


class RecordingRunner:
    def __init__(self, store):
        self.store = store
        self.workers = 2
        self.calls = []

    def start(self):
        self.calls.append(("start",))

    def shutdown(self):
        self.calls.append(("shutdown",))

    def submit(self, case_ids, profiles, **options):
        self.calls.append(("submit", case_ids, profiles))
        return [
            self.store.new_run(self.store.case(case_id), profile)
            for case_id in dict.fromkeys(case_ids)
            for profile in profiles
        ]

    def cancel(self, run_id):
        self.calls.append(("cancel", run_id))
        return self.store.update_run(run_id, status="cancelled")


class RecordingRuntime:
    def opened(self, run_id, start_app):
        raise AssertionError("These tests render no video")

    def __init__(self):
        self.calls = []

    def shutdown(self):
        self.calls.append(("shutdown",))

    def start(self, run_id):
        self.calls.append(("start", run_id))
        return {"status": "running", "url": "http://127.0.0.1:9999"}

    def stop(self, run_id):
        self.calls.append(("stop", run_id))
        return {"status": "stopped"}

    def capture(self, run_id, *, video_seconds=None):
        self.calls.append(
            ("capture", run_id) if video_seconds is None else ("capture", run_id, video_seconds)
        )


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path)
    result.save_case("example", CASE)
    (tmp_path / "profiles.yaml").write_text(json.dumps({"profiles": [PROFILE], "pricing": {}}))
    (tmp_path / "suites.yaml").write_text("quick: [example]\n")
    return result


@pytest.fixture
def api(store):
    runner, runtime = RecordingRunner(store), RecordingRuntime()
    app = make_app(store, runner=runner, runtime=runtime)
    with TestClient(app, base_url=ORIGIN) as client:
        session = client.get("/api/session")
        assert session.status_code == 200
        yield SimpleNamespace(
            client=client,
            store=store,
            runner=runner,
            runtime=runtime,
            headers={"Origin": ORIGIN, "X-Hardcase-Token": session.json()["token"]},
        )


def create_run(store):
    return store.new_run(store.case("example"), PROFILE)


def test_session_is_json_uncached_and_requires_same_origin(api):
    response = api.client.get("/api/session")
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    assert len(response.json()["token"]) >= 32
    assert response.json()["artifact_origin"] == "http://127.0.0.1:8421"
    assert response.json()["capabilities"]["output_resolution"] is True
    assert response.json()["capabilities"]["conversation_view"] is True
    assert response.json()["capabilities"]["origin_retaining_artifact_previews"] is True
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    for origin in ("http://127.0.0.1:8421", "http://attacker.invalid", "null"):
        rejected = api.client.get("/api/session", headers={"Origin": origin})
        assert rejected.status_code == 403
        assert "token" not in rejected.json()


def archived_output_run(api, name, mime, content, *, status="completed"):
    run = create_run(api.store)
    case = dict(run["case_snapshot"])
    case.pop("launch", None)
    case["artifact_patterns"] = [name]
    path = api.store.run_dir(run["id"]) / "artifacts" / "workspace" / name
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    artifact = {
        "id": "primary-output",
        "name": name,
        "path": f"workspace/{name}",
        "mime": mime,
        "kind": "html" if mime == "text/html" else "image" if mime.startswith("image/") else "code",
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    return api.store.update_run(run["id"], status=status, case_snapshot=case, artifacts=[artifact])


def test_preview_check_uses_the_current_artifact_origin(api):
    run = archived_output_run(api, "result.html", "text/html", b"<html><body>Result</body></html>")
    check = {
        "id": "capture",
        "source": "artifact",
        "artifact_path": "workspace/result.html",
        "url": "http://127.0.0.1:9999/artifacts/old/path",
    }
    api.store.update_run(run["id"], validation={"browser_checks": [check]})
    result = api.client.get(f"/api/runs/{run['id']}").json()
    assert result["validation"]["browser_checks"][0]["url"] == (
        f"http://127.0.0.1:8421/artifacts/{run['id']}/workspace/result.html"
    )
    assert api.store.run(run["id"])["validation"]["browser_checks"][0] == check


def test_preview_endpoint_rejects_active_runs_and_returns_backfill_outcome(api, monkeypatch):
    run = create_run(api.store)
    response = api.client.post(f"/api/runs/{run['id']}/preview", headers=api.headers)
    assert response.status_code == 409

    finished = api.store.update_run(run["id"], status="completed")
    monkeypatch.setattr("hc.server.backfill_static_preview", lambda *_: ("existing", finished))
    response = api.client.post(f"/api/runs/{run['id']}/preview", headers=api.headers)
    assert response.status_code == 200
    assert response.json()["outcome"] == "existing"
    assert response.json()["run"]["id"] == run["id"]


@pytest.mark.parametrize(
    "name,mime,content,kind,video",
    [
        (
            "result.html",
            "text/html",
            b"<!doctype html><html><body>Result</body></html>",
            "page",
            True,
        ),
        (
            "result.svg",
            "image/svg+xml",
            b'<svg xmlns="http://www.w3.org/2000/svg"/>',
            "image",
            False,
        ),
    ],
)
def test_static_output_is_directly_openable_without_launch_or_record_mutation(
    api, monkeypatch, name, mime, content, kind, video
):
    run = archived_output_run(api, name, mime, content)
    original_error = "ValueError: No launchable app manifest or supported web entry point was found"
    before = api.store.update_run(run["id"], app={"status": "failed", "error": original_error})

    def no_process(*args, **kwargs):
        pytest.fail("Output discovery must not execute generated code")

    monkeypatch.setattr("subprocess.Popen", no_process)
    for response in (
        api.client.get(f"/api/runs/{run['id']}"),
        api.client.get("/api/overview"),
    ):
        assert response.status_code == 200
        payload = response.json()
        record = (
            next(row for row in payload["runs"] if row["id"] == run["id"])
            if "runs" in payload
            else payload
        )
        output = record["presentation"]
        assert output["kind"] == kind
        assert output["target"]["url"] == (
            f"http://127.0.0.1:8421/artifacts/{run['id']}/workspace/{name}"
        )
        assert output["target"]["id"] == "primary-output"
        assert output["launch"] is None and output["can_start"] is False
        assert output["can_capture"] is True
        assert output["can_record_video"] is video
        assert record["app"]["error"] == original_error
    assert api.store.run(run["id"]) == before
    assert api.runtime.calls == []


def test_bad_manifest_does_not_hide_static_page_in_api(api):
    run = archived_output_run(api, "result.html", "text/html", b"<html><body>Saved</body></html>")
    (api.store.run_dir(run["id"]) / "workspace" / "hardcase-app.json").write_text("{")
    response = api.client.get(f"/api/runs/{run['id']}")
    assert response.status_code == 200
    output = response.json()["presentation"]
    assert output["kind"] == "page" and output["target"]["id"] == "primary-output"
    assert output["warnings"] and output["launch"] is None
    assert output["can_start"] is False and output["can_capture"] is True
    assert api.store.run(run["id"]) == run and api.runtime.calls == []


def test_empty_saved_case_does_not_borrow_the_current_case_launch(api):
    run = archived_output_run(api, "result.html", "text/html", b"<html></html>")
    api.store.update_run(run["id"], case_snapshot={})
    output = api.client.get(f"/api/runs/{run['id']}").json()["presentation"]
    assert output["kind"] == "page" and output["launch"] is None
    assert output["can_start"] is False
    assert api.runtime.calls == []


@pytest.mark.parametrize("kind", ["web", "terminal"])
def test_launch_capabilities_distinguish_server_start_from_terminal_capture(api, kind):
    run = create_run(api.store)
    snapshot = dict(run["case_snapshot"])
    snapshot["launch"] = {"command": ["uv", "run", "original.py"], "kind": kind}
    api.store.update_run(run["id"], status="completed", case_snapshot=snapshot)
    output = api.client.get(f"/api/runs/{run['id']}").json()["presentation"]
    assert output["kind"] == kind and output["launch"]["kind"] == kind
    assert output["can_start"] is (kind == "web")
    assert output["can_capture"] is (kind == "terminal")
    assert output["can_record_video"] is False
    assert api.runtime.calls == []


def test_arbitrary_python_file_does_not_advertise_a_server(api):
    run = archived_output_run(api, "helper.py", "text/plain", b"print('data generator')\n")
    output = api.client.get(f"/api/runs/{run['id']}").json()["presentation"]
    assert output["kind"] == "unavailable" and output["target"] is None
    assert output["launch"] is None
    assert output["can_start"] is output["can_capture"] is output["can_record_video"] is False
    assert api.runtime.calls == []


@pytest.mark.parametrize("status", ["queued", "running"])
def test_active_run_output_does_not_offer_execution_or_capture(api, status):
    run = archived_output_run(api, "result.html", "text/html", b"<html></html>", status=status)
    output = api.client.get(f"/api/runs/{run['id']}").json()["presentation"]
    assert output["kind"] == "pending"
    assert output["can_start"] is output["can_capture"] is output["can_record_video"] is False
    assert api.runtime.calls == []


@pytest.mark.parametrize("status", ["completed", "running"])
def test_conversation_projects_native_tool_events_without_rewriting_the_run(api, status):
    run = create_run(api.store)
    run = api.store.update_run(
        run["id"],
        status=status,
        harness="claude",
        messages=[{"role": "assistant", "text": "Saved summary"}],
        usage={"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 80},
    )
    events = [
        {"type": "system", "subtype": "init", "session_id": "fixture-session"},
        {
            "type": "assistant",
            "message": {
                "id": "message-1",
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I will check the generated files."},
                    {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": "Bash",
                        "input": {"command": "pwd"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call-1",
                        "content": "/tmp/fixture-workspace\n",
                        "is_error": False,
                    }
                ],
            },
        },
    ]
    directory = api.store.run_dir(run["id"])
    event_path = directory / "events.jsonl"
    event_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")
    record_before = (directory / "run.json").read_bytes()
    events_before = event_path.read_bytes()

    response = api.client.get(f"/api/runs/{run['id']}")
    assert response.status_code == 200
    detail = response.json()
    conversation = detail["conversation"]
    assert conversation["version"] == 1
    assert any(
        entry["role"] == "assistant" and "check the generated files" in entry["text"]
        for entry in conversation["entries"]
    )
    tools = [entry for entry in conversation["entries"] if entry["role"] == "tool"]
    assert len(tools) == 1
    assert tools[0]["tool_name"] == "Bash"
    assert "pwd" in tools[0]["tool_input"]
    assert "/tmp/fixture-workspace" in tools[0]["tool_output"]
    assert tools[0]["tool_status"] == "completed"
    assert not any(entry["role"] == "user" for entry in conversation["entries"])
    assert "fixture-session" not in json.dumps(conversation["entries"])
    assert detail["messages"] == run["messages"]
    assert "[events.jsonl]" in detail["log_tail"]
    assert (directory / "run.json").read_bytes() == record_before
    assert event_path.read_bytes() == events_before
    assert api.runtime.calls == []


def test_overview_does_not_prepare_full_conversations(api, monkeypatch):
    run = create_run(api.store)
    api.store.update_run(run["id"], status="completed")

    def do_not_scan(*args, **kwargs):
        pytest.fail("Overview must not scan every run's event log")

    monkeypatch.setattr("hc.conversation.build_conversation", do_not_scan)
    response = api.client.get("/api/overview")
    assert response.status_code == 200
    assert response.json()["capabilities"]["conversation_view"] is True
    assert all("conversation" not in row for row in response.json()["runs"])


def test_conversation_read_failure_preserves_run_detail_and_raw_log(api, monkeypatch):
    run = create_run(api.store)
    api.store.update_run(run["id"], status="completed")
    directory = api.store.run_dir(run["id"])
    (directory / "stderr.log").write_text("Original diagnostic\n")

    def unavailable(*args, **kwargs):
        raise OSError("Could not read event tail")

    monkeypatch.setattr("hc.conversation.build_conversation", unavailable)
    response = api.client.get(f"/api/runs/{run['id']}")
    assert response.status_code == 200
    detail = response.json()
    assert detail["conversation"]["entries"] == []
    assert detail["conversation"]["warnings"]
    assert "Original diagnostic" in detail["log_tail"]
    assert api.runtime.calls == []


@pytest.mark.parametrize("token", [None, "wrong-token", ""])
def test_case_mutation_requires_valid_session_token(api, token):
    headers = {"Origin": ORIGIN}
    if token is not None:
        headers["X-Hardcase-Token"] = token
    original = api.store.case("example")
    response = api.client.put(
        "/api/cases/example",
        headers=headers,
        json={"markdown": CASE.replace("Original title", "Changed title")},
    )
    assert response.status_code == 403
    assert "session token" in response.json()["detail"]
    assert api.store.case("example") == original


@pytest.mark.parametrize(
    "extra_headers",
    [
        {"Origin": "http://127.0.0.1:8421"},
        {"Origin": "http://evil.invalid"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Host": "evil.invalid:8420"},
    ],
)
def test_origin_fetch_metadata_and_host_reject_mutations_even_with_token(api, extra_headers):
    response = api.client.post(
        "/api/runs",
        headers={**api.headers, **extra_headers},
        json={"case_ids": ["example"], "profile_ids": [PROFILE["id"]]},
    )
    assert response.status_code == 403
    assert api.store.runs() == []
    assert not any(call[0] == "submit" for call in api.runner.calls)


def test_authorized_case_edit_and_cli_token_request_succeed(api):
    original = api.store.case("example")
    changed = CASE.replace("Original title", "Edited title")
    response = api.client.put("/api/cases/example", headers=api.headers, json={"markdown": changed})
    assert response.status_code == 200
    assert response.json()["title"] == "Edited title"
    assert response.json()["revision"] != original["revision"]
    # Local CLI requests can send the session token without browser Origin.
    response = api.client.post(
        "/api/runs",
        headers={"X-Hardcase-Token": api.headers["X-Hardcase-Token"]},
        json={"case_ids": ["example"], "profile_ids": [PROFILE["id"]]},
    )
    assert response.status_code == 202
    assert response.json()["runs"][0]["status"] == "queued"
    assert api.runner.calls[-1][0] == "submit"


def test_openapi_gets_and_nonexistent_query_route_cannot_mutate(api):
    run = create_run(api.store)
    original = api.store.run(run["id"])
    calls = list(api.runner.calls)
    schema = api.client.get("/openapi.json", params={"operation": "cancel", "run_id": run["id"]})
    assert schema.status_code == 200
    assert "post" in schema.json()["paths"]["/api/runs/{run_id}/cancel"]
    assert "get" not in schema.json()["paths"]["/api/runs/{run_id}/cancel"]
    assert api.client.get(f"/api/runs/{run['id']}/cancel", headers=api.headers).status_code == 405
    assert (
        api.client.get(
            "/api/query", params={"operation": "cancel", "run_id": run["id"]}
        ).status_code
        == 404
    )
    assert (
        api.client.post(
            "/api/query", headers=api.headers, json={"operation": "cancel", "run_id": run["id"]}
        ).status_code
        == 404
    )
    assert api.store.run(run["id"]) == original
    assert api.runner.calls == calls


def test_run_detail_and_manifest_use_snapshot_not_edited_case(api):
    run = create_run(api.store)
    api.store.update_run(
        run["id"],
        artifacts=[
            {"path": "workspace/report with spaces.html", "name": "report with spaces.html"}
        ],
    )
    api.store.save_case(
        "example",
        CASE.replace("Original title", "Edited title")
        .replace("original.py", "changed.py")
        .replace("original task", "edited task"),
    )
    detail = api.client.get(f"/api/runs/{run['id']}").json()
    assert detail["case_snapshot"]["title"] == "Original title"
    assert detail["case_snapshot"]["launch"]["command"] == ["uv", "run", "original.py"]
    assert detail["case_revision"] == run["case_revision"]
    assert detail["prompt"] == "Build the original task."
    assert (
        detail["artifacts"][0]["url"]
        == f"http://127.0.0.1:8421/artifacts/{run['id']}/workspace/report%20with%20spaces.html"
    )
    assert api.client.get("/api/cases/example").json()["title"] == "Edited title"
    listing = api.client.get("/api/runs").json()[0]
    assert "case_snapshot" not in listing
    manifest = api.client.get(f"/api/runs/{run['id']}/manifest")
    assert manifest.status_code == 200
    assert manifest.json() == api.store.run(run["id"])
    assert "attachment" in manifest.headers["content-disposition"]


def test_run_listings_keep_only_the_budget_from_settings(api):
    run = create_run(api.store)
    override = {"case_timeout_seconds": 3600, "timeout_seconds": 7200}
    api.store.update_run(
        run["id"],
        settings={
            "timeout_seconds": 7200,
            "budget_override": override,
            "options": {"env": {"TOKEN": "x"}},
        },
    )
    listing = api.client.get("/api/runs").json()[0]
    assert listing["settings"] == {"timeout_seconds": 7200, "budget_override": override}
    detail = api.client.get(f"/api/runs/{run['id']}").json()
    assert detail["settings"]["options"] == {"env": {"TOKEN": "x"}}


def test_run_listings_omit_per_request_usage_and_session_provenance(api):
    run = create_run(api.store)
    api.store.update_run(
        run["id"],
        usage={"output_tokens": 5, "request_usage": [{"input_tokens": 1}], "harness_usage": {}},
        provenance={**(run.get("provenance") or {}), "session_provenance": {"files": ["a"]}},
    )
    listings = (
        api.client.get("/api/runs").json()[0],
        api.client.get("/api/overview").json()["runs"][0],
    )
    for listing in listings:
        assert listing["usage"]["output_tokens"] == 5
        assert not {"request_usage", "harness_usage"} & set(listing["usage"])
        assert "session_provenance" not in listing["provenance"]
    detail = api.client.get(f"/api/runs/{run['id']}").json()
    assert detail["usage"]["request_usage"] == [{"input_tokens": 1}]
    assert detail["provenance"]["session_provenance"] == {"files": ["a"]}


def test_run_detail_recovers_api_error_request_ids_from_the_saved_event_log(api):
    error = "API Error: 400 Output blocked by content filtering policy"
    run = create_run(api.store)
    api.store.update_run(run["id"], harness="claude", status="failed", error=error)
    synthetic = {
        "type": "assistant",
        "error": "unknown",
        "request_id": "req_011Ceyn3D1UHmwttpk3FMvav",
        "message": {
            "id": "local-api-error",
            "model": "<synthetic>",
            "role": "assistant",
            "type": "message",
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            "content": [{"type": "text", "text": error}],
        },
    }
    (api.store.run_dir(run["id"]) / "events.jsonl").write_text(json.dumps(synthetic) + "\n")
    detail = api.client.get(f"/api/runs/{run['id']}").json()
    assert detail["api_errors"] == [
        {"message": error, "request_id": "req_011Ceyn3D1UHmwttpk3FMvav"}
    ]


@pytest.mark.parametrize("status", ["queued", "running"])
@pytest.mark.parametrize("operation", ["app/start", "capture"])
def test_app_launch_and_capture_wait_for_terminal_harness(api, status, operation):
    run = create_run(api.store)
    api.store.update_run(run["id"], status=status)
    response = api.client.post(f"/api/runs/{run['id']}/{operation}", headers=api.headers, json={})
    assert response.status_code == 409
    assert api.runtime.calls == []


def test_terminal_run_can_start_stop_and_capture_only_with_authorized_posts(api):
    run = create_run(api.store)
    api.store.update_run(run["id"], status="completed")
    for route, call in (("app/start", "start"), ("app/stop", "stop"), ("capture", "capture")):
        assert api.client.post(f"/api/runs/{run['id']}/{route}", json={}).status_code == 403
        response = api.client.post(f"/api/runs/{run['id']}/{route}", headers=api.headers, json={})
        assert response.status_code == 200
        assert api.runtime.calls[-1] == (call, run["id"])


@pytest.mark.parametrize("duration", [0, 1, 20, 30, 2.5])
def test_capture_forwards_bounded_video_override(api, duration):
    run = create_run(api.store)
    api.store.update_run(run["id"], status="completed")
    endpoint = f"/api/runs/{run['id']}/capture"
    assert api.client.post(endpoint, json={"video_seconds": duration}).status_code == 403
    response = api.client.post(endpoint, headers=api.headers, json={"video_seconds": duration})
    assert response.status_code == 200
    assert api.runtime.calls == [("capture", run["id"], float(duration))]


@pytest.mark.parametrize("duration", [True, False, -1, 0.5, 31, "20", [], {}])
def test_capture_rejects_invalid_video_duration_before_runtime(api, duration):
    run = create_run(api.store)
    api.store.update_run(run["id"], status="completed")
    response = api.client.post(
        f"/api/runs/{run['id']}/capture",
        headers=api.headers,
        json={"video_seconds": duration},
    )
    assert response.status_code == 422
    assert api.runtime.calls == []


def test_workbench_allows_video_only_from_its_own_artifact_origin(api):
    directory = api.store.root / "static"
    directory.mkdir()
    (directory / "index.html").write_text("<!doctype html><title>Workbench</title>")
    response = api.client.get("/")
    assert response.status_code == 200
    directives = {
        parts[0]: parts[1:]
        for directive in response.headers["content-security-policy"].split(";")
        if (parts := directive.split())
    }
    assert directives["media-src"] == ["'self'", "http://127.0.0.1:8421"]
    assert directives["script-src"] == ["'self'"]


def test_control_pages_static_aliases_and_rejections_deny_framing(api):
    directory = api.store.root / "static"
    directory.mkdir()
    (directory / "index.html").write_text("<!doctype html><title>Workbench</title>")
    requests = [
        ("GET", "/", {}, 200),
        ("GET", "/static/index.html", {}, 200),
        ("GET", "/api/session", {}, 200),
        ("GET", "/missing", {}, 404),
        ("GET", "/api/session", {"Origin": "http://127.0.0.1:8421"}, 403),
        ("GET", "/api/session", {"Sec-Fetch-Site": "cross-site"}, 403),
        ("GET", "/api/session", {"Host": "attacker.invalid"}, 403),
        ("POST", "/api/runs", {}, 403),
    ]
    for method, path, headers, expected_status in requests:
        response = api.client.request(method, path, headers=headers)
        assert response.status_code == expected_status
        assert response.headers["x-frame-options"] == "DENY"
    assert all(call[0] not in {"submit", "cancel"} for call in api.runner.calls)


def test_lifespan_closes_runner_and_runtime(store):
    runner, runtime = RecordingRunner(store), RecordingRuntime()
    with TestClient(make_app(store, runner, runtime), base_url=ORIGIN) as client:
        assert client.get("/api/health").json()["workers"] == 2
        assert runner.calls == [("start",)]
    assert runner.calls[-1] == ("shutdown",)
    assert runtime.calls == [("shutdown",)]


def test_default_web_server_cannot_recover_or_stop_an_existing_worker(store):
    from hc.service_worker import worker_lock

    runner, runtime = RecordingRunner(store), RecordingRuntime()
    with worker_lock(store):
        with TestClient(make_app(store, runner, runtime), base_url=ORIGIN) as client:
            assert client.get("/api/health").status_code == 200
            assert runner.calls == []
        assert runner.calls == []
    assert runtime.calls == [("shutdown",)]


@pytest.mark.parametrize("stored_path", ["shot.png", "evidence/shot.png"])
def test_saved_capture_url_is_served_from_evidence_root_once(api, stored_path):
    run = api.store.new_run(api.store.case("example"), PROFILE)
    path = api.store.run_dir(run["id"]) / "evidence" / "shot.png"
    path.write_bytes(b"captured-png-content")
    api.store.update_run(
        run["id"], evidence=[{"name": "shot.png", "path": stored_path, "kind": "image"}]
    )
    entry = api.client.get(f"/api/runs/{run['id']}").json()["evidence"][0]
    with TestClient(make_artifact_app(api.store)) as artifacts:
        response = artifacts.get(entry["url"])
    assert response.status_code == 200
    assert response.content == b"captured-png-content"


@pytest.fixture
def tag_catalog(api):
    ids = [
        "01-pelican",
        "02-lamp",
        "03-dictate",
        "04-customers",
        "05-pup",
        "06-ivygrep",
        "07-bits",
        "08-shinbone",
        "09-private",
    ]
    for case_id in ids:
        tags = (
            ["repo", "public"]
            if case_id == "05-pup"
            else ["repo", "internal"]
            if case_id == "09-private"
            else ["toy"]
        )
        api.store.save_case(
            case_id, f"---\nid: {case_id}\ntags: {json.dumps(tags)}\n---\n\nTask for {case_id}.\n"
        )
    return ids


def test_tag_filter_repo_excluding_internal_selects_only_pup(api, tag_catalog):
    response = api.client.post(
        "/api/runs",
        headers=api.headers,
        json={"tags": ["repo"], "exclude_tags": ["internal"], "profile_ids": [PROFILE["id"]]},
    )
    assert response.status_code == 202
    assert [row["case_id"] for row in response.json()["runs"]] == ["05-pup"]


def test_toy_filter_selects_seven_and_inclusion_tags_are_or_not_and(api, tag_catalog):
    response = api.client.post(
        "/api/runs", headers=api.headers, json={"tags": ["toy"], "profile_ids": [PROFILE["id"]]}
    )
    assert response.status_code == 202
    selected = {row["case_id"] for row in response.json()["runs"]}
    assert selected == set(tag_catalog) - {"05-pup", "09-private"}
    assert len(selected) == 7
    response = api.client.post(
        "/api/runs",
        headers=api.headers,
        json={
            "tags": ["toy", "repo"],
            "exclude_tags": ["internal"],
            "profile_ids": [PROFILE["id"]],
        },
    )
    assert response.status_code == 202
    assert {row["case_id"] for row in response.json()["runs"]} == set(tag_catalog) - {"09-private"}


def test_explicit_case_subset_without_tags_is_unchanged_and_filters_only_narrow(api, tag_catalog):
    explicit = ["09-private", "01-pelican", "05-pup"]
    response = api.client.post(
        "/api/runs",
        headers=api.headers,
        json={"case_ids": explicit, "profile_ids": [PROFILE["id"]]},
    )
    assert response.status_code == 202
    assert [row["case_id"] for row in response.json()["runs"]] == explicit
    response = api.client.post(
        "/api/runs",
        headers=api.headers,
        json={"case_ids": explicit, "tags": ["toy"], "profile_ids": [PROFILE["id"]]},
    )
    assert [row["case_id"] for row in response.json()["runs"]] == ["01-pelican"]


@pytest.mark.parametrize(
    "selection",
    [{}, {"exclude_tags": ["internal"]}, {"tags": ["does-not-exist"]}, {"case_ids": []}],
)
def test_no_selection_or_empty_filtered_subset_does_not_queue_everything(api, selection):
    response = api.client.post(
        "/api/runs", headers=api.headers, json={**selection, "profile_ids": [PROFILE["id"]]}
    )
    assert response.status_code == 400
    assert api.store.runs() == []
    assert not any(call[0] == "submit" for call in api.runner.calls)


def test_artifact_origin_is_read_only_and_has_no_control_api(store):
    run = create_run(store)
    directory = store.run_dir(run["id"])
    target = directory / "artifacts" / "workspace" / "report.html"
    target.parent.mkdir()
    target.write_text("<html><body>Archived output</body></html>")
    (directory / "evidence" / "capture.txt").write_text("Observed output")
    with TestClient(make_artifact_app(store)) as client:
        response = client.get(f"/artifacts/{run['id']}/workspace/report.html")
        assert response.status_code == 200
        assert response.text == target.read_text()
        assert "sandbox" in response.headers["content-security-policy"]
        assert (
            "allow-modals" in response.headers["content-security-policy"].split(";", 1)[0].split()
        )
        assert "x-frame-options" not in response.headers
        assert response.headers["x-content-type-options"] == "nosniff"
        assert client.get(f"/evidence/{run['id']}/capture.txt").text == "Observed output"
        assert client.get("/api/session").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert (
                client.request(method, f"/artifacts/{run['id']}/workspace/report.html").status_code
                == 405
            )
    assert target.read_text() == "<html><body>Archived output</body></html>"


def test_pdf_reader_is_read_only_and_cannot_connect_to_the_control_origin(store):
    reader = store.root / "static" / "pdf-reader"
    reader.mkdir(parents=True)
    (reader / "index.html").write_text("Trusted PDF reader")
    (store.root / "static" / "outside.txt").write_text("Not part of the reader")
    with TestClient(make_artifact_app(store)) as client:
        response = client.get("/pdf-reader/?file=/artifacts/run/workspace/book.pdf")
        assert response.status_code == 200
        assert response.text == "Trusted PDF reader"
        directives = response.headers["content-security-policy"].split("; ")
        assert "connect-src 'self'" in directives
        assert "default-src 'none'" in directives
        assert "worker-src 'self'" in directives
        assert client.get("/pdf-reader/%2e%2e/outside.txt").status_code == 404
        assert client.get("/api/session").status_code == 404
        assert client.post("/pdf-reader/").status_code == 405


def test_artifact_and_evidence_routes_reject_traversal_and_symlinks(store):
    run = create_run(store)
    directory = store.run_dir(run["id"])
    for archive in ("artifacts", "evidence"):
        base = directory / archive
        (base / "safe.txt").write_text("public")
        (base / "internal-link.txt").symlink_to(base / "safe.txt")
        (base / "external-link.json").symlink_to(directory / "run.json")
        (base / "linked-dir").symlink_to(directory, target_is_directory=True)
    with TestClient(make_artifact_app(store), raise_server_exceptions=False) as client:
        for route in ("artifacts", "evidence"):
            assert client.get(f"/{route}/{run['id']}/safe.txt").status_code == 200
            for path in (
                "%2e%2e/run.json",
                "internal-link.txt",
                "external-link.json",
                "linked-dir/run.json",
            ):
                response = client.get(f"/{route}/{run['id']}/{path}")
                assert response.status_code == 404, (route, path, response.text)
                assert run["id"] not in response.text
            assert client.get(f"/{route}/%2e%2e/safe.txt").status_code == 400


@pytest.mark.parametrize(
    "relative", ["../secret.txt", "/etc/hosts", "bad\\path", "bad\x00path", ""]
)
def test_contained_file_rejects_invalid_and_outside_paths(tmp_path, relative):
    archive = tmp_path / "archive"
    archive.mkdir()
    (tmp_path / "secret.txt").write_text("private")
    with pytest.raises(HTTPException) as raised:
        contained_file(archive, relative)
    assert raised.value.status_code in {400, 404}


def test_model_rename_changes_views_and_rates_but_not_records_or_requests(api):
    rates = {
        "input_per_million": 2,
        "output_per_million": 10,
        "cache_read_per_million": 0.2,
        "cache_write_per_million": 3,
        "source": "manual",
    }
    config = {
        "profiles": [PROFILE],
        "model_renames": {PROFILE["model"]: "public-model", "older-codename": "public-model"},
        "pricing": {"public-model": rates},
    }
    (api.store.root / "profiles.yaml").write_text(json.dumps(config))
    runs = [
        create_run(api.store),
        api.store.new_run(
            api.store.case("example"), {**PROFILE, "id": "retired", "model": "older-codename"}
        ),
    ]
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 500_000,
        "cache_creation_input_tokens": 100_000,
        "output_tokens": 200_000,
    }
    for run in runs:
        api.store.update_run(
            run["id"],
            status="completed",
            usage=usage,
            provenance={"reported_models": [run["model"]]},
        )

    listed = api.client.get("/api/runs").json()
    assert [row["model"] for row in listed] == ["public-model", "public-model"]
    assert [row["estimate"]["cost_usd"] for row in listed] == pytest.approx([3.2, 3.2])
    by_model = api.client.get("/api/costs").json()["estimates"]["by_model"]
    assert [(row["model"], row["total_runs"]) for row in by_model] == [("public-model", 2)]
    assert api.client.get("/api/profiles").json()[0]["model"] == "public-model"

    stored = api.client.get(f"/api/runs/{runs[1]['id']}/manifest").json()
    assert stored["model"] == "older-codename"
    assert api.store.run(runs[1]["id"])["model"] == "older-codename"
    submitted = api.client.post(
        "/api/runs",
        headers=api.headers,
        json={"case_ids": ["example"], "profile_ids": [PROFILE["id"]]},
    )
    assert submitted.status_code == 202
    assert api.runner.calls[-1][2][0]["model"] == PROFILE["model"]


def test_pricing_api_roundtrip_recomputes_historical_estimates_without_rewriting_usage(api):
    rates = {
        "input_per_million": 2,
        "output_per_million": 10,
        "cache_read_per_million": 0.2,
        "cache_write_per_million": 3,
        "source": "manual",
    }
    profiles = api.store.profiles()
    route = f"/api/pricing/{PROFILE['model']}"
    saved = api.client.put(route, headers=api.headers, json=rates)
    assert saved.status_code == 200
    assert saved.json() == {"model": PROFILE["model"], "pricing": rates}
    assert api.client.get("/api/pricing").json() == {"models": {PROFILE["model"]: rates}}
    run = create_run(api.store)
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 500_000,
        "cache_creation_input_tokens": 100_000,
        "output_tokens": 200_000,
        "cost_usd": 0.99,
        "cost_source": "reported",
        "coverage": "reported_snapshot",
    }
    api.store.update_run(run["id"], status="completed", usage=usage)
    record_path = api.store.run_dir(run["id"]) / "run.json"
    persisted = record_path.read_bytes()
    before = api.client.get(f"/api/runs/{run['id']}").json()
    assert before["estimate"]["cost_usd"] == pytest.approx(3.2)
    assert before["estimate"]["cache_hit_pct"] == 50
    assert before["estimate"]["reported_cost_usd"] == 0.99
    before_costs = api.client.get("/api/costs").json()
    assert before_costs["known_usd"] == 0.99
    assert before_costs["estimates"]["estimated_usd"] == pytest.approx(3.2)
    revised = {
        key: value * 2 if key.endswith("_per_million") else value for key, value in rates.items()
    }
    assert api.client.put(route, headers=api.headers, json=revised).status_code == 200
    after = api.client.get(f"/api/runs/{run['id']}").json()
    assert after["estimate"]["cost_usd"] == pytest.approx(6.4)
    assert after["estimate"]["pricing_snapshot"] == revised
    assert after["pricing_at_start"] == rates
    assert after["usage"] == before["usage"] == usage
    after_costs = api.client.get("/api/costs").json()
    assert after_costs["known_usd"] == before_costs["known_usd"] == 0.99
    assert after_costs["estimates"]["estimated_usd"] == pytest.approx(6.4)
    assert after_costs["estimates"]["reported_usd"] == 0.99
    assert api.store.profiles() == profiles
    assert record_path.read_bytes() == persisted
    assert api.client.get(f"/api/runs/{run['id']}/manifest").json() == api.store.run(run["id"])


def test_pricing_model_path_and_zero_rates_roundtrip_without_changing_profiles(api):
    model = "vendor/private-model"
    profiles = api.store.profiles()
    response = api.client.put(
        f"/api/pricing/{model}",
        headers=api.headers,
        json={
            "input_per_million": 0,
            "output_per_million": 0,
            "cache_read_per_million": None,
            "cache_write_per_million": None,
        },
    )
    assert response.status_code == 200
    record = api.client.get("/api/pricing").json()["models"][model]
    assert record["input_per_million"] == record["output_per_million"] == 0
    assert record["cache_read_per_million"] is None
    assert record["source"] == "manual"
    assert Store(api.store.root).pricing()[model] == record
    assert api.store.profiles() == profiles


@pytest.mark.parametrize(
    "headers",
    [
        None,
        {"X-Hardcase-Token": "wrong"},
        {"Origin": "http://attacker.invalid"},
        {"Origin": "http://127.0.0.1:8421"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_pricing_mutations_require_token_and_trusted_origin(api, headers):
    rates = {"input_per_million": 2, "output_per_million": 10}
    api.store.save_pricing(PROFILE["model"], rates)
    path = api.store.root / "profiles.yaml"
    persisted = path.read_bytes()
    supplied = {} if headers is None else {**api.headers, **headers}
    response = api.client.put(
        f"/api/pricing/{PROFILE['model']}",
        headers=supplied,
        json={**rates, "input_per_million": 999},
    )
    assert response.status_code == 403
    assert path.read_bytes() == persisted
    assert api.store.pricing()[PROFILE["model"]] == rates


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("input_per_million", -1),
        ("input_per_million", None),
        ("output_per_million", -1),
        ("output_per_million", None),
        ("cache_read_per_million", -1),
        ("input_per_million", True),
    ],
)
def test_invalid_pricing_rates_leave_configuration_unchanged(api, field, value):
    rates = {"input_per_million": 2, "output_per_million": 10}
    api.store.save_pricing(PROFILE["model"], rates)
    path = api.store.root / "profiles.yaml"
    persisted = path.read_bytes()
    response = api.client.put(
        f"/api/pricing/{PROFILE['model']}", headers=api.headers, json={**rates, field: value}
    )
    assert response.status_code == 400
    assert field in response.json()["detail"]
    assert path.read_bytes() == persisted
    assert api.store.pricing()[PROFILE["model"]] == rates


def test_pricing_lookup_is_read_only_and_passes_explicit_model_provider(api, monkeypatch):
    from hc import pricing

    calls = []
    record = {"input_per_million": 2, "output_per_million": 10, "source": "Test installed snapshot"}

    def lookup(model, provider_id):
        calls.append((model, provider_id))
        if model == "missing-model":
            raise ValueError("No exact catalog entry for missing-model")
        return dict(record)

    monkeypatch.setattr(pricing, "lookup_catalog", lookup)
    path = api.store.root / "profiles.yaml"
    persisted = path.read_bytes()
    response = api.client.get(
        "/api/pricing/lookup",
        params={"model": "explicit-model", "provider_id": "explicit-provider"},
    )
    assert response.status_code == 200
    assert response.json() == record
    assert calls == [("explicit-model", "explicit-provider")]
    missing = api.client.get("/api/pricing/lookup", params={"model": "missing-model"})
    assert missing.status_code == 400
    assert calls[-1] == ("missing-model", None)
    assert path.read_bytes() == persisted
    assert api.store.pricing() == {}


def test_artifact_origin_cors_grants_only_configured_control_origins(store):
    run = create_run(store)
    target = store.run_dir(run["id"]) / "artifacts" / "result.txt"
    target.write_text("Archived evidence")
    route = f"/artifacts/{run['id']}/result.txt"
    with TestClient(
        make_artifact_app(store, control_port=8765), base_url="http://127.0.0.1:8421"
    ) as client:
        for origin in ("http://127.0.0.1:8765", "http://localhost:8765"):
            response = client.get(route, headers={"Origin": origin})
            assert response.status_code == 200
            assert response.text == "Archived evidence"
            assert response.headers["access-control-allow-origin"] == origin
            assert "Origin" in response.headers["vary"]
            assert "access-control-allow-credentials" not in response.headers
        for origin in (
            "http://attacker.invalid",
            "http://127.0.0.1:8420",
            "http://127.0.0.1:8421",
            "null",
        ):
            response = client.get(route, headers={"Origin": origin})
            assert response.status_code == 200
            assert "access-control-allow-origin" not in response.headers
        for host in (
            "attacker.invalid",
            "127.0.0.1.attacker.invalid",
            "localhost.attacker.invalid",
        ):
            response = client.get(route, headers={"Host": host, "Origin": "http://127.0.0.1:8765"})
            assert response.status_code == 403
            assert "Archived evidence" not in response.text
            assert "access-control-allow-origin" not in response.headers


def test_overview_cache_invalidates_on_run_case_and_pricing_changes_and_sets_cache_headers(api):
    run = create_run(api.store)
    first = api.client.get("/api/overview", headers={"Accept-Encoding": "gzip"})
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    assert first.headers.get("content-encoding") == "gzip"
    assert first.json()["runs"][0]["status"] == "queued"

    # Run mutation invalidates cached overview and runs immediately.
    api.store.update_run(
        run["id"],
        status="completed",
        usage={
            "input_tokens": 1000,
            "output_tokens": 500,
            "cached_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    )
    after_run = api.client.get("/api/overview").json()
    assert after_run["runs"][0]["status"] == "completed"
    assert after_run["runs"][0]["estimate"]["cost_usd"] is None

    # Pricing mutation invalidates cached overview and costs immediately.
    price = api.client.put(
        f"/api/pricing/{PROFILE['model']}",
        json={"input_per_million": 10, "output_per_million": 20},
        headers=api.headers,
    )
    assert price.status_code == 200
    after_price = api.client.get("/api/overview").json()
    assert after_price["runs"][0]["estimate"]["cost_usd"] == pytest.approx(0.02)
    costs = api.client.get("/api/costs").json()
    assert costs["estimates"]["estimated_usd"] == pytest.approx(0.02)

    # Case edit invalidates cached overview immediately.
    updated_case = CASE.replace("Original title", "Updated title")
    edit = api.client.put(
        "/api/cases/example", json={"markdown": updated_case}, headers=api.headers
    )
    assert edit.status_code == 200
    assert api.client.get("/api/overview").json()["cases"][0]["title"] == "Updated title"

    # Hashed static assets get immutable caching; index and API stay no-store.
    asset = api.store.root / "static" / "assets" / "app-test123.js"
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_text("console.log('ok');")
    asset_resp = api.client.get("/static/assets/app-test123.js")
    assert asset_resp.status_code == 200
    assert asset_resp.headers["cache-control"] == "public, max-age=31536000, immutable"
