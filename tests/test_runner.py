from __future__ import annotations

import hashlib
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from hc import cleanup as cleanup_module
from hc import runner as runner_module
from hc.preview import capture_static_preview
from hc.prompts import effective_prompt
from hc.runner import Runner
from hc.schema import TERMINAL_STATUSES
from hc.store import Store

CASE = """---
id: example
title: Original task
timeout_seconds: 60
artifact_patterns: [result.html]
---

Build the original task.
"""
MODEL = "isolated-test-model"


def profile(script: str = "", **options) -> dict:
    return {
        "id": "test-profile",
        "name": "Unpaid test child",
        "harness": "custom",
        "model": MODEL,
        "effort": "high",
        "options": {"script": script, **options},
    }


def child_script(events=(), *, exit_code=0, stderr="", delay=0) -> str:
    # The only child executable used by these tests is this Python interpreter.
    # No agent CLI or external model endpoint is involved.
    return "\n".join(
        [
            "import json, sys, time",
            "from pathlib import Path",
            "Path('result.html').write_text('<html><body>Test deliverable</body></html>')",
            f"time.sleep({delay!r})",
            f"events = {list(events)!r}",
            "for event in events: print(json.dumps(event), flush=True)",
            f"print({stderr!r}, file=sys.stderr, end='')",
            f"raise SystemExit({exit_code!r})",
        ]
    )


def success_event(**changes) -> dict:
    result = {
        "type": "result",
        "subtype": "success",
        "model": MODEL,
        "result": "Test child completed",
        "usage": {"input_tokens": 20, "cached_input_tokens": 5, "output_tokens": 4},
        "cost_usd": 0,
    }
    result.update(changes)
    return result


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path)
    result.save_case("example", CASE)
    return result


@pytest.fixture
def fake_harness(monkeypatch):
    calls = []
    monkeypatch.setattr(runner_module, "capture_static_preview", lambda *args, **kwargs: None)

    def build(harness, model, effort, workspace, prompt, run_dir, options=None):
        options = options or {}
        if options.get("reject"):
            raise ValueError("Test profile is invalid")
        calls.append(
            {
                "workspace": workspace,
                "prompt": prompt,
                "model": model,
                "effort": effort,
                "options": options,
            }
        )
        return {
            "argv": [sys.executable, "-c", options.get("script", child_script([success_event()]))],
            "env": {},
            "stdin": None,
            "provenance": {"test_child": True},
        }

    monkeypatch.setattr(runner_module, "build_invocation", build)
    return calls


@pytest.fixture
def runner(store, fake_harness):
    result = Runner(store, workers=2)
    yield result
    result.shutdown()


def terminal(store, run_id, timeout=30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = store.run(run_id)
        if result["status"] in TERMINAL_STATUSES:
            return result
        threading.Event().wait(0.01)
    pytest.fail(f"Run did not reach a terminal state: {store.run(run_id)}")


def test_queue_success_archives_real_child_output_without_inventing_quality(runner, store):
    runner.start()
    queued = runner.submit(["example"], [profile(child_script([success_event()]))])[0]
    result = terminal(store, queued["id"])
    assert result["status"] == "completed"
    assert result["exit_code"] == 0
    assert result["error"] is None
    assert result["started_at"] and result["finished_at"]
    assert result["usage"]["cost_usd"] == 0
    assert result["usage"]["input_tokens"] == 20
    assert result["provenance"]["model_audit"] == "reported_match"
    artifact = next(item for item in result["artifacts"] if item["name"] == "result.html")
    captured = store.run_dir(result["id"]) / "artifacts" / artifact["path"]
    assert captured.read_text() == "<html><body>Test deliverable</body></html>"
    assert artifact["sha256"] == hashlib.sha256(captured.read_bytes()).hexdigest()
    assert result["validation"]["status"] == "passed"
    assert "Task completion" in result["validation"]["scope"]
    assert result["id"] not in runner.processes


@pytest.mark.parametrize("exit_code", [0, 1])
def test_completed_run_records_preview_without_changing_content_validation(
    runner, store, monkeypatch, exit_code
):
    snapshots = []

    def capture(_store, run, _case, **_options):
        snapshots.append(run)
        return (
            {"id": "capture", "status": "passed", "scope": "offline_initial_view_only"},
            {"id": "capture", "path": "evidence/capture.png", "mime": "image/png"},
        )

    monkeypatch.setattr(runner_module, "capture_static_preview", capture)
    runner.start()
    queued = runner.submit(
        ["example"], [profile(child_script([success_event()], exit_code=exit_code))]
    )[0]
    result = terminal(store, queued["id"])
    if exit_code:
        assert result["status"] == "failed"
        assert snapshots[0]["status"] == "failed"
        assert result["validation"]["browser_checks"][0]["id"] == "capture"
    else:
        assert result["status"] == "completed"
        assert snapshots[0]["status"] == "completed"
        assert any(item["path"] == "workspace/result.html" for item in snapshots[0]["artifacts"])
        assert result["validation"]["status"] == "passed"
        assert result["validation"]["browser_checks"][0]["id"] == "capture"
        assert result["evidence"][0]["id"] == "capture"


@pytest.mark.skipif(
    sys.platform != "darwin"
    or not shutil.which("sandbox-exec")
    or not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
    reason="This real-browser check requires the macOS network sandbox and browser cache",
)
def test_runner_captures_a_completed_page_with_its_archived_image(runner, store, monkeypatch):
    html = (
        '<html><head><style>body { background-image: url("background image.svg"); }</style></head>'
        '<body><div style="background-image: url(icon.svg)">Result</div>'
        '<img src="logo.svg"></body></html>'
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        '<rect width="10" height="10"/></svg>'
    )
    script = "\n".join(
        [
            "import json",
            "from pathlib import Path",
            f"Path('result.html').write_text({html!r})",
            *(
                f"Path({name!r}).write_text({svg!r})"
                for name in ("background image.svg", "icon.svg", "logo.svg")
            ),
            f"print(json.dumps({success_event()!r}), flush=True)",
        ]
    )
    monkeypatch.setattr(runner_module, "capture_static_preview", capture_static_preview)
    runner.start()
    queued = runner.submit(["example"], [profile(script)])[0]
    result = terminal(store, queued["id"])
    check = result["validation"]["browser_checks"][0]
    assert result["status"] == "completed"
    assert check["status"] == "passed", check
    assert check["images"]["loaded"] == 1
    assert check["blocked_requests"] == {}
    assert check["scope"] == "offline_initial_view_only"
    assert result["evidence"][0]["id"] == check["evidence_id"]
    assert (store.run_dir(result["id"]) / result["evidence"][0]["path"]).is_file()


@pytest.mark.parametrize("case_id", ["03-dictate", "example"])
@pytest.mark.parametrize("explicit_cdn", [False, True])
def test_existing_model_download_defaults_and_explicit_cdn_option_are_preserved(
    runner, store, fake_harness, case_id, explicit_cdn
):
    if case_id != "example":
        store.save_case(case_id, CASE.replace("id: example", f"id: {case_id}"))
    runner.start()
    requested_domains = ["existing.example"] + (["us.aws.cdn.hf.co"] if explicit_cdn else [])
    run = runner.submit(
        [case_id], [profile(child_script([success_event()]), network_domains=requested_domains)]
    )[0]
    assert terminal(store, run["id"])["status"] == "completed"
    domains = fake_harness[-1]["options"]["network_domains"]
    assert "existing.example" in domains
    assert ("huggingface.co" in domains) is (case_id == "03-dictate")
    assert ("us.aws.cdn.hf.co" in domains) is (explicit_cdn or case_id == "03-dictate")
    assert all("*" not in domain for domain in domains)


def test_case_download_hosts_use_saved_snapshot_and_preserve_profile_hosts(
    runner, store, fake_harness
):
    store.save_case(
        "example",
        CASE.replace(
            "timeout_seconds: 60", "timeout_seconds: 60\nnetwork_domains: [huggingface.co]"
        ),
    )
    run = runner.submit(
        ["example"],
        [profile(child_script([success_event()]), network_domains=["existing.example"])],
    )[0]
    store.save_case(
        "example",
        CASE.replace(
            "timeout_seconds: 60", "timeout_seconds: 60\nnetwork_domains: [changed.example]"
        ),
    )
    runner.start()
    assert terminal(store, run["id"])["status"] == "completed"
    domains = fake_harness[-1]["options"]["network_domains"]
    assert domains == ["existing.example", "huggingface.co"]


@pytest.mark.parametrize(
    ("events", "exit_code", "stderr", "error"),
    [
        ([success_event()], 9, "child failure details", "child failure details"),
        ([{"type": "error", "message": "Provider unavailable"}], 0, "", "Provider unavailable"),
        ([], 0, "", "without a successful terminal event"),
        ([success_event(model="unrequested-model")], 0, "", "Model policy violation"),
    ],
)
def test_exit_code_terminal_event_and_model_identity_all_gate_success(
    runner, store, events, exit_code, stderr, error
):
    runner.start()
    run = runner.submit(
        ["example"], [profile(child_script(events, exit_code=exit_code, stderr=stderr))]
    )[0]
    result = terminal(store, run["id"])
    assert result["status"] == "failed"
    assert result["exit_code"] == exit_code
    assert error in result["error"]
    assert result["artifacts"]


@pytest.mark.parametrize("later_success", [False, True])
def test_opencode_unknown_finish_takes_precedence_over_incidental_stderr(
    runner, store, monkeypatch, later_success
):
    import hc.gateway as gateway_module

    class FakeGateway:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return {"base_url": "http://127.0.0.1:1/v1", "api_key": "unpaid-test-nonce"}

        def provenance(self):
            return {"base_url": "http://127.0.0.1:1/v1"}

        def close(self):
            pass

    monkeypatch.setattr(gateway_module, "GatewayProxy", FakeGateway)
    # The fixture launches only a short-lived local Python child, never a model.
    monkeypatch.setattr(runner, "_terminate", lambda process: None)
    events = [
        {
            "type": "step_finish",
            "part": {
                "id": "unknown-step",
                "modelID": MODEL,
                "reason": "unknown",
                "tokens": {
                    "input": 100,
                    "output": 10,
                    "reasoning": 5,
                    "cache": {"read": 20, "write": 0},
                },
            },
        }
    ]
    if later_success:
        events.append(
            {
                "type": "step_finish",
                "part": {"id": "recovered-step", "modelID": MODEL, "reason": "stop"},
            }
        )
    requested = profile(child_script(events, stderr="error: Error starting FSEvents stream\n"))
    requested["harness"] = "opencode"
    runner.start()
    queued = runner.submit(["example"], [requested])[0]
    result = terminal(store, queued["id"])
    assert result["exit_code"] == 0
    if later_success:
        assert result["status"] == "completed"
        assert result["error"] is None
    else:
        assert result["status"] == "failed"
        assert "last step finish reason is unknown" in result["error"]
        assert "FSEvents" not in result["error"]
        assert result["usage"]["input_tokens"] == 120
        assert result["usage"]["output_tokens"] == 15


@pytest.mark.parametrize("reported_model", [MODEL, "unexpected-model"])
def test_terminal_and_model_audit_beyond_former_log_limit(
    runner, store, monkeypatch, reported_model
):
    import hc.store as store_module

    monkeypatch.setattr(store_module, "MAX_EVENTS_BYTES", 128)
    events = [{"type": "system", "model": MODEL}]
    events += [{"type": "progress", "payload": "x" * 100} for _ in range(20)]
    events.append(success_event(model=reported_model))
    runner.start()
    queued = runner.submit(["example"], [profile(child_script(events))])[0]
    result = terminal(store, queued["id"])
    assert result["usage"]["input_tokens"] == 20
    assert result["usage"]["event_stream"]["complete"] is True
    if reported_model == MODEL:
        assert result["status"] == "completed"
        assert result["provenance"]["model_audit"] == "reported_match"
    else:
        assert result["status"] == "failed"
        assert result["provenance"]["model_audit"] == "mismatch"
        assert "Model policy violation" in result["error"]


def test_skipped_presentation_record_keeps_success_but_marks_audit_and_usage_incomplete(
    runner, store, monkeypatch
):
    import hc.store as store_module

    monkeypatch.setattr(store_module, "MAX_EVENT_RECORD_BYTES", 512)
    runner.start()
    queued = runner.submit(
        ["example"],
        [
            profile(
                child_script(
                    [
                        {"type": "tool_use", "payload": "x" * 2000},
                        success_event(),
                    ]
                )
            )
        ],
    )[0]
    result = terminal(store, queued["id"])
    assert result["status"] == "completed"
    assert result["exit_code"] == 0
    assert result["error"] is None
    assert result["provenance"]["model_audit"] == "incomplete"
    assert result["usage"]["event_stream"]["complete"] is False
    assert result["usage"]["coverage"] == "partial"
    assert result["telemetry"]["event_stream"]["complete"] is False


def test_invalid_batch_is_rejected_before_any_run_is_persisted(runner, store):
    with pytest.raises(ValueError, match="Test profile is invalid"):
        runner.submit(["example"], [profile(), {**profile(reject=True), "id": "invalid"}])
    assert store.runs() == []
    assert runner.queue.empty()


def test_cancelling_queued_run_never_launches_child(runner, store, monkeypatch):
    run = runner.submit(["example"], [profile()])[0]
    cancelled = runner.cancel(run["id"])
    assert cancelled["status"] == "cancelled"
    executions = []
    monkeypatch.setattr(runner, "_execute", lambda run_id: executions.append(run_id))
    runner.start()
    runner.queue.join()
    assert executions == []
    assert store.run(run["id"])["started_at"] is None
    assert runner.cancel(run["id"]) == store.run(run["id"])


def test_restart_marks_unfinished_run_interrupted_and_resumes_queued_work(
    runner, store, monkeypatch
):
    unfinished = store.new_run(store.case("example"), profile())
    store.update_run(unfinished["id"], status="running", process={"pid": 123, "create_time": 1})
    queued = store.new_run(store.case("example"), profile(child_script([success_event()])))
    stopped = []
    monkeypatch.setattr(runner, "_stop_persisted_process", lambda run: stopped.append(run["id"]))
    runner.start()
    assert terminal(store, queued["id"])["status"] == "completed"
    assert stopped == [unfinished["id"]]
    interrupted = store.run(unfinished["id"])
    assert interrupted["status"] == "interrupted"
    assert "restarted" in interrupted["error"]
    assert interrupted["finished_at"]


def test_same_case_workers_do_not_overlap_execution(runner, store):
    runner.start()
    script = child_script([success_event()], delay=0.1)
    queued = runner.submit(
        ["example"], [profile(script), {**profile(script), "id": "second-profile"}]
    )
    results = sorted(
        [terminal(store, run["id"]) for run in queued], key=lambda row: row["started_at"]
    )
    assert all(result["status"] == "completed" for result in results)
    assert results[0]["finished_at"] <= results[1]["started_at"]


def test_parallel_case_workers_overlap_in_isolated_workspaces(runner, store, monkeypatch):
    store.save_case("example", CASE.replace("title: Original task", "concurrency: parallel"))
    barrier = threading.Barrier(2)
    original = runner._execute

    def execute(run_id):
        barrier.wait(timeout=3)
        original(run_id)

    monkeypatch.setattr(runner, "_execute", execute)
    runner.start()
    child = profile(child_script([success_event()]))
    queued = runner.submit(["example"], [child, {**child, "id": "second-profile"}])
    results = [terminal(store, run["id"], timeout=30) for run in queued]
    assert all(result["status"] == "completed" for result in results)
    assert all(result["provenance"]["same_case_serialized"] is False for result in results)
    assert len({result["provenance"]["workspace"] for result in results}) == 2


def test_execution_uses_original_snapshot_and_namespaces_literal_tmp_paths(runner, store):
    markdown = CASE.replace(
        "artifact_patterns: [result.html]",
        "artifact_patterns: [result.html]\nexternal_artifacts: [/tmp/hardcase-test-result.html]\ncache_paths: [/tmp/hardcase-test-cache/]",
    ).replace(
        "Build the original task.",
        "Build the original task at /tmp/hardcase-test-result.html using /tmp/hardcase-test-cache/weights.",
    )
    original = store.save_case("example", markdown)
    run = runner.submit(["example"], [profile(child_script([success_event()]))])[0]
    store.save_case("example", markdown.replace("original task", "edited task"))
    runner._execute(run["id"])
    result = store.run(run["id"])
    workspace = store.run_dir(run["id"]) / "workspace"
    prompt = (store.run_dir(run["id"]) / "prompt.txt").read_text()
    assert result["status"] == "completed"
    assert result["case_revision"] == original["revision"]
    assert result["case_snapshot"]["markdown"] == markdown
    assert (store.run_dir(run["id"]) / "case.md").read_text() == markdown
    assert "Build the original task" in prompt
    assert "edited task" not in prompt
    assert str(workspace / "hardcase-test-result.html") in prompt
    assert str(workspace / "tmp" / "hardcase-test-cache" / "weights") in prompt
    assert result["provenance"]["path_overrides"] == {
        "/tmp/hardcase-test-result.html": str(workspace / "hardcase-test-result.html"),
        "/tmp/hardcase-test-cache/": str(workspace / "tmp" / "hardcase-test-cache") + "/",
    }
    assert result["provenance"]["prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()


@pytest.mark.parametrize(("harness", "scoped"), [("codex", True), ("claude", False)])
def test_finished_episode_prunes_workspace_and_scoped_tmpdir_but_keeps_deliverables(
    runner, store, monkeypatch, tmp_path, harness, scoped
):
    system_tmp = tmp_path / "system-tmp"
    system_tmp.mkdir()
    monkeypatch.setattr(cleanup_module, "EPISODE_TMP_ROOT", system_tmp)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "operator-codex"))
    script = "\n".join(
        [
            "import json, os",
            "from pathlib import Path",
            "Path('result.html').write_text('<html><body>Test deliverable</body></html>')",
            "Path('package.json').write_text('{}')",
            "for name in ('tmp/uv-cache/wheel.whl', 'node_modules/pkg/index.js'):",
            "    Path(name).parent.mkdir(parents=True, exist_ok=True)",
            "    Path(name).write_text('recreatable')",
            "scratch = os.environ.get('TMPDIR', '')",
            "Path('tmpdir.txt').write_text(scratch)",
            "Path('codex_home.txt').write_text(os.environ.get('CODEX_HOME', ''))",
            f"if scratch.startswith({str(system_tmp)!r}):",
            "    Path(scratch, 'scratch.txt').write_text('scratch')",
            f"events = {[success_event()]!r}",
            "for event in events: print(json.dumps(event), flush=True)",
        ]
    )
    requested = {**profile(script), "harness": harness}
    runner.start()
    queued = runner.submit(["example"], [requested])[0]
    result = terminal(store, queued["id"])
    assert result["status"] == "completed"
    workspace = store.run_dir(queued["id"]) / "workspace"
    assert (workspace / "result.html").is_file()
    assert (workspace / "package.json").is_file()
    assert not (workspace / "tmp").exists()
    assert not (workspace / "node_modules").exists()
    assert any(item["name"] == "result.html" for item in result["artifacts"])
    report = result["workspace_cleanup"]
    assert {item["path"] for item in report["paths"]} == {"tmp/uv-cache", "node_modules"}
    assert report["dependency_dirs"] == ["node_modules"]
    observed = (workspace / "tmpdir.txt").read_text()
    codex_home = (workspace / "codex_home.txt").read_text()
    if scoped:
        assert Path(observed) == cleanup_module.episode_tmpdir(queued["id"])
        assert not Path(observed).exists()
        assert report["episode_tmpdir"]["path"] == observed
        assert result["provenance"]["episode_tmpdir"] == observed
        # Without its own home, Codex adds the operator's AGENTS.md and memories to the prompt.
        assert Path(codex_home) == Path(observed) / "codex-home"
        assert (store.run_dir(queued["id"]) / "codex-sessions").is_dir()
    else:
        assert "codex-home" not in codex_home
        assert "episode_tmpdir" not in report
        assert "episode_tmpdir" not in result["provenance"]
        assert list(system_tmp.iterdir()) == []


@pytest.mark.parametrize(("harness", "login"), [("codex", []), ("claude", ["ANTHROPIC_API_KEY"])])
def test_harness_children_inherit_no_operator_credentials_but_their_own_login(
    runner, store, monkeypatch, tmp_path, harness, login
):
    # A custom provider run printed its environment, sending every inherited key to the model provider.
    system_tmp = tmp_path / "system-tmp"
    system_tmp.mkdir()
    monkeypatch.setattr(cleanup_module, "EPISODE_TMP_ROOT", system_tmp)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "operator-codex"))
    for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITLAB_TOKEN", "DD_APP_KEY"):
        monkeypatch.setenv(name, "operator-secret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/operator/agent.sock")
    monkeypatch.setenv("PROFILE_PASSTHROUGH_TOKEN", "chosen-by-profile")
    script = "\n".join(
        [
            "import json, os, re",
            "from pathlib import Path",
            "Path('result.html').write_text('<html><body>Test deliverable</body></html>')",
            "names = [n for n in os.environ if re.search('KEY|TOKEN|SECRET|PASSWORD|AUTH', n, re.I)]",
            "Path('credentials.json').write_text(json.dumps(sorted(names)))",
            f"print(json.dumps({success_event()!r}), flush=True)",
        ]
    )
    requested = {
        **profile(script, env_passthrough=["PROFILE_PASSTHROUGH_TOKEN"]),
        "harness": harness,
    }
    runner.start()
    queued = runner.submit(["example"], [requested])[0]
    result = terminal(store, queued["id"])
    assert result["status"] == "completed", result.get("error")
    seen = json.loads((store.run_dir(queued["id"]) / "workspace" / "credentials.json").read_text())
    assert seen == sorted([*login, "PROFILE_PASSTHROUGH_TOKEN"])
    assert result["provenance"]["inherited_credentials"]["kept"] == seen


@pytest.mark.parametrize("exit_code", [0, 4])
def test_dependency_script_runs_before_the_harness_and_failure_skips_it(runner, store, exit_code):
    tool = store.root / "cases" / "dependencies" / "tool.sh"
    tool.parent.mkdir(parents=True)
    tool.write_text(f"#!/bin/sh\necho preparing\nexit {exit_code}\n")
    tool.chmod(0o755)
    store.save_case(
        "example",
        CASE.replace(
            "timeout_seconds: 60", "timeout_seconds: 60\ndependency_script: dependencies/tool.sh"
        ),
    )
    runner.start()
    queued = runner.submit(["example"], [profile(child_script([success_event()]))])[0]
    result = terminal(store, queued["id"])
    run_dir = store.run_dir(queued["id"])
    assert "preparing" in (run_dir / "dependencies.log").read_text()
    assert result["provenance"]["dependency_script"]["exit_code"] == exit_code
    if exit_code == 0:
        assert result["status"] == "completed"
    else:
        assert result["status"] == "failed"
        assert "cases/dependencies/tool.sh failed (exit 4)" in result["error"]
        assert not (run_dir / "workspace" / "result.html").exists()


def test_host_tools_are_brokered_to_the_harness_and_logged(runner, store, tmp_path, monkeypatch):
    bin_dir = tmp_path / "host-bin"
    bin_dir.mkdir()
    tool = bin_dir / "render"
    tool.write_text('#!/bin/sh\necho "rendered $*" > render.txt\necho done\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    store.save_case(
        "example",
        CASE.replace("timeout_seconds: 60", "timeout_seconds: 60\nhost_tools: [render]"),
    )
    script = "\n".join(
        [
            "import json, subprocess",
            "from pathlib import Path",
            "Path('result.html').write_text('<html><body>Test deliverable</body></html>')",
            "completed = subprocess.run(['render', '--still'], capture_output=True, text=True)",
            "Path('shim.txt').write_text(f'{completed.returncode}:{completed.stdout}')",
            f"events = {[success_event()]!r}",
            "for event in events: print(json.dumps(event), flush=True)",
        ]
    )
    runner.start()
    queued = runner.submit(["example"], [profile(script)])[0]
    result = terminal(store, queued["id"], timeout=30)
    run_dir = store.run_dir(queued["id"])
    assert result["status"] == "completed"
    assert (run_dir / "workspace" / "shim.txt").read_text() == "0:done\n"
    assert (run_dir / "workspace" / "render.txt").read_text() == "rendered --still\n"
    assert result["provenance"]["host_tools"]["invocations"] == 1
    assert "Host tools: render" in (run_dir / "prompt.txt").read_text()
    assert json.loads((run_dir / "host-tools.jsonl").read_text())["exit_code"] == 0


def test_submit_can_override_the_budget_and_link_a_retry(runner, store):
    original = runner.submit(["example"], [profile()])[0]
    runner.cancel(original["id"])
    reason = "Timed out at the case budget"
    retry = runner.submit(
        ["example"], [profile()], timeout_seconds=7200, retry_of=original["id"], retry_reason=reason
    )[0]
    assert retry["case_snapshot"]["timeout_seconds"] == 7200
    assert retry["settings"]["budget_override"] == {
        "case_timeout_seconds": 60,
        "timeout_seconds": 7200,
    }
    assert (retry["retry_of"], retry["retry_reason"]) == (original["id"], reason)
    assert store.run(original["id"])["recovery"] == {"retry_run_id": retry["id"], "reason": reason}
    with pytest.raises(ValueError, match="retry"):
        runner.submit(
            ["example"], [profile(), {**profile(), "id": "second"}], retry_of=original["id"]
        )


def test_submit_rejects_a_missing_dependency_script(runner, store):
    store.save_case(
        "example",
        CASE.replace(
            "timeout_seconds: 60", "timeout_seconds: 60\ndependency_script: dependencies/missing.sh"
        ),
    )
    with pytest.raises(ValueError, match="not found"):
        runner.submit(["example"], [profile()])
    assert store.runs() == []


def test_effective_prompt_leaves_source_unchanged_and_keeps_model_safety_contract(tmp_path):
    case = {
        "prompt": "Write /tmp/output.html using /tmp/cache/models/.",
        "external_artifacts": ["/tmp/output.html"],
        "cache_paths": ["/tmp/cache/", "/tmp/cache/models/"],
        "safety": {"production": "read-only"},
    }
    original = json.loads(json.dumps(case))
    prompt, paths = effective_prompt(case, profile(), tmp_path)
    assert case == original
    assert str(tmp_path / "tmp" / "models") + "/" in prompt
    assert str(tmp_path / "output.html") in prompt
    assert paths["/tmp/cache/models/"] != paths["/tmp/cache/"]
    assert f"Hardcase selected {MODEL} at reasoning effort high" in prompt
    # "Use exactly X ... report the exact error" made models that believe they are X' refuse tasks.
    assert "never substitute" not in prompt
    assert "at most 8 concurrent read-only queries" in prompt


class FakeChild:
    """A deterministic child for cancellation and clock boundary tests."""

    def __init__(self, *args, **kwargs):
        self.pid = 2_147_483_000
        self.returncode = None
        self.stdin = io.StringIO()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake-child", timeout)
        return self.returncode


class PausedCancellation:
    def __init__(self):
        self.event = threading.Event()
        self.in_wait = threading.Event()
        self.release = threading.Event()

    def set(self):
        self.event.set()

    def is_set(self):
        return self.event.is_set()

    def wait(self, timeout=None):
        self.in_wait.set()
        assert self.release.wait(3), "Test did not release the paused execution loop"
        return self.event.is_set()


def test_running_cancel_stays_cancelled_when_child_exits_before_next_poll(
    runner, store, monkeypatch
):
    run = runner.submit(["example"], [profile()])[0]
    cancel = PausedCancellation()
    runner.cancellations[run["id"]] = cancel
    monkeypatch.setattr(runner, "_setup", lambda *args: {})
    monkeypatch.setattr(runner_module.subprocess, "Popen", FakeChild)
    monkeypatch.setattr(runner, "_terminate", lambda process: setattr(process, "returncode", -15))
    execution = threading.Thread(target=runner._execute, args=(run["id"],), daemon=True)
    execution.start()
    try:
        assert cancel.in_wait.wait(3)
        runner.cancel(run["id"])
    finally:
        cancel.release.set()
        execution.join(timeout=3)
    assert not execution.is_alive()
    result = store.run(run["id"])
    assert result["status"] == "cancelled"
    assert result["exit_code"] == -15
    assert result["error"] == "Execution cancelled."


def test_timeout_terminates_child_and_preserves_distinct_terminal_status(
    runner, store, monkeypatch
):
    run = runner.submit(["example"], [profile()])[0]
    clock = SimpleNamespace(value=0)
    monkeypatch.setattr(runner_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    monkeypatch.setattr(runner, "_setup", lambda *args: {})
    children = []

    def start_child(*args, **kwargs):
        child = FakeChild()
        children.append(child)
        clock.value = 61
        return child

    monkeypatch.setattr(runner_module.subprocess, "Popen", start_child)
    monkeypatch.setattr(runner, "_terminate", lambda process: setattr(process, "returncode", -15))
    runner._execute(run["id"])
    result = store.run(run["id"])
    assert result["status"] == "timed_out"
    assert result["error"] == "Exceeded case time limit (60 seconds)."
    assert result["duration_seconds"] == 61
    assert children[0].returncode == -15
    assert result["id"] not in runner.processes


def lingering_script(event: dict) -> str:
    return "\n".join(
        [
            "import json, time",
            "from pathlib import Path",
            "Path('result.html').write_text('<html><body>Test deliverable</body></html>')",
            f"print(json.dumps({event!r}), flush=True)",
            "time.sleep(120)",
        ]
    )


@pytest.mark.parametrize(
    ("event", "status", "error"),
    [
        (success_event(), "completed", None),
        (success_event(is_error=True, error="model_not_found"), "failed", "model_not_found"),
    ],
)
def test_harness_that_stays_alive_after_its_final_result_is_stopped(
    runner, store, monkeypatch, event, status, error
):
    monkeypatch.setattr(runner_module, "REFRESH_INTERVAL_SECONDS", 0.1)
    monkeypatch.setattr(runner_module, "LINGER_GRACE_SECONDS", {"error": 0.3, "success": 0.3})
    runner.start()
    run = runner.submit(["example"], [profile(lingering_script(event))])[0]
    result = terminal(store, run["id"])
    assert (result["status"], result["error"]) == (status, error)
    assert result["exit_code"] != 0
    stopped = result["provenance"]["stopped_after_final_result"]
    assert stopped["result"] == ("success" if status == "completed" else "error")
    assert result["artifacts"]


def _finished_reconciliation_record(store, *, events=None, **fields):
    run = store.new_run(store.case("example"), profile())
    directory = store.run_dir(run["id"])
    records = (
        events
        if events is not None
        else [
            {"type": "system", "model": MODEL},
            {"type": "tool_use", "payload": "x" * 2000},
            success_event(),
        ]
    )
    (directory / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in records))
    (directory / "stderr.log").write_text("Existing diagnostic output.\n")
    artifacts = directory / "artifacts"
    artifacts.mkdir(exist_ok=True)
    artifact = artifacts / "result.html"
    artifact.write_text("<html><body>Existing output, not regenerated.</body></html>")
    values = {
        "status": "failed",
        "exit_code": 0,
        "finished_at": "2026-08-29T18:00:00Z",
        "duration_seconds": 10,
        "error": "Harness exited 0 without a successful terminal event.",
        "validation": {
            "status": "unverified",
            "checks": [
                {
                    "name": "review",
                    "status": "unverified",
                    "detail": "Static analysis only; runtime not verified.",
                }
            ],
        },
        "artifacts": [
            {"path": "result.html", "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
        ],
        "provenance": {"retained_note": "existing metadata", "model_audit": "reported_match"},
    }
    return store.update_run(run["id"], **{**values, **fields})


def test_refresh_exposes_native_execution_metrics_in_telemetry(runner, store):
    event = success_event(duration_ms=9595285, duration_api_ms=7469640, num_turns=493)
    record = _finished_reconciliation_record(store, harness="claude", events=[event])
    parsed = runner._refresh(record["id"], 9596)
    refreshed = store.run(record["id"])
    assert refreshed["telemetry"]["execution_metrics"] == parsed["execution_metrics"]
    assert refreshed["telemetry"]["execution_metrics"]["harness_turns"] == 493
    assert refreshed["status"] == record["status"]
    assert refreshed["error"] == record["error"]


def test_reconcile_repairs_old_prefix_false_failure_without_rerun_and_is_idempotent(
    runner, store, monkeypatch
):
    import hc.store as store_module

    events = [
        {"type": "system", "model": MODEL},
        {"type": "tool_use", "payload": "x" * 2000},
        success_event(),
    ]
    original_iterator = store.iter_events
    # Reproduce the old reader's exact consequence: only the first complete
    # event is visible to the worker, despite success later in the raw log.
    monkeypatch.setattr(store, "iter_events", lambda run_id: iter(events[:1]))
    queued = runner.submit(
        ["example"], [profile(child_script(events, stderr="Existing diagnostic output.\n"))]
    )[0]
    runner._execute(queued["id"])
    failed = store.run(queued["id"])
    assert failed["status"] == "failed"
    assert failed["exit_code"] == 0
    assert failed["error"] == "Existing diagnostic output.\n"
    monkeypatch.setattr(store, "iter_events", original_iterator)
    record = store.update_run(
        failed["id"],
        provenance={**failed["provenance"], "retained_note": "existing metadata"},
        validation={**failed["validation"], "scope": "Static analysis only; runtime not verified."},
    )
    directory = store.run_dir(record["id"])
    raw = (directory / "events.jsonl").read_bytes()
    artifact_info = next(item for item in record["artifacts"] if item["name"] == "result.html")
    artifact_path = directory / "artifacts" / artifact_info["path"]
    artifact = artifact_path.read_bytes()
    assert len(raw) > 128
    monkeypatch.setattr(store_module, "MAX_EVENTS_BYTES", 128)
    monkeypatch.setattr(runner_module, "utc_now", lambda: "2026-08-29T20:00:00Z")

    def forbidden(*args, **kwargs):
        pytest.fail("Reconciliation must not run a model or rewrite artifacts")

    monkeypatch.setattr(runner_module.subprocess, "Popen", forbidden)
    monkeypatch.setattr(runner_module, "snapshot_artifacts", forbidden)
    monkeypatch.setattr(runner_module, "validate_artifacts", forbidden)
    result = runner.reconcile(record["id"])
    assert result["status"] == "completed"
    assert result["error"] is None
    assert result["exit_code"] == 0
    assert result["finished_at"] == record["finished_at"]
    assert result["validation"] == record["validation"]
    assert result["artifacts"] == record["artifacts"]
    assert result["provenance"]["retained_note"] == "existing metadata"
    assert result["usage"]["input_tokens"] == 20
    history = result["provenance"]["reconciliation_history"]
    assert len(history) == 1
    assert history[0]["timestamp"] == "2026-08-29T20:00:00Z"
    assert history[0]["reason"] == "full_stream_native_terminal_success"
    assert history[0]["previous_status"] == "failed"
    assert history[0]["previous_error"] == record["error"]
    assert runner.reconcile(record["id"]) == result
    assert (directory / "events.jsonl").read_bytes() == raw
    assert artifact_path.read_bytes() == artifact
    assert (directory / "stderr.log").read_text() == "Existing diagnostic output.\n"


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "cancelled"},
        {"status": "timed_out"},
        {"status": "interrupted"},
        {"exit_code": 1},
        {"exit_code": -15},
        {"exit_code": None},
        {"exit_code": False},
        {"finished_at": None},
        {"error": "Original failure.\nArtifact archive failed: capture failed"},
        {
            "validation": {
                "status": "unverified",
                "checks": [{"name": "archive", "status": "failed", "detail": "Capture failed"}],
            }
        },
    ],
)
def test_reconcile_never_promotes_protected_status_exit_or_archive_failures(runner, store, fields):
    record = _finished_reconciliation_record(store, **fields)
    result = runner.reconcile(record["id"])
    assert result["status"] == record["status"]
    assert result["error"] == record["error"]
    assert "reconciliation_history" not in result["provenance"]


@pytest.mark.parametrize(
    "events",
    [
        [{"type": "system", "model": MODEL}],
        [
            success_event(
                is_error=True, subtype="error_during_execution", error={"message": "Native failure"}
            )
        ],
        [success_event(model="unexpected-model")],
        [{key: value for key, value in success_event().items() if key != "model"}],
    ],
)
def test_reconcile_requires_native_success_and_positive_matching_model_audit(runner, store, events):
    record = _finished_reconciliation_record(store, events=events)
    result = runner.reconcile(record["id"])
    assert result["status"] == "failed"
    assert result["error"] == record["error"]
    assert "reconciliation_history" not in result["provenance"]


def test_reconcile_does_not_promote_success_with_a_skipped_event_record(runner, store, monkeypatch):
    import hc.store as store_module

    record = _finished_reconciliation_record(store)
    monkeypatch.setattr(store_module, "MAX_EVENT_RECORD_BYTES", 512)
    result = runner.reconcile(record["id"])
    assert result["status"] == "failed"
    assert result["provenance"]["model_audit"] == "incomplete"
    assert result["usage"]["event_stream"]["complete"] is False
    assert "reconciliation_history" not in result["provenance"]


@pytest.mark.parametrize(
    "session",
    [
        {
            "reported_models": [MODEL],
            "reported_efforts": ["high"],
            "event_stream": {"complete": False},
        },
        {
            "reported_models": [MODEL],
            "reported_efforts": ["low"],
            "event_stream": {"complete": True},
        },
    ],
)
def test_reconcile_does_not_promote_incomplete_session_audit_or_effort_mismatch(
    runner, store, monkeypatch, session
):
    record = _finished_reconciliation_record(store)
    monkeypatch.setattr(
        runner_module, "collect_session_provenance", lambda *args, **kwargs: session
    )
    result = runner.reconcile(record["id"])
    assert result["status"] == "failed"
    assert "reconciliation_history" not in result["provenance"]


@pytest.mark.parametrize("mismatch", ["model", "effort"])
def test_reconcile_demotes_completed_runs_with_new_native_policy_violation(
    runner, store, monkeypatch, mismatch
):
    events = [success_event(model="unexpected-model" if mismatch == "model" else MODEL)]
    record = _finished_reconciliation_record(store, status="completed", error=None, events=events)
    if mismatch == "effort":
        monkeypatch.setattr(
            runner_module,
            "collect_session_provenance",
            lambda *args, **kwargs: {
                "reported_models": [MODEL],
                "reported_efforts": ["low"],
                "event_stream": {"complete": True},
            },
        )
    result = runner.reconcile(record["id"])
    assert result["status"] == "failed"
    assert f"{mismatch.capitalize()} policy violation" in result["error"]
    assert result["provenance"]["model_audit"] == "mismatch"
    history = result["provenance"]["reconciliation_history"]
    assert history[0]["previous_status"] == "completed"
    assert history[0]["previous_error"] is None
    assert history[0]["reason"] == "full_stream_model_or_effort_mismatch"
    assert history[0]["timestamp"]
    assert runner.reconcile(record["id"]) == result


def test_reconciliation_preserves_unrelated_provenance_added_during_log_scan(
    runner, store, monkeypatch
):
    record = _finished_reconciliation_record(store)
    original = runner_module.collect_session_provenance

    def session(*args, **kwargs):
        current = store.run(record["id"])
        store.update_run(
            record["id"], provenance={**current["provenance"], "concurrent_qa": "preserve"}
        )
        return original(*args, **kwargs)

    monkeypatch.setattr(runner_module, "collect_session_provenance", session)
    result = runner.reconcile(record["id"])
    assert result["status"] == "completed"
    assert result["provenance"]["concurrent_qa"] == "preserve"


def _claude_api_error_events(error_code=None):
    error = (
        f"There's an issue with the selected model ({MODEL}). "
        "It may not exist or you may not have access to it. Run --model to pick a different model."
        if error_code == "model_not_found"
        else "API Error: Request rejected (429): input token rate limit 2,000,000/min"
    )
    return [
        {"type": "system", "subtype": "init", "model": MODEL},
        {
            "type": "assistant",
            "error": error_code,
            "message": {
                "id": "local-error",
                "role": "assistant",
                "type": "message",
                "model": "<synthetic>",
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
                "content": [{"type": "text", "text": error}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "result": error,
            "terminal_reason": "api_error",
            "usage": {
                "input_tokens": 50,
                "output_tokens": 10,
                "cache_creation_input_tokens": 2,
                "cache_read_input_tokens": 1,
            },
            "total_cost_usd": 0.2,
        },
        {"type": "system", "subtype": "task_notification"},
    ]


@pytest.mark.parametrize("error_code", [None, "model_not_found"])
def test_reconcile_corrects_only_false_synthetic_model_cause_and_keeps_failure(
    runner, store, error_code
):
    legacy_error = f"Model policy violation: requested {MODEL}, observed ['<synthetic>']."
    events = _claude_api_error_events(error_code)
    record = _finished_reconciliation_record(
        store, events=events, harness="claude", exit_code=1, error=legacy_error
    )
    directory = store.run_dir(record["id"])
    raw = (directory / "events.jsonl").read_bytes()
    artifact = (directory / "artifacts" / "result.html").read_bytes()
    result = runner.reconcile(record["id"])
    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["error"] == events[2]["result"]
    assert result["provenance"]["model_audit"] == "reported_match"
    assert result["provenance"]["reported_models"] == [MODEL]
    assert result["usage"]["input_tokens"] == 53
    assert result["usage"]["output_tokens"] == 10
    assert result["usage"]["cost_usd"] == 0.2
    assert result["validation"] == record["validation"]
    history = result["provenance"]["reconciliation_history"]
    assert len(history) == 1
    assert history[0]["reason"] == "claude_synthetic_diagnostic_error_correction"
    assert history[0]["previous_status"] == "failed"
    assert history[0]["previous_error"] == legacy_error
    assert history[0]["timestamp"]
    assert runner.reconcile(record["id"]) == result
    assert (directory / "events.jsonl").read_bytes() == raw
    assert (directory / "artifacts" / "result.html").read_bytes() == artifact


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "cancelled"},
        {"status": "timed_out"},
        {"status": "interrupted"},
        {"exit_code": 0},
        {"error": "A genuine different failure"},
        {"validation": {"checks": [{"name": "archive", "status": "failed"}]}},
    ],
)
def test_synthetic_error_correction_does_not_overwrite_other_failure_causes(runner, store, fields):
    values = {
        "harness": "claude",
        "exit_code": 1,
        "error": f"Model policy violation: requested {MODEL}, observed ['<synthetic>'].",
    }
    record = _finished_reconciliation_record(
        store, events=_claude_api_error_events(), **{**values, **fields}
    )
    result = runner.reconcile(record["id"])
    assert result["status"] == record["status"]
    assert result["error"] == record["error"]
    assert "reconciliation_history" not in result["provenance"]


def test_synthetic_error_correction_never_masks_a_real_model_mismatch(runner, store):
    events = _claude_api_error_events()
    events.insert(1, {"type": "assistant", "message": {"model": "actually-unexpected"}})
    error = f"Model policy violation: requested {MODEL}, observed ['actually-unexpected', '<synthetic>']."
    record = _finished_reconciliation_record(
        store, events=events, harness="claude", exit_code=1, error=error
    )
    result = runner.reconcile(record["id"])
    assert result["status"] == "failed"
    assert result["error"] == error
    assert result["provenance"]["model_audit"] == "mismatch"
    assert "actually-unexpected" in result["provenance"]["reported_models"]
    assert "reconciliation_history" not in result["provenance"]


def test_synthetic_error_correction_requires_matching_native_terminal_error(runner, store):
    events = _claude_api_error_events("model_not_found")
    events[2]["result"] = "A different terminal API failure"
    error = f"Model policy violation: requested {MODEL}, observed ['<synthetic>']."
    record = _finished_reconciliation_record(
        store, events=events, harness="claude", exit_code=1, error=error
    )
    result = runner.reconcile(record["id"])
    assert result["status"] == "failed"
    assert result["error"] == error
    assert "reconciliation_history" not in result["provenance"]


def test_terminate_kills_detached_child_after_root_exits(monkeypatch):
    child_code = (
        "import os, signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print(os.getpid(), flush=True); time.sleep(60)"
    )
    root_code = (
        "import subprocess, sys; "
        f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}], start_new_session=True); "
        "child.wait()"
    )
    root = subprocess.Popen(
        [sys.executable, "-c", root_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child = None
    monkeypatch.setattr(runner_module, "TERMINATE_GRACE_SECONDS", 0.1, raising=False)
    monkeypatch.setattr(runner_module, "KILL_GRACE_SECONDS", 0.5, raising=False)
    try:
        assert select.select([root.stdout], [], [], 5)[0], (
            "Detached test child did not become ready"
        )
        child = psutil.Process(int(root.stdout.readline().strip()))
        assert child.ppid() == root.pid
        assert os.getpgid(child.pid) == child.pid != root.pid
        started = time.monotonic()
        Runner._terminate(root)
        assert root.poll() == -signal.SIGTERM
        assert not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
        assert time.monotonic() - started < 2
    finally:
        if root.poll() is None:
            root.kill()
        root.wait(timeout=3)
        if child is not None:
            try:
                if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                    child.kill()
            except psutil.Error:
                pass
        root.stdout.close()
        root.stderr.close()


@pytest.fixture
def cleanup_tree(monkeypatch):
    signals = []
    processes = {}
    clock = SimpleNamespace(value=0.0)

    class ObservedProcess:
        def __init__(self, pid, birth, parent):
            self.pid, self.birth, self.parent = pid, birth, parent
            self.group, self.argv = pid, ["test-process", str(pid)]
            self.alive, self.ignore_term = True, False
            self.descendants, self.children_calls = [], 0
            self.identity_error = self.on_signal = self.on_children = None
            processes[pid] = self

        def create_time(self):
            if self.identity_error:
                raise self.identity_error
            return self.birth

        def ppid(self):
            return self.parent

        def cmdline(self):
            return self.argv

        def status(self):
            if not self.alive:
                raise psutil.NoSuchProcess(self.pid)
            return psutil.STATUS_SLEEPING

        def children(self, recursive=False):
            assert recursive
            self.children_calls += 1
            if self.on_children:
                self.on_children()
            return self.descendants

        def send_signal(self, signum):
            signals.append((self.pid, signum))
            if self.on_signal:
                self.on_signal(signum)
            elif signum == signal.SIGKILL or not self.ignore_term:
                self.alive = False

    def lookup(pid):
        if pid not in processes or not processes[pid].alive:
            raise psutil.NoSuchProcess(pid)
        return processes[pid]

    root = ObservedProcess(1_200_001, 1000.0, os.getpid())
    child = ObservedProcess(1_200_002, 1001.0, root.pid)
    root.descendants = [child]
    handle = SimpleNamespace(pid=root.pid, returncode=None)

    def poll():
        if not root.alive and handle.returncode is None:
            handle.returncode = -signal.SIGTERM
        return handle.returncode

    handle.poll = poll
    monkeypatch.setattr(
        runner_module,
        "psutil",
        SimpleNamespace(
            Process=lookup,
            Error=psutil.Error,
            NoSuchProcess=psutil.NoSuchProcess,
            STATUS_ZOMBIE=psutil.STATUS_ZOMBIE,
        ),
    )
    monkeypatch.setattr(
        runner_module,
        "os",
        SimpleNamespace(getpid=os.getpid, getpgid=lambda pid: lookup(pid).group),
    )
    monkeypatch.setattr(
        runner_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.value,
            sleep=lambda seconds: setattr(clock, "value", clock.value + seconds),
        ),
    )
    monkeypatch.setattr(runner_module, "TERMINATE_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(runner_module, "KILL_GRACE_SECONDS", 0.1)
    # These PIDs are fake, so the kernel cannot list them. Use the psutil path on every platform.
    monkeypatch.setattr(runner_module.process_table, "_LIBPROC", None)
    return SimpleNamespace(
        root=root,
        child=child,
        handle=handle,
        process=ObservedProcess,
        signals=signals,
        clock=clock,
    )


def test_cleanup_never_kills_reused_descendant_pid(cleanup_tree):
    tree = cleanup_tree

    def reused_after_term(signum):
        assert signum == signal.SIGTERM
        tree.child.birth += 50  # Old child exited; the PID now identifies someone else.

    tree.child.on_signal = reused_after_term
    Runner._terminate(tree.handle)
    assert tree.signals == [(tree.root.pid, signal.SIGTERM), (tree.child.pid, signal.SIGTERM)]
    assert tree.child.alive


@pytest.mark.parametrize("error", [psutil.AccessDenied(1_200_002), psutil.NoSuchProcess(1_200_002)])
def test_cleanup_tolerates_uninspectable_descendant_and_stops_verified_sibling(cleanup_tree, error):
    tree = cleanup_tree
    tree.child.identity_error = error
    sibling = tree.process(1_200_003, 1002.0, tree.root.pid)
    tree.root.descendants.append(sibling)
    Runner._terminate(tree.handle)
    assert tree.signals == [(tree.root.pid, signal.SIGTERM), (sibling.pid, signal.SIGTERM)]
    assert tree.child.alive
    assert not sibling.alive


@pytest.mark.parametrize("field,value", [("parent", 999_999), ("group", 999_999)])
def test_live_cleanup_does_not_signal_unowned_root_or_tree(cleanup_tree, field, value):
    tree = cleanup_tree
    setattr(tree.root, field, value)
    Runner._terminate(tree.handle)
    assert tree.signals == []
    assert tree.root.children_calls == 0


@pytest.mark.parametrize("mismatch", ["birth", "argv", "group"])
def test_persisted_cleanup_keeps_owner_identity_gates(cleanup_tree, mismatch):
    tree = cleanup_tree
    owner = {"pid": tree.root.pid, "create_time": tree.root.birth, "argv": tree.root.argv}
    if mismatch == "birth":
        owner["create_time"] -= 1
    elif mismatch == "argv":
        owner["argv"] = ["unrelated-process"]
    else:
        tree.root.group = 999_999
    Runner._stop_persisted_process({"process": owner})
    assert tree.signals == []
    assert tree.root.children_calls == 0


def test_persisted_cleanup_stops_verified_detached_tree_after_restart(cleanup_tree):
    tree = cleanup_tree
    tree.root.parent = 1
    tree.child.ignore_term = True
    owner = {"pid": tree.root.pid, "create_time": tree.root.birth, "argv": tree.root.argv}
    Runner._stop_persisted_process({"process": owner})
    assert tree.signals == [
        (tree.root.pid, signal.SIGTERM),
        (tree.child.pid, signal.SIGTERM),
        (tree.child.pid, signal.SIGKILL),
    ]
    assert not tree.child.alive
    assert tree.clock.value <= 0.2


def test_cleanup_rejects_root_pid_replacement_during_tree_snapshot(cleanup_tree):
    tree = cleanup_tree
    tree.root.on_children = lambda: setattr(tree.root, "birth", tree.root.birth + 50)
    Runner._terminate(tree.handle)
    assert tree.signals == []


@pytest.mark.parametrize("exit_code", [0, 1])
def test_normal_root_exit_cleans_observed_detached_child_but_not_sibling(
    runner, store, monkeypatch, exit_code
):
    monkeypatch.setattr(runner_module, "DESCENDANT_SCAN_INTERVAL_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(runner_module, "TERMINATE_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(runner_module, "KILL_GRACE_SECONDS", 0.5)
    child_code = (
        "import json, os, psutil, signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path('.detached-owner.json').write_text(json.dumps({'pid': os.getpid(), "
        "'create_time': psutil.Process().create_time()})); time.sleep(60)"
    )
    script = "\n".join(
        [
            "import json, subprocess, sys, time",
            "from pathlib import Path",
            "Path('result.html').write_text('<html><body>Test deliverable</body></html>')",
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)",
            "time.sleep(1.5)",
            f"print(json.dumps({success_event()!r}), flush=True)",
            f"raise SystemExit({exit_code})",
        ]
    )
    sibling = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    child = None
    try:
        runner.start()
        run = runner.submit(["example"], [profile(script)])[0]
        pid_file = store.run_dir(run["id"]) / "workspace" / ".detached-owner.json"
        deadline = time.monotonic() + 30
        identity = None
        while time.monotonic() < deadline:
            try:
                identity = json.loads(pid_file.read_text())
                break
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.01)
        assert identity, "Detached test child did not report its birth identity"
        try:
            observed = psutil.Process(identity["pid"])
            if observed.create_time() == identity["create_time"]:
                child = observed
        except psutil.NoSuchProcess:
            pass  # A slow test observer may arrive after successful cleanup.
        result = terminal(store, run["id"])
        assert result["exit_code"] == exit_code
        assert result["status"] == ("completed" if exit_code == 0 else "failed")
        assert child is None or not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
        assert sibling.poll() is None
    finally:
        sibling.terminate()
        sibling.wait(timeout=3)
        if child is not None:
            try:
                if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                    child.kill()
            except psutil.Error:
                pass


def test_observed_descendant_remains_owned_after_reparenting_and_normal_exit(cleanup_tree):
    tree = cleanup_tree
    identities = Runner._track_descendants(tree.handle)
    assert {identity["pid"] for identity in identities} == {tree.root.pid, tree.child.pid}
    tree.root.alive = False
    tree.root.descendants = []
    tree.child.parent = 1
    tree.handle.returncode = 0
    unrelated = tree.process(1_200_003, 1002.0, os.getpid())
    Runner._terminate(tree.handle)
    assert tree.signals == [(tree.child.pid, signal.SIGTERM)]
    assert tree.handle.poll() == 0
    assert unrelated.alive


def test_normal_exit_cleanup_never_adopts_unobserved_orphan(cleanup_tree):
    tree = cleanup_tree
    tree.root.alive = False
    tree.handle.returncode = 1
    tree.child.parent = 1
    Runner._terminate(tree.handle)
    assert tree.signals == []
    assert tree.child.alive
    assert tree.root.children_calls == 0
    assert tree.handle.poll() == 1


def test_recorded_child_pid_reuse_after_normal_exit_is_not_signalled(cleanup_tree):
    tree = cleanup_tree
    Runner._track_descendants(tree.handle)
    tree.root.alive = False
    tree.handle.returncode = 0
    tree.child.birth += 50
    tree.child.parent = os.getpid()
    Runner._terminate(tree.handle)
    assert tree.signals == []
    assert tree.child.alive
    assert tree.handle.poll() == 0


def test_tracking_birth_anchor_blocks_adoption_of_reused_roots_new_tree(cleanup_tree):
    tree = cleanup_tree
    Runner._track_descendants(tree.handle)
    tree.root.birth += 50
    tree.child.birth += 50
    replacement_child = tree.process(1_200_003, 1100.0, tree.root.pid)
    tree.root.descendants = [replacement_child]
    Runner._terminate(tree.handle)
    assert tree.signals == []
    assert tree.root.children_calls == 1
    assert replacement_child.alive


def test_descendant_tracking_bounds_scans_and_prunes_exited_identities(cleanup_tree, monkeypatch):
    tree = cleanup_tree
    monkeypatch.setattr(runner_module, "MAX_TRACKED_PROCESSES", 3)
    second = tree.process(1_200_003, 1002.0, tree.root.pid)
    third = tree.process(1_200_004, 1003.0, tree.root.pid)
    tree.root.descendants += [second, third]
    first = Runner._track_descendants(tree.handle)
    assert {identity["pid"] for identity in first} == {tree.root.pid, tree.child.pid, second.pid}
    for _ in range(20):
        assert len(Runner._track_descendants(tree.handle)) == 3
    assert tree.root.children_calls == 1
    tree.child.alive = False
    tree.root.descendants.remove(tree.child)
    tree.clock.value = runner_module.DESCENDANT_SCAN_INTERVAL_SECONDS + 0.1
    current = Runner._track_descendants(tree.handle)
    assert {identity["pid"] for identity in current} == {tree.root.pid, second.pid, third.pid}
    assert tree.root.children_calls == 2


def test_quiet_tree_defers_inspection_until_its_listing_changes(cleanup_tree, monkeypatch):
    tree = cleanup_tree
    listing = {tree.root.pid, tree.child.pid}
    monkeypatch.setattr(
        runner_module.process_table, "tree_pids", lambda pid, limit=None: set(listing)
    )
    tick = runner_module.DESCENDANT_SCAN_INTERVAL_SECONDS + 0.1
    Runner._track_descendants(tree.handle)
    assert tree.root.children_calls == 1
    for _ in range(5):
        tree.clock.value += tick
        Runner._track_descendants(tree.handle)
    assert tree.root.children_calls == 1

    # A new process is inspected on the next tick, as it is without the listing.
    added = tree.process(1_200_003, 1002.0, tree.root.pid)
    tree.root.descendants.append(added)
    listing.add(added.pid)
    tree.clock.value += tick
    assert added.pid in {item["pid"] for item in Runner._track_descendants(tree.handle)}
    assert tree.root.children_calls == 2

    tree.clock.value += runner_module.DESCENDANT_INSPECTION_INTERVAL_SECONDS + 0.1
    Runner._track_descendants(tree.handle)
    assert tree.root.children_calls == 3

    # Termination must not rely on a listing.
    Runner._track_descendants(tree.handle, force=True)
    assert tree.root.children_calls == 4


def test_listed_pid_without_identity_is_retried_once_before_inspection_waits(
    cleanup_tree, monkeypatch
):
    tree = cleanup_tree
    listing = {tree.root.pid, tree.child.pid}
    monkeypatch.setattr(
        runner_module.process_table, "tree_pids", lambda pid, limit=None: set(listing)
    )
    tick = runner_module.DESCENDANT_SCAN_INTERVAL_SECONDS + 0.1

    # A process that is still forking cannot be inspected yet. The next tick must not skip it.
    tree.child.identity_error = psutil.NoSuchProcess(tree.child.pid)
    assert {item["pid"] for item in Runner._track_descendants(tree.handle)} == {tree.root.pid}
    assert tree.root.children_calls == 1
    tree.child.identity_error = None
    tree.clock.value += tick
    identities = Runner._track_descendants(tree.handle)
    assert {item["pid"] for item in identities} == {tree.root.pid, tree.child.pid}
    assert tree.root.children_calls == 2

    # A zombie stays listed without an identity. It costs one retry, not one inspection per tick.
    listing.add(1_200_099)
    for expected_calls in (3, 4, 4, 4):
        tree.clock.value += tick
        Runner._track_descendants(tree.handle)
        assert tree.root.children_calls == expected_calls
