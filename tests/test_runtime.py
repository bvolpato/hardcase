import hashlib
import json
import os
import signal
import subprocess
import sys
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hc import media, outputs
from hc import runtime as module
from hc.published import PublishedRuns
from hc.runtime import Runtime


class Store:
    def __init__(self, root):
        self.root = root
        self.published = PublishedRuns(root / "results")
        (root / "workspace").mkdir()
        self.data = {
            "id": "run-1",
            "case_id": "case-1",
            "case_snapshot": {"id": "snapshot"},
            "app": None,
            "artifacts": [],
            "validation": {"semantic_quality": "not_assessed"},
        }

    def run(self, run_id):
        assert run_id == "run-1"
        return deepcopy(self.data)

    def run_dir(self, run_id):
        assert run_id == "run-1"
        return self.root

    def update_run(self, run_id, **fields):
        assert run_id == "run-1"
        self.data.update(deepcopy(fields))
        return self.run(run_id)

    def case(self, case_id):
        raise AssertionError("The immutable case snapshot must take priority")

    def archive(self, relative, content="<!doctype html><title>Saved output</title>"):
        path = self.root / "artifacts" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return path


@pytest.fixture
def setup_runtime(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manifest = {
        "command": [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
        "cwd": str(tmp_path / "workspace"),
        "kind": "web",
        "port": 0,
        "source": "hardcase-app.json",
    }
    loader = Mock(return_value=manifest)
    monkeypatch.setattr(module, "load_app_manifest", loader)
    return Runtime(store), store, manifest, loader


def app_record(tmp_path):
    identity = {
        "pid": 7654321,
        "pgid": 7654321,
        "create_time": 12345.5,
        "process_command": ["python", "server.py"],
        "cwd": str(tmp_path / "workspace"),
    }
    return {
        "status": "running",
        "pid": identity["pid"],
        "pgid": identity["pgid"],
        "owner_token": "owned",
        "identities": [identity],
        "port": 43871,
        "url": "http://127.0.0.1:43871",
        "kind": "web",
    }


def test_rejects_cwd_outside_workspace_before_spawning(setup_runtime, tmp_path, monkeypatch):
    runtime, _store, manifest, _ = setup_runtime
    manifest["cwd"] = str(tmp_path)
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    app = runtime.start("run-1")
    assert app["status"] == "failed"
    assert "inside this run's workspace" in app["error"]
    spawn.assert_not_called()


def test_rejects_symlinked_workspace_escape(setup_runtime, tmp_path, monkeypatch):
    runtime, _store, _manifest, _ = setup_runtime
    (tmp_path / "workspace").rmdir()
    (tmp_path / "workspace").symlink_to(tmp_path.parent, target_is_directory=True)
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    assert "confined to the run" in runtime.start("run-1")["error"]
    spawn.assert_not_called()


def test_terminal_app_surfaces_command_without_starting_browser_process(setup_runtime, monkeypatch):
    runtime, _store, manifest, loader = setup_runtime
    manifest.update(kind="terminal", command=["python", "game.py"])
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    app = runtime.start("run-1")
    assert app["status"] == "terminal"
    assert app["command"] == ["python", "game.py"]
    assert "url" not in app
    assert loader.call_args.args[1] == {"id": "snapshot"}
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "placeholder, requested, reserved", [(True, 12345, 0), (False, 12345, 12345), (False, 0, 0)]
)
def test_launch_argv_environment_and_process_group(
    setup_runtime, tmp_path, monkeypatch, placeholder, requested, reserved
):
    runtime, store, manifest, _ = setup_runtime
    manifest.update(
        port=requested, command=["python", "server.py", "{port}" if placeholder else "--from-env"]
    )
    record = app_record(tmp_path)
    process = Mock(pid=record["pid"])
    spawn = Mock(return_value=process)
    reserve = Mock(return_value=43871)
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(module, "_free_port", reserve)
    monkeypatch.setattr(module, "_process_identity", Mock(return_value=record["identities"][0]))
    monkeypatch.setattr(
        runtime,
        "_wait_ready",
        lambda run_id, app: runtime._save_app(run_id, {**app, "status": "running"}),
    )
    app = runtime.start("run-1")
    reserve.assert_called_once_with(reserved)
    argv = spawn.call_args.args[0]
    kwargs = spawn.call_args.kwargs
    assert argv == ["python", "server.py", "43871" if placeholder else "--from-env"]
    assert kwargs["cwd"] == str(tmp_path / "workspace")
    assert kwargs["env"]["PORT"] == kwargs["env"]["HARDCASE_PORT"] == "43871"
    assert kwargs["env"]["HARDCASE_OWNER_TOKEN"] == app["owner_token"]
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["shell"] is False
    assert kwargs["start_new_session"] is True
    assert kwargs["stdout"].closed
    assert app["pid"] == record["pid"]
    assert store.data["app"]["identities"] == record["identities"]


def test_busy_fixed_port_fails_without_starting_another_process(setup_runtime, monkeypatch):
    runtime, _, manifest, _ = setup_runtime
    manifest.update(port=12345, command=["python", "server.py"])
    monkeypatch.setattr(
        module, "_free_port", Mock(side_effect=OSError("[Errno 48] Address already in use"))
    )
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    app = runtime.start("run-1")
    assert app["status"] == "failed"
    assert "[Errno 48] Address already in use" in app["error"]
    spawn.assert_not_called()


def test_readiness_waits_for_cold_imports_in_an_owned_local_app(
    setup_runtime, tmp_path, monkeypatch
):
    runtime, _, _, _ = setup_runtime
    app = app_record(tmp_path)
    clock = SimpleNamespace(now=0.0)

    def advance(seconds):
        clock.now += seconds

    def http_status(*args):
        if clock.now < 25.0:
            raise ConnectionRefusedError("Cold native imports still running")
        return 200

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=advance))
    monkeypatch.setattr(module, "_owned_members", lambda state: state["identities"])
    monkeypatch.setattr(module, "_remember_members", lambda state: None)
    monkeypatch.setattr(module, "_owns_listener", lambda state: True)
    monkeypatch.setattr(module, "_http_status", http_status)
    terminate = Mock(return_value=True)
    monkeypatch.setattr(runtime, "_terminate", terminate)
    result = runtime._wait_ready("run-1", app)
    assert result["status"] == "running"
    assert result["http_status"] == 200
    terminate.assert_not_called()


@pytest.mark.parametrize(
    "http_status, owned, error",
    [(503, True, "HTTP 503"), (200, False, "listener not owned by this run")],
)
def test_readiness_failure_cleans_owned_process_and_preserves_error(
    setup_runtime, tmp_path, monkeypatch, http_status, owned, error
):
    runtime, _, _, _ = setup_runtime
    app = app_record(tmp_path)
    (tmp_path / "app.log").write_text("server setup traceback: missing dependency\n")
    monkeypatch.setattr(module, "READY_TIMEOUT", 0.005)
    monkeypatch.setattr(module, "_owned_members", lambda app: app["identities"])
    monkeypatch.setattr(module, "_remember_members", lambda app: None)
    monkeypatch.setattr(module, "_http_status", lambda *args: http_status)
    monkeypatch.setattr(module, "_owns_listener", lambda app: owned)
    terminate = Mock(return_value=True)
    monkeypatch.setattr(runtime, "_terminate", terminate)
    result = runtime._wait_ready("run-1", app)
    assert result["status"] == "failed"
    assert error in result["error"]
    assert "server setup traceback: missing dependency" in result["error"]
    assert result["cleanup_complete"] is True
    terminate.assert_called_once_with("run-1", app)


def test_stop_does_not_signal_an_unverified_pid(setup_runtime, tmp_path, monkeypatch):
    runtime, store, _, _ = setup_runtime
    store.data["app"] = app_record(tmp_path)
    monkeypatch.setattr(module, "_owned_members", lambda app: [])
    kill = Mock()
    monkeypatch.setattr(module.os, "killpg", kill)
    result = runtime.stop("run-1")
    assert result["status"] == "failed"
    assert "no process was signalled" in result["error"]
    kill.assert_not_called()


def test_stop_signals_only_verified_owned_group(setup_runtime, tmp_path, monkeypatch):
    runtime, store, _, _ = setup_runtime
    app = app_record(tmp_path)
    store.data["app"] = app
    monkeypatch.setattr(module, "_owned_members", lambda state: state["identities"])
    monkeypatch.setattr(module, "_group_processes", lambda state: [])
    kill = Mock()
    monkeypatch.setattr(module.os, "killpg", kill)
    result = runtime.stop("run-1")
    assert result["status"] == "stopped"
    kill.assert_called_once_with(app["pgid"], signal.SIGTERM)


@pytest.mark.parametrize(
    "field,new_value",
    [
        ("create_time", 999.0),
        ("process_command", ["unrelated"]),
        ("cwd", "/unrelated"),
        ("pgid", 888),
    ],
)
def test_pid_recovery_rejects_changed_identity(tmp_path, monkeypatch, field, new_value):
    app = app_record(tmp_path)
    identity = app["identities"][0]
    actual = {**identity, field: new_value}
    monkeypatch.setattr(module, "_process_identity", lambda pid: actual)
    assert not module._identity_matches(identity, app)


def test_pid_recovery_accepts_exact_identity_on_macos_without_environ(tmp_path, monkeypatch):
    app = app_record(tmp_path)
    identity = app["identities"][0]
    monkeypatch.setattr(module, "_process_identity", lambda pid: identity)
    monkeypatch.setattr(module.psutil, "Process", lambda pid: SimpleNamespace(environ=dict))
    assert module._identity_matches(identity, app)


def test_an_env_launcher_that_execs_its_command_keeps_ownership(tmp_path, monkeypatch):
    # A generated app launched through `env UV_CACHE_DIR=... uv run`, and capture lost the app.
    app = app_record(tmp_path)
    identity = {**app["identities"][0], "process_command": ["env", "A=1", "uv", "run", "app.py"]}
    monkeypatch.setattr(module.psutil, "Process", lambda pid: SimpleNamespace(environ=dict))
    for command, owned in ((["uv", "run", "app.py"], True), (["uv", "run", "other.py"], False)):
        actual = {**identity, "process_command": command}
        monkeypatch.setattr(module, "_process_identity", lambda pid, actual=actual: actual)
        assert module._identity_matches(identity, app) is owned


@pytest.mark.parametrize(
    "environment,owned",
    [
        ({"HARDCASE_OWNER_TOKEN": "owned"}, True),
        ({"HARDCASE_OWNER_TOKEN": "other"}, False),
        ({}, False),
    ],
)
def test_script_launcher_exec_keeps_ownership_only_with_matching_token(
    tmp_path, monkeypatch, environment, owned
):
    app = app_record(tmp_path)
    identity = {**app["identities"][0], "process_command": ["/bin/sh", "./run.sh"]}
    actual = {**identity, "process_command": [".venv/bin/python", "app.py"]}
    monkeypatch.setattr(module, "_process_identity", lambda pid: actual)
    monkeypatch.setattr(
        module.psutil, "Process", lambda pid: SimpleNamespace(environ=lambda: environment)
    )

    assert module._identity_matches(identity, app) is owned


@pytest.mark.parametrize(
    "environment,relative_cwd,owned",
    [
        ({"HARDCASE_OWNER_TOKEN": "owned"}, "workspace/packages/server", True),
        ({"HARDCASE_OWNER_TOKEN": "other"}, "workspace/packages/server", False),
        ({}, "workspace/packages/server", False),
        ({"HARDCASE_OWNER_TOKEN": "owned"}, "outside", False),
    ],
)
def test_owned_monorepo_launcher_can_exec_in_a_subdirectory(
    tmp_path, monkeypatch, environment, relative_cwd, owned
):
    app = app_record(tmp_path)
    app["cwd"] = str(tmp_path / "workspace")
    identity = {**app["identities"][0], "process_command": ["sh", "-c", "build && exec pnpm start"]}
    actual = {
        **identity,
        "cwd": str(tmp_path / relative_cwd),
        "process_command": ["node", "server.ts"],
    }
    monkeypatch.setattr(module, "_process_identity", lambda pid: actual)
    monkeypatch.setattr(
        module.psutil, "Process", lambda pid: SimpleNamespace(environ=lambda: environment)
    )
    assert module._identity_matches(identity, app) is owned


@pytest.mark.parametrize("failure", [None, "exited", "birth", "group", "cwd", "no_handle", "token"])
def test_live_child_handle_tracks_exec_without_adopting_a_reused_or_unconfined_process(
    setup_runtime, tmp_path, monkeypatch, failure
):
    runtime, _, _, _ = setup_runtime
    app = app_record(tmp_path)
    app["cwd"] = str(tmp_path / "workspace")
    original = dict(app["identities"][0])
    actual = {
        **original,
        "process_command": ["node", "server.ts"],
        "cwd": str(tmp_path / "workspace/server"),
    }
    if failure == "birth":
        actual["create_time"] += 1
    elif failure == "group":
        actual["pgid"] += 1
    elif failure == "cwd":
        actual["cwd"] = str(tmp_path / "outside")
    if failure != "no_handle":
        runtime._processes["run-1"] = SimpleNamespace(
            pid=original["pid"], poll=lambda: 0 if failure == "exited" else None
        )
    monkeypatch.setattr(module, "_process_identity", lambda pid: actual)
    environment = {"HARDCASE_OWNER_TOKEN": "other"} if failure == "token" else {}
    monkeypatch.setattr(
        module.psutil, "Process", lambda pid: SimpleNamespace(environ=lambda: environment)
    )
    assert runtime._refresh_live_owner("run-1", app) is (failure is None)
    assert app["identities"][0] == (actual if failure is None else original)


@pytest.mark.parametrize("field,value", [("create_time", 999.0), ("cwd", "/other"), ("pgid", 888)])
def test_owner_token_never_overrides_process_birth_cwd_or_group(
    tmp_path, monkeypatch, field, value
):
    app = app_record(tmp_path)
    identity = app["identities"][0]
    actual = {**identity, field: value, "process_command": [".venv/bin/python", "app.py"]}
    monkeypatch.setattr(module, "_process_identity", lambda pid: actual)
    monkeypatch.setattr(
        module.psutil,
        "Process",
        lambda pid: SimpleNamespace(environ=lambda: {"HARDCASE_OWNER_TOKEN": "owned"}),
    )

    assert not module._identity_matches(identity, app)


def test_recovery_reuses_process_instead_of_launching_duplicate(
    setup_runtime, tmp_path, monkeypatch
):
    runtime, store, _, _ = setup_runtime
    app = app_record(tmp_path)
    store.data["app"] = app
    monkeypatch.setattr(module, "_owned_members", lambda state: state.get("identities", []))
    ready = Mock(side_effect=lambda run_id, state: state)
    monkeypatch.setattr(runtime, "_wait_ready", ready)
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    assert runtime.start("run-1")["pid"] == app["pid"]
    ready.assert_called_once()
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "filename,kind,workspace_state",
    [
        ("saved page.html", "page", "present"),
        ("pelican.svg", "image", "missing"),
        ("saved page.html", "page", "symlink"),
    ],
)
def test_legacy_static_start_does_not_spawn_recover_or_rewrite_history(
    setup_runtime, tmp_path, monkeypatch, filename, kind, workspace_state
):
    runtime, store, _, loader = setup_runtime
    loader.return_value = None
    store.data.update(status="completed", app={"status": "failed", "error": "No launch"})
    store.data["artifacts"] = [{"path": f"workspace/{filename}", "url": "https://wrong.invalid"}]
    store.archive(f"workspace/{filename}")
    if workspace_state != "present":
        (tmp_path / "workspace").rmdir()
        if workspace_state == "symlink":
            (tmp_path / "workspace").symlink_to(tmp_path.parent, target_is_directory=True)
    before = store.run("run-1")
    spawn, recover, update = Mock(), Mock(), Mock(wraps=store.update_run)
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(runtime, "_recover", recover)
    monkeypatch.setattr(store, "update_run", update)

    result = runtime.start("run-1")

    assert result["status"] == "static"
    assert result["kind"] == kind
    assert result["url"] == (
        f"http://127.0.0.1:8421/artifacts/run-1/workspace/{filename.replace(' ', '%20')}"
    )
    assert store.run("run-1") == before
    spawn.assert_not_called()
    recover.assert_not_called()
    update.assert_not_called()


@pytest.mark.parametrize("status", ["queued", "running"])
def test_active_runs_cannot_start_or_capture_any_output(setup_runtime, monkeypatch, status):
    runtime, store, _, loader = setup_runtime
    store.data["status"] = status
    before = store.run("run-1")
    spawn, capture, update = Mock(), Mock(), Mock(wraps=store.update_run)
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(runtime, "_capture_page", capture)
    monkeypatch.setattr(store, "update_run", update)

    assert runtime.start("run-1")["status"] == "pending"
    with pytest.raises(ValueError, match="wait for completion"):
        runtime.capture("run-1")

    assert store.run("run-1") == before
    assert not (store.root / "evidence").exists()
    loader.assert_not_called()
    spawn.assert_not_called()
    capture.assert_not_called()
    update.assert_not_called()


@pytest.mark.parametrize("manifest_state", ["absent", "invalid", "explicit_web"])
def test_capture_uses_same_literal_saved_target_without_starting_app(
    setup_runtime, monkeypatch, manifest_state
):
    runtime, store, _, loader = setup_runtime
    if manifest_state == "absent":
        loader.return_value = None
    elif manifest_state == "invalid":
        loader.side_effect = ValueError("command must be an argv array")
    store.data.update(status="completed", app={"status": "failed", "error": "Old failure"})
    store.data["case_snapshot"]["artifact_patterns"] = ["report.html", "**/*.html"]
    store.data["artifacts"] = [
        {"path": "workspace/index.html"},
        {"path": "workspace/report.html", "url": "https://wrong.invalid"},
    ]
    for item in store.data["artifacts"]:
        store.archive(item["path"])
    before = store.run("run-1")
    spawn, start = Mock(), Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(runtime, "start", start)

    def capture_page(url, target):
        assert url == "http://127.0.0.1:8421/artifacts/run-1/workspace/report.html"
        target.write_bytes(b"isolated capture fixture")
        return {"status": "passed", "title": "Saved report"}

    monkeypatch.setattr(runtime, "_capture_page", capture_page)
    result = runtime.capture("run-1")
    check = result["validation"]["browser_checks"][-1]
    assert check["status"] == "passed"
    assert check["source"] == "artifact"
    assert len(result["evidence"]) == 1
    if manifest_state == "invalid":
        assert "command must be an argv array" in " ".join(check["warnings"])
    assert {k: v for k, v in result.items() if k not in {"validation", "evidence"}} == {
        k: v for k, v in before.items() if k not in {"validation", "evidence"}
    }
    spawn.assert_not_called()
    start.assert_not_called()


def test_inferred_vite_requires_explicit_start_and_uses_fixed_loopback_command(
    setup_runtime, tmp_path, monkeypatch
):
    runtime, _store, _, loader = setup_runtime
    loader.return_value = None
    workspace = tmp_path / "workspace"
    (workspace / "package.json").write_text(
        json.dumps({"devDependencies": {"vite": "^7"}, "scripts": {"dev": "vite"}})
    )
    (workspace / "index.html").write_text('<script type="module" src="/src/main.tsx"></script>')
    for name, content in {
        "node_modules/.bin/vite": "#!/bin/sh\nexit 0\n",
        "node_modules/vite/package.json": '{"name":"vite"}',
        "node_modules/vite/bin/vite.js": "// Never execute this fixture.\n",
    }.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (workspace / "node_modules/.bin/vite").chmod(0o755)
    monkeypatch.setattr(
        outputs.shutil, "which", lambda name: "/tools/pnpm" if name == "pnpm" else None
    )
    record = app_record(tmp_path)
    spawn = Mock(return_value=Mock(pid=record["pid"]))
    capture = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(runtime, "_capture_page", capture)
    monkeypatch.setattr(module, "_free_port", Mock(return_value=43871))
    monkeypatch.setattr(module, "_process_identity", Mock(return_value=record["identities"][0]))
    monkeypatch.setattr(
        runtime,
        "_wait_ready",
        lambda run_id, app: runtime._save_app(run_id, {**app, "status": "running"}),
    )

    result = runtime.capture("run-1")
    check = result["validation"]["browser_checks"][-1]
    assert check["status"] == "failed"
    assert "Start app explicitly" in check["error"]
    assert result["app"] is None
    assert result["evidence"] == []
    spawn.assert_not_called()
    capture.assert_not_called()

    app = runtime.start("run-1")
    assert app["status"] == "running"
    assert app["source"] == "inferred_vite"
    assert spawn.call_args.args[0] == [
        "pnpm",
        "exec",
        "vite",
        "--host",
        "127.0.0.1",
        "--port",
        "43871",
        "--strictPort",
    ]
    assert spawn.call_args.kwargs["cwd"] == str(workspace)
    assert spawn.call_args.kwargs["shell"] is False
    assert spawn.call_args.kwargs["start_new_session"] is True


@pytest.mark.parametrize("install_exit", [0, 1])
def test_start_reinstalls_dependencies_removed_by_episode_cleanup(
    setup_runtime, tmp_path, monkeypatch, install_exit
):
    runtime, store, _, _ = setup_runtime
    workspace = tmp_path / "workspace"
    (workspace / "package.json").write_text("{}")
    (workspace / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    store.data["workspace_cleanup"] = {"dependency_dirs": ["node_modules"]}
    record = app_record(tmp_path)
    launched = []

    def spawn(argv, **kwargs):
        launched.append((argv, kwargs))
        if argv[0] == "pnpm":
            if install_exit == 0:
                (workspace / "node_modules").mkdir()
            return Mock(pid=4242, wait=Mock(return_value=install_exit))
        return Mock(pid=record["pid"])

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(module, "_free_port", Mock(return_value=43871))
    monkeypatch.setattr(module, "_process_identity", Mock(return_value=record["identities"][0]))
    monkeypatch.setattr(
        runtime,
        "_wait_ready",
        lambda run_id, app: runtime._save_app(run_id, {**app, "status": "running"}),
    )

    app = runtime.start("run-1")
    install_argv, install_options = launched[0]
    assert install_argv == ["pnpm", "install", "--frozen-lockfile"]
    assert install_options["cwd"] == str(workspace)
    assert install_options["shell"] is False
    assert "Restoring removed dependencies" in (tmp_path / "app.log").read_text()
    if install_exit == 0:
        assert app["status"] == "running"
        assert app["dependency_restore"][0]["exit_code"] == 0
        assert launched[1][0][0] == sys.executable
    else:
        assert app["status"] == "failed"
        assert "Dependency restore failed (exit 1)" in app["error"]
        assert len(launched) == 1


@pytest.mark.parametrize("filename", ["server.py", "index.js"])
def test_arbitrary_source_filename_does_not_become_a_launch(
    setup_runtime, tmp_path, monkeypatch, filename
):
    runtime, _, _, loader = setup_runtime
    loader.return_value = None
    (tmp_path / "workspace" / filename).write_text("// Not a launch contract")
    spawn = Mock()
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    app = runtime.start("run-1")
    assert app["status"] == "failed"
    assert "Provide a valid hardcase-app.json" in app["error"]
    spawn.assert_not_called()


def test_capture_archives_screenshot_and_does_not_change_semantic_quality(
    setup_runtime, monkeypatch
):
    runtime, store, _, _ = setup_runtime
    store.data["artifacts"] = [
        {
            "path": "external/hash/my app.html",
            "mime": "text/html",
            "url": "https://untrusted.invalid",
        }
    ]
    store.archive("external/hash/my app.html")
    content = b"test screenshot bytes"

    def capture_page(url, target):
        assert url == "http://127.0.0.1:8421/artifacts/run-1/external/hash/my%20app.html"
        target.write_bytes(content)
        return {
            "status": "passed",
            "http_status": 200,
            "title": "Generated app",
            "images": {"total": 0},
        }

    monkeypatch.setattr(runtime, "_capture_page", capture_page)
    result = runtime.capture("run-1")
    evidence = result["evidence"][0]
    check = result["validation"]["browser_checks"][0]
    assert result["validation"]["semantic_quality"] == "not_assessed"
    assert check["scope"] == "browser_health_only"
    assert check["evidence_id"] == evidence["id"]
    assert evidence["sha256"] == hashlib.sha256(content).hexdigest()
    assert evidence["size"] == len(content)
    assert evidence["url"].startswith("http://127.0.0.1:8421/evidence/run-1/")
    assert evidence["mime"] == "image/png"


def test_capture_unavailability_is_recorded_not_silently_passed(setup_runtime, monkeypatch):
    runtime, store, _, _ = setup_runtime
    store.data["artifacts"] = [{"path": "workspace/pelican.svg", "kind": "image"}]
    store.archive("workspace/pelican.svg", '<svg xmlns="http://www.w3.org/2000/svg"/>')
    monkeypatch.setattr(
        runtime,
        "_capture_page",
        Mock(side_effect=ModuleNotFoundError("No module named 'playwright'")),
    )
    result = runtime.capture("run-1")
    check = result["validation"]["browser_checks"][0]
    assert check["status"] == "unavailable"
    assert "No module named 'playwright'" in check["error"]
    assert result["evidence"] == []
    assert result["validation"]["semantic_quality"] == "not_assessed"


@pytest.mark.parametrize(
    "seconds", [True, False, -1, 0.5, 30.1, float("nan"), float("inf"), "2", 10**1000]
)
def test_invalid_video_duration_does_not_capture_or_change_run(setup_runtime, monkeypatch, seconds):
    runtime, store, _, _ = setup_runtime
    before = store.run("run-1")
    capture = Mock()
    monkeypatch.setattr(runtime, "_capture_page", capture)
    with pytest.raises(ValueError, match="video_seconds"):
        runtime.capture("run-1", video_seconds=seconds)
    capture.assert_not_called()
    assert store.run("run-1") == before


@pytest.mark.parametrize("override,expected", [(None, 5.0), (0, 0), (1, 1), (1.5, 1.5), (30, 30)])
def test_capture_video_default_override_and_poster_metadata(
    setup_runtime, monkeypatch, override, expected
):
    runtime, store, _, _ = setup_runtime
    store.data["case_snapshot"]["capture"] = {"video_seconds": 5}
    store.data["artifacts"] = [{"path": "workspace/app.html", "mime": "text/html"}]
    store.archive("workspace/app.html")
    store.data["evidence"] = [{"id": "old-evidence"}]
    clip = b"finalized WebM bytes supplied by the browser test double"

    def capture_page(url, target, **options):
        target.write_bytes(b"still")
        # Simulate an independent metadata addition while capture is in flight.
        store.data["validation"]["independent_note"] = "preserve this"
        if not expected:
            assert options == {}
            return {"status": "passed"}
        assert options["video_seconds"] == expected
        options["video_target"].write_bytes(clip)
        return {
            "status": "passed",
            "video": {
                "status": "passed",
                "requested_seconds": expected,
                "duration_seconds": expected + 0.04,
                "sha256": hashlib.sha256(clip).hexdigest(),
                "size": len(clip),
                "width": 1440,
                "height": 1000,
            },
        }

    monkeypatch.setattr(runtime, "_capture_page", capture_page)
    result = runtime.capture("run-1", video_seconds=override)
    assert result["evidence"][0] == {"id": "old-evidence"}
    assert result["validation"]["semantic_quality"] == "not_assessed"
    assert result["validation"]["independent_note"] == "preserve this"
    check = result["validation"]["browser_checks"][-1]
    still = result["evidence"][1]
    if expected:
        video = result["evidence"][2]
        assert video["kind"] == "video" and video["mime"] == "video/webm"
        assert video["id"] != still["id"] and video["poster_id"] == still["id"]
        assert video["duration_seconds"] == expected + 0.04
        assert video["sha256"] == hashlib.sha256(clip).hexdigest()
        assert video["size"] == len(clip)
        assert check["video_evidence_id"] == video["id"]
        assert video["url"].endswith(video["path"].removeprefix("evidence/"))
    else:
        assert len(result["evidence"]) == 2
        assert "video" not in check and "video_evidence_id" not in check


@pytest.mark.parametrize("failure", ["recording", "changed_file"])
def test_video_failure_retains_valid_still_without_video_claim(setup_runtime, monkeypatch, failure):
    runtime, store, _, _ = setup_runtime
    store.data["artifacts"] = [{"path": "workspace/app.html", "mime": "text/html"}]
    store.archive("workspace/app.html")

    def capture_page(url, target, **options):
        target.write_bytes(b"valid still")
        video = {"status": "failed", "error": "encoder failed"}
        if failure == "changed_file":
            options["video_target"].write_bytes(b"changed after finalization")
            video = {"status": "passed", "sha256": "wrong", "size": 0}
        return {"status": "passed", "video": video}

    monkeypatch.setattr(runtime, "_capture_page", capture_page)
    result = runtime.capture("run-1", video_seconds=2)
    assert len(result["evidence"]) == 1
    check = result["validation"]["browser_checks"][-1]
    assert check["status"] == "partial" and check["video"]["status"] == "failed"
    assert check["video"]["error"]
    assert "video_evidence_id" not in check
    assert result["evidence"][0]["sha256"] == hashlib.sha256(b"valid still").hexdigest()


@pytest.mark.parametrize("failure", ["start", "wait", "stop", "probe"])
def test_video_failure_finalizes_and_removes_only_its_own_file(tmp_path, monkeypatch, failure):
    target = tmp_path / "video.webm"
    page = Mock()

    def start(**kwargs):
        target.write_bytes(b"unfinished")
        if failure == "start":
            raise RuntimeError("start failed")

    page.screencast.start.side_effect = start
    if failure == "wait":
        page.wait_for_timeout.side_effect = RuntimeError("page closed")
    if failure == "stop":
        page.screencast.stop.side_effect = RuntimeError("encoder failed")
    verify = Mock(side_effect=ValueError("bad recording"))
    monkeypatch.setattr(media, "_finalize_window", verify)
    result = media.record_page_video(page, target, 2)
    page.screencast.stop.assert_called_once()
    if failure == "probe":
        verify.assert_called_once_with(target, 2)
    else:
        verify.assert_not_called()
    assert result["status"] == "failed" and result["cleanup_complete"]
    assert not target.exists()
    target.write_bytes(b"preexisting")
    page.reset_mock()
    assert media.record_page_video(page, target, 2)["status"] == "failed"
    assert target.read_bytes() == b"preexisting"
    page.screencast.start.assert_not_called()


@pytest.mark.parametrize("seconds", [0, True, float("nan"), 31])
def test_recorder_rejects_invalid_window_before_starting(tmp_path, seconds):
    page = Mock()
    with pytest.raises(ValueError, match="video_seconds"):
        media.record_page_video(page, tmp_path / "clip.webm", seconds)
    page.screencast.start.assert_not_called()


@pytest.mark.parametrize("moving", [False, True])
def test_frame_observations_are_bounded_without_requiring_synthetic_motion(
    tmp_path, monkeypatch, moving
):
    target = tmp_path / "clip.webm"
    page = Mock()

    page.screencast.stop.side_effect = lambda: target.write_bytes(b"finalized")
    monkeypatch.setattr(
        media, "_finalize_window", lambda path, seconds: {"duration_seconds": seconds}
    )
    monkeypatch.setattr(media.shutil, "which", lambda name: "/test/ffmpeg")
    monkeypatch.setattr(media, "MAX_FRAME_SAMPLES", 4)

    def decode(command, data, *, timeout):
        page.screencast.stop.assert_called_once()
        assert data == b"finalized" and timeout == media.FRAME_DECODE_TIMEOUT_SECONDS
        assert "framehash" in command and "sha256" in command
        hashes = [
            hashlib.sha256(b"other" if moving and i % 2 else b"actual").hexdigest()
            for i in range(20)
        ]
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "#tb 0: 1/10\n"
                + "\n".join(f"0,{i},{i},1,3,{digest}" for i, digest in enumerate(hashes))
            ).encode(),
            stderr=b"",
        )

    monkeypatch.setattr(media, "_run_media", decode)
    result = media.record_page_video(page, target, 2)
    assert result["status"] == "passed"
    page.screencast.start.assert_called_once_with(path=str(target), size=media.VIDEO_SIZE)
    assert result["frame_observation_source"] == "post_finalize_decode_2fps_scaled_rgb_sha256"
    assert result["sampled_frames"] == media.MAX_FRAME_SAMPLES
    assert result["decoded_frame_count"] == 20 and result["decoded_end_seconds"] == 2
    assert result["distinct_sampled_frames"] == (2 if moving else 1)
    assert result["frame_sampling_truncated"]
    page.wait_for_timeout.assert_called_once_with(2000)


@pytest.mark.parametrize("duration", ["0", "nan", "50"])
def test_video_probe_rejects_incomplete_or_unbounded_duration(tmp_path, monkeypatch, duration):
    target = tmp_path / "clip.webm"
    target.write_bytes(b"\x1a\x45\xdf\xa3test")
    information = {
        "streams": [{"codec_type": "video", "codec_name": "vp8", "width": 1440, "height": 1000}],
        "format": {"format_name": "matroska,webm", "duration": duration},
    }
    monkeypatch.setattr(media.shutil, "which", lambda name: "/test/ffprobe")
    observed = []

    def probe_result(command, **options):
        assert "input" not in options and options["stdin"].seekable()
        observed.append(options["stdin"].read())
        assert options["timeout"] == 10
        return SimpleNamespace(returncode=0, stdout=json.dumps(information).encode(), stderr=b"")

    probe = Mock(side_effect=probe_result)
    monkeypatch.setattr(media.subprocess, "run", probe)
    with pytest.raises(ValueError, match="incomplete duration"):
        media.inspect_webm(target, 2)
    assert observed == [target.read_bytes()]
    assert probe.call_args.kwargs["stdin"].closed
    assert "pipe:0" in probe.call_args.args[0] and str(target) not in probe.call_args.args[0]


def test_video_size_limit_is_checked_before_spawning_probe(tmp_path, monkeypatch):
    target = tmp_path / "too-large.webm"
    target.write_bytes(b"\x1a\x45\xdf\xa3" + b"x" * 20)
    monkeypatch.setattr(media, "MAX_VIDEO_BYTES", 16)
    probe = Mock()
    monkeypatch.setattr(media.subprocess, "run", probe)
    with pytest.raises(ValueError, match="size limit"):
        media.inspect_webm(target, 2)
    probe.assert_not_called()


def test_native_excess_tail_is_stream_copied_without_padding(tmp_path, monkeypatch):
    target = tmp_path / "clip.webm"
    original, trimmed = b"original native video", b"original packets within window"
    target.write_bytes(original)

    def metadata(data, duration):
        return {
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "duration_seconds": duration,
            "codec": "vp8",
            "width": 1440,
            "height": 1000,
        }

    native, final = metadata(original, 24.8), metadata(trimmed, 20)
    monkeypatch.setattr(media, "_probe_webm", lambda path: native if path == target else final)
    monkeypatch.setattr(media.shutil, "which", lambda name: "/test/ffmpeg")

    def trim(command, data, *, timeout):
        assert data == original and timeout == 15
        assert command[command.index("-c:v") + 1] == "copy"
        assert command[command.index("-t") + 1] == "20.000000"
        assert command[command.index("-fs") + 1] == str(media.MAX_VIDEO_BYTES)
        assert "-vf" not in command
        from pathlib import Path

        Path(command[-1]).write_bytes(trimmed)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(media, "_run_media", trim)
    result = media._finalize_window(target, 20)
    assert result["native_recording"] == native
    assert result["sha256"] == final["sha256"] and result["duration_seconds"] == 20
    assert result["trimmed_tail_seconds"] == pytest.approx(4.8)
    assert result["synthetic_frames_added"] is False
    assert target.read_bytes() == trimmed
    assert not list(tmp_path.glob(".capture-window-*"))


@pytest.mark.parametrize("truncated", [False, True])
def test_real_decoded_coverage_rejects_truncated_webm(tmp_path, truncated):
    executable = media.shutil.which("ffmpeg")
    if not executable or not media.shutil.which("ffprobe"):
        pytest.skip("Local ffmpeg/ffprobe are required for the real corruption regression")
    original = tmp_path / "original.webm"
    subprocess.run(
        [
            executable,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=96x64:r=10",
            "-t",
            "3",
            "-c:v",
            "libvpx",
            "-deadline",
            "realtime",
            "-an",
            str(original),
        ],
        capture_output=True,
        timeout=10,
        check=True,
    )
    data = original.read_bytes()
    delivered = data[: len(data) // 2] if truncated else data
    target = tmp_path / "capture.webm"
    page = Mock()
    page.screencast.stop.side_effect = lambda: target.write_bytes(delivered)
    result = media.record_page_video(page, target, 3)
    page.screencast.stop.assert_called_once()
    if truncated:
        assert result["status"] == "failed", result
        assert result["cleanup_complete"] and not target.exists()
        assert "premature" in result["error"] or "decoded coverage" in result["error"]
    else:
        assert result["status"] == "passed", result
        assert result["duration_seconds"] == 3
        assert result["decoded_frame_count"] == 30
        assert result["decoded_end_seconds"] == 3
        assert target.read_bytes() == data


@pytest.mark.parametrize("failure", ["warning", "short", "one_frame_short", "gap"])
def test_decoder_rejects_zero_exit_warnings_or_incomplete_timeline(tmp_path, monkeypatch, failure):
    target = tmp_path / "clip.webm"
    target.write_bytes(b"fixture")
    positions = list(range(20))
    if failure == "short":
        positions = positions[:10]
    elif failure == "one_frame_short":
        positions = positions[:-1]
    elif failure == "gap":
        positions = positions[:5] + positions[10:]
    digest = hashlib.sha256(b"frame").hexdigest()
    output = "#tb 0: 1/10\n" + "\n".join(f"0,{i},{i},1,3,{digest}" for i in positions)
    monkeypatch.setattr(media.shutil, "which", lambda name: "/test/ffmpeg")
    monkeypatch.setattr(
        media,
        "_run_media",
        Mock(
            return_value=SimpleNamespace(
                returncode=0,
                stdout=output.encode(),
                stderr=b"File ended prematurely\n" if failure == "warning" else b"",
            )
        ),
    )
    with pytest.raises(ValueError, match=r"prematurely|decoded coverage"):
        media._sample_video_frames(target, 2)


@pytest.mark.parametrize("failure", ["short", "trim_timeout", "decode"])
def test_window_or_decode_failure_does_not_publish_or_leave_owned_files(
    tmp_path, monkeypatch, failure
):
    target = tmp_path / "clip.webm"
    original = b"native video"
    page = Mock()
    page.screencast.stop.side_effect = lambda: target.write_bytes(original)
    native = {
        "size": len(original),
        "sha256": hashlib.sha256(original).hexdigest(),
        "duration_seconds": 1 if failure == "short" else 3 if failure == "trim_timeout" else 2,
        "codec": "vp8",
        "width": 1440,
        "height": 1000,
    }
    monkeypatch.setattr(media, "_probe_webm", lambda path: native)
    monkeypatch.setattr(media.shutil, "which", lambda name: "/test/ffmpeg")
    external = Mock(side_effect=subprocess.TimeoutExpired("ffmpeg", 15))
    monkeypatch.setattr(media, "_run_media", external)
    result = media.record_page_video(page, target, 2)
    assert result["status"] == "failed" and result["cleanup_complete"]
    assert not target.exists() and not list(tmp_path.glob(".capture-window-*"))
    if failure == "short":
        assert "too short" in result["error"] and "not padded" in result["error"]
        external.assert_not_called()
    else:
        assert "TimeoutExpired" in result["error"] or "timed out" in result["error"]
        external.assert_called_once()


def test_bad_snapshot_video_duration_is_rejected_before_capture(setup_runtime, monkeypatch):
    runtime, store, _, _ = setup_runtime
    store.data["case_snapshot"]["capture"] = {"video_seconds": True}
    capture = Mock()
    monkeypatch.setattr(runtime, "_capture_page", capture)
    with pytest.raises(ValueError, match="video_seconds"):
        runtime.capture("run-1")
    capture.assert_not_called()


def test_capture_rejects_traversal_and_ignores_untrusted_artifact_url(setup_runtime):
    runtime, store, _, _ = setup_runtime
    store.data["artifacts"] = [
        {"path": "../../secret.html", "mime": "text/html"},
        {"path": "/secret.html", "mime": "text/html"},
        {"path": "workspace/pelican.svg", "kind": "image", "url": "http://external.invalid"},
    ]
    store.archive("workspace/pelican.svg", '<svg xmlns="http://www.w3.org/2000/svg"/>')
    assert runtime._capture_target("run-1", store.run("run-1")) == (
        "http://127.0.0.1:8421/artifacts/run-1/workspace/pelican.svg",
        "artifact",
    )


def test_browser_resources_closed_when_navigation_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("HARDCASE_BROWSER_CDP_URL", "http://127.0.0.1:9333")
    page, context, browser, playwright = Mock(), Mock(), Mock(), Mock()
    page.goto.side_effect = RuntimeError("navigation failed")
    context.new_page.return_value = page
    browser.new_context.return_value = context
    playwright.chromium.connect_over_cdp.return_value = browser
    manager = Mock()
    manager.__enter__ = Mock(return_value=playwright)
    manager.__exit__ = Mock(return_value=False)
    api = SimpleNamespace(TimeoutError=TimeoutError, sync_playwright=lambda: manager)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    with pytest.raises(RuntimeError, match="navigation failed"):
        Runtime._capture_page(
            "http://127.0.0.1:8421/artifacts/run-1/app.html", tmp_path / "capture.png"
        )
    page.close.assert_called_once()
    context.close.assert_called_once()
    browser.close.assert_called_once()
    playwright.chromium.connect_over_cdp.assert_called_once_with(
        "http://127.0.0.1:9333", timeout=15_000
    )
    playwright.chromium.launch.assert_not_called()


def test_real_loopback_server_can_be_recovered_and_stopped(setup_runtime):
    runtime, store, _, _ = setup_runtime
    try:
        app = runtime.start("run-1")
        assert app["status"] == "running", app
        assert 200 <= app["http_status"] < 400
        assert app["port"] > 0
        recovered = Runtime(store)
        try:
            assert recovered.start("run-1")["pid"] == app["pid"]
            assert recovered.stop("run-1")["status"] == "stopped"
        finally:
            recovered.shutdown()
    finally:
        runtime.shutdown()


def test_terminal_capture_archives_actual_output_and_stops_process(setup_runtime, monkeypatch):
    pytest.importorskip("pyte")
    runtime, store, manifest, _ = setup_runtime
    manifest.update(
        kind="terminal",
        command=[
            sys.executable,
            "-c",
            "import time; print('\\033[31mActual lamp <script> output\\033[0m', flush=True); time.sleep(30)",
        ],
    )
    # Long enough for the interpreter to start and print on a loaded machine.
    monkeypatch.setattr(module, "TERMINAL_CAPTURE_SECONDS", 2.0)

    def capture_page(url, target):
        assert "/evidence/run-1/" in url
        assert url.endswith(".html")
        target.write_bytes(b"screenshot from test browser")
        return {"status": "passed", "http_status": 200}

    monkeypatch.setattr(runtime, "_capture_page", capture_page)
    try:
        result = runtime.capture("run-1")
        check = result["validation"]["browser_checks"][0]
        assert check["status"] == "passed", check
        assert check["source"] == "terminal"
        assert check["terminal"]["cleanup_complete"] is True
        assert check["terminal"]["interaction_verified"] is False
        transcript = next(item for item in result["evidence"] if item["mime"] == "text/plain")
        content = (store.root / transcript["path"]).read_bytes()
        assert b"\x1b[31mActual lamp <script> output" in content
        assert not module._owned_members(result["app"])
        assert result["validation"]["semantic_quality"] == "not_assessed"
    finally:
        runtime.shutdown()


def test_terminal_html_escapes_program_output_and_constrains_colors():
    char = SimpleNamespace(
        data="<script>alert(1)</script>",
        fg="red; background:url(http://bad)",
        bg="123abc",
        reverse=False,
        bold=True,
        underscore=True,
    )
    screen = SimpleNamespace(lines=1, columns=1, buffer={0: {0: char}})
    html = module._terminal_html(screen)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>" not in html
    assert "http://bad" not in html
    assert "background:#123abc" in html


@pytest.mark.parametrize("kind", ["web", "terminal"])
def test_generated_child_environment_omits_model_credentials(
    setup_runtime, tmp_path, monkeypatch, kind
):
    runtime, store, manifest, _ = setup_runtime
    store.data["profile"] = {"options": {"gateway_api_key_env": "PRIVATE_MODEL_KEY"}}
    manifest["kind"] = kind
    credentials = {
        "HARDCASE_GATEWAY_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "PRIVATE_MODEL_KEY",
        "HF_TOKEN",
    }
    monkeypatch.setattr(
        module.os,
        "environ",
        {
            "PATH": str(tmp_path / "bin"),
            "KEEP_ME": "visible",
            **dict.fromkeys(credentials, "fake-model-credential"),
        },
    )
    record = app_record(tmp_path)
    spawn = Mock(return_value=Mock(pid=record["pid"], poll=Mock(return_value=0)))
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(module, "_process_identity", Mock(return_value=record["identities"][0]))
    if kind == "web":
        monkeypatch.setattr(module, "_free_port", lambda port: 43871)
        monkeypatch.setattr(runtime, "_wait_ready", lambda run_id, app: app)
        runtime.start("run-1")
    else:
        monkeypatch.setattr(module, "TERMINAL_CAPTURE_SECONDS", 0)
        monkeypatch.setattr(module.pty, "openpty", os.pipe)
        monkeypatch.setattr(module.fcntl, "ioctl", lambda *args: None)
        monkeypatch.setattr(runtime, "_terminate", lambda *args: True)
        runtime._capture_terminal("run-1", manifest, tmp_path / "terminal")
    spawn.assert_called_once()
    environment = spawn.call_args.kwargs["env"]
    assert not credentials.intersection(environment)
    assert environment["KEEP_ME"] == "visible"


@pytest.mark.parametrize("address", ["0.0.0.0", "::", "192.0.2.10"])
def test_readiness_rejects_owned_broad_listener_even_after_loopback_match(
    setup_runtime, tmp_path, monkeypatch, address
):
    runtime, _store, _, _ = setup_runtime
    app = app_record(tmp_path)
    connections = [
        SimpleNamespace(
            status=module.psutil.CONN_LISTEN, laddr=SimpleNamespace(ip=ip, port=app["port"])
        )
        for ip in ("127.0.0.1", address)
    ]
    owner = SimpleNamespace(pid=app["pid"], net_connections=lambda **kwargs: connections)
    monkeypatch.setattr(module, "_group_processes", lambda state: [owner])
    monkeypatch.setattr(module, "_owned_members", lambda state: state["identities"])
    monkeypatch.setattr(module, "_remember_members", lambda state: None)
    http = Mock(return_value=200)
    monkeypatch.setattr(module, "_http_status", http)
    monkeypatch.setattr(module, "READY_TIMEOUT", 0.005)
    terminate = Mock(return_value=True)
    monkeypatch.setattr(runtime, "_terminate", terminate)
    (tmp_path / "app.log").write_text("x" * module.MAX_ERROR)
    result = runtime._wait_ready("run-1", app)
    assert result["status"] == "failed"
    assert address in result["error"]
    assert "not loopback" in result["error"]
    assert "127.0.0.1" in result["error"]
    assert result["cleanup_complete"] is True
    assert len(result["error"]) <= module.MAX_ERROR
    terminate.assert_called_once_with("run-1", app)
    http.assert_not_called()


def test_real_wildcard_server_is_rejected_and_stopped(setup_runtime):
    runtime, _store, manifest, _ = setup_runtime
    manifest["command"] = [sys.executable, "-m", "http.server", "{port}", "--bind", "0.0.0.0"]
    try:
        result = runtime.start("run-1")
        assert result["status"] == "failed", result
        assert "0.0.0.0" in result["error"]
        assert "not loopback" in result["error"]
        assert result["cleanup_complete"] is True
        assert not module._owned_members(result)
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("owned", [False, True])
def test_capture_stops_broad_listener_only_when_process_is_owned(
    setup_runtime, tmp_path, monkeypatch, owned
):
    runtime, store, _, _ = setup_runtime
    app = app_record(tmp_path)
    store.data["app"] = app
    monkeypatch.setattr(runtime, "_recover", lambda run_id, state: owned)
    listener = Mock(
        side_effect=module._UnsafeListenerError("Owned app binds 0.0.0.0, which is not loopback")
    )
    monkeypatch.setattr(module, "_owns_listener", listener)
    terminate = Mock(return_value=True)
    monkeypatch.setattr(runtime, "_terminate", terminate)
    browser = Mock()
    monkeypatch.setattr(runtime, "_capture_page", browser)
    result = runtime.capture("run-1")
    assert result["validation"]["browser_checks"][-1]["status"] == "failed"
    browser.assert_not_called()
    if owned:
        assert result["app"]["status"] == "failed"
        assert "0.0.0.0" in result["app"]["error"]
        assert result["app"]["cleanup_complete"] is True
        terminate.assert_called_once()
        assert terminate.call_args.args[1]["pgid"] == app["pgid"]
    else:
        listener.assert_not_called()
        terminate.assert_not_called()


@pytest.mark.parametrize(
    "address,expected", [("127.0.0.1", True), ("::ffff:127.0.0.1", True), ("::1", False)]
)
def test_loopback_listener_must_own_actual_ipv4_capture_endpoint(
    tmp_path, monkeypatch, address, expected
):
    app = app_record(tmp_path)
    connection = SimpleNamespace(
        status=module.psutil.CONN_LISTEN,
        laddr=SimpleNamespace(ip=address, port=app["port"]),
    )
    owner = SimpleNamespace(pid=app["pid"], net_connections=lambda **kwargs: [connection])
    monkeypatch.setattr(module, "_group_processes", lambda state: [owner])
    assert module._owns_listener(app) is expected


@pytest.mark.parametrize(
    "secondary_address,expected_status",
    [("0.0.0.0", "failed"), ("::", "failed"), ("127.0.0.1", "running"), ("::1", "running")],
)
def test_readiness_checks_secondary_ports_in_owned_process_group(
    setup_runtime, tmp_path, monkeypatch, secondary_address, expected_status
):
    runtime, _, _, _ = setup_runtime
    app = app_record(tmp_path)
    secondary_port = app["port"] + 1

    def process(pid, address, port):
        connection = SimpleNamespace(
            status=module.psutil.CONN_LISTEN,
            laddr=SimpleNamespace(ip=address, port=port),
        )
        return SimpleNamespace(pid=pid, net_connections=lambda **kwargs: [connection])

    primary = process(app["pid"], "127.0.0.1", app["port"])
    secondary = process(app["pid"] + 1, secondary_address, secondary_port)
    monkeypatch.setattr(module, "_group_processes", lambda state: [primary, secondary])
    monkeypatch.setattr(module, "_owned_members", lambda state: state["identities"])
    monkeypatch.setattr(module, "_remember_members", lambda state: None)
    http = Mock(return_value=200)
    monkeypatch.setattr(module, "_http_status", http)
    terminate = Mock(return_value=True)
    monkeypatch.setattr(runtime, "_terminate", terminate)
    result = runtime._wait_ready("run-1", app)
    assert result["status"] == expected_status
    if expected_status == "failed":
        assert str(secondary.pid) in result["error"]
        assert str(secondary_port) in result["error"]
        assert secondary_address in result["error"]
        assert "not loopback" in result["error"]
        assert result["cleanup_complete"] is True
        terminate.assert_called_once_with("run-1", app)
        http.assert_not_called()
    else:
        terminate.assert_not_called()
        http.assert_called_once()


def test_loopback_secondary_port_cannot_replace_primary_port_ownership(tmp_path, monkeypatch):
    app = app_record(tmp_path)
    connection = SimpleNamespace(
        status=module.psutil.CONN_LISTEN,
        laddr=SimpleNamespace(ip="127.0.0.1", port=app["port"] + 1),
    )
    owner = SimpleNamespace(pid=app["pid"], net_connections=lambda **kwargs: [connection])
    monkeypatch.setattr(module, "_group_processes", lambda state: [owner])
    assert module._owns_listener(app) is False


class ScrollPage:
    def __init__(self, monkeypatch, *, height=3500, y=450, grow=0, stalled=False):
        self.clock = 0.0
        self.height, self.x, self.y = height, 7, y
        self.grow, self.stalled = grow, stalled
        self.wheels = []
        self.positions = []
        self.mouse = SimpleNamespace(wheel=self.wheel)
        monkeypatch.setattr(module.time, "monotonic", lambda: self.clock)

    def evaluate(self, expression, arg=None):
        if arg is not None:
            self.x, self.y = arg["x"], arg["y"]
            self.positions.append((self.x, self.y))
            return None
        return {
            "x": self.x,
            "y": self.y,
            "viewport_height": 1000,
            "document_height": self.height,
        }

    def wheel(self, dx, dy):
        self.wheels.append((dx, dy))
        if not self.stalled:
            self.y = min(self.height - 1000, self.y + dy)
            self.height += self.grow

    def wait_for_timeout(self, milliseconds):
        self.clock += milliseconds / 1000

    def wait_for_function(self, expression, *, arg, timeout):
        assert abs(self.x - arg["x"]) <= 1
        assert abs(self.y - arg["y"]) <= 1


def test_natural_scroll_traverses_in_viewport_steps_and_restores_position(monkeypatch):
    page = ScrollPage(monkeypatch)
    result = module._natural_scroll(page)
    assert page.wheels == [(0, 750), (0, 750), (0, 750), (0, 250)]
    assert page.positions[0] == (7, 0)
    assert page.positions[-1] == (7, 450)
    assert result["steps"] == 4
    assert result["max_scroll_y"] == 2500
    assert result["reached_bottom"] is True
    assert result["stop_reason"] == "bottom"
    assert result["restored"] is True
    assert result["final_position"] == {"x": 7, "y": 450}


def test_natural_scroll_reserves_restoration_time_within_budget(monkeypatch):
    page = ScrollPage(monkeypatch, height=100000)
    monkeypatch.setattr(module, "SCROLL_BUDGET_SECONDS", 2.0)
    result = module._natural_scroll(page)
    assert result["stop_reason"] == "time_budget"
    assert result["restored"] is True
    assert result["duration_seconds"] <= 2.0
    assert len(page.wheels) < 3


def test_natural_scroll_has_finite_steps_for_growing_pages(monkeypatch):
    page = ScrollPage(monkeypatch, height=3500, grow=3000)
    monkeypatch.setattr(module, "SCROLL_MAX_STEPS", 3)
    result = module._natural_scroll(page)
    assert result["steps"] == 3
    assert result["stop_reason"] == "step_limit"
    assert result["reached_bottom"] is False
    assert result["restored"] is True


def test_natural_scroll_respects_existing_document_height_cap(monkeypatch):
    page = ScrollPage(monkeypatch, height=100000, y=0)
    result = module._natural_scroll(page)
    assert result["max_scroll_y"] == module.MAX_PAGE_HEIGHT - 1000
    assert result["stop_reason"] == "height_cap"
    assert result["reached_bottom"] is False
    assert result["restored"] is True
    assert result["duration_seconds"] <= module.SCROLL_BUDGET_SECONDS


def test_natural_scroll_stops_when_document_does_not_move(monkeypatch):
    page = ScrollPage(monkeypatch, stalled=True)
    result = module._natural_scroll(page)
    assert result["steps"] == 1
    assert result["stop_reason"] == "stalled"
    assert result["restored"] is True


def test_natural_scroll_restores_position_after_wheel_failure(monkeypatch):
    page = ScrollPage(monkeypatch)
    page.mouse.wheel = Mock(side_effect=RuntimeError("wheel failed"))
    result = module._natural_scroll(page)
    assert result["stop_reason"] == "error"
    assert "wheel failed" in result["error"]
    assert result["restored"] is True
    assert page.positions[-1] == (7, 450)


@pytest.mark.skipif(
    os.environ.get("HARDCASE_BROWSER_SMOKE") != "1",
    reason="Set HARDCASE_BROWSER_SMOKE=1 to run the isolated local Chromium check",
)
def test_actual_browser_scroll_reveals_only_observer_connected_sections(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from playwright.sync_api import Page

    document = b"""<!doctype html><title>Local scroll capture QA</title>
    <style>
    body { margin: 0; }
    section { height: 900px; opacity: 0; transition: opacity .6s; background: #ddeeff; }
    section.seen { opacity: 1; }
    </style>
    <section>First observed section</section><section>Second observed section</section>
    <section>Third observed section</section>
    <script>
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.isIntersecting) entry.target.classList.add('seen');
      }
    }, {threshold: .2});
    document.querySelectorAll('section').forEach(section => observer.observe(section));
    const late = document.createElement('section');
    late.id = 'unobserved'; late.textContent = 'Dynamically inserted, never observed';
    document.body.append(late);
    </script>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, *args):
            pass

    observations = []
    original_screenshot = Page.screenshot

    def observe_screenshot(page, *args, **kwargs):
        observations.append(
            page.evaluate("""() => ({
            y: window.scrollY,
            observed: [...document.querySelectorAll('section:not(#unobserved)')]
                .map(element => Number(getComputedStyle(element).opacity)),
            unobserved: Number(getComputedStyle(document.querySelector('#unobserved')).opacity)
        })""")
        )
        return original_screenshot(page, *args, **kwargs)

    monkeypatch.setattr(Page, "screenshot", observe_screenshot)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = Runtime._capture_page(
            f"http://127.0.0.1:{server.server_port}/",
            tmp_path / "natural-scroll.png",
        )
        assert result["status"] == "passed", result
        assert result["scroll"]["reached_bottom"] is True
        assert result["scroll"]["restored"] is True
        assert 0 < result["scroll"]["steps"] <= module.SCROLL_MAX_STEPS
        assert result["scroll"]["duration_seconds"] <= module.SCROLL_BUDGET_SECONDS
        assert observations == [{"y": 0, "observed": [1, 1, 1], "unobserved": 0}]
        assert result["page_dimensions"]["height"] == 3600
        assert result["screenshot_truncated"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.skipif(
    os.environ.get("HARDCASE_BROWSER_SMOKE") != "1",
    reason="Set HARDCASE_BROWSER_SMOKE=1 to run the isolated local Chromium check",
)
def test_actual_browser_captures_a_standalone_svg_document(tmp_path):
    # Chromium's full-page screenshot hangs on an SVG root, which failed real pelican captures.
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    document = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 600" width="800" height="600">'
        b'<rect width="800" height="600" fill="#9cd"/><circle cx="400" cy="300" r="120"/></svg>'
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = Runtime._capture_page(
            f"http://127.0.0.1:{server.server_port}/pelican.svg", tmp_path / "pelican.png"
        )
        assert result["status"] == "passed", result
        assert (tmp_path / "pelican.png").stat().st_size > 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.skipif(
    os.environ.get("HARDCASE_BROWSER_SMOKE") != "1",
    reason="Set HARDCASE_BROWSER_SMOKE=1 for isolated static/moving video checks",
)
@pytest.mark.parametrize("moving", [False, True])
def test_actual_browser_video_starts_after_still_and_restoration(
    setup_runtime, monkeypatch, moving
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    runtime, store, _, _ = setup_runtime
    document = b"""<!doctype html><title>Local animation fixture</title>
    <style>body{margin:0;height:1800px;background:#203040}
    .box{width:180px;height:180px;background:#f39b58;animation:move .8s linear infinite alternate}
    @keyframes move{to{transform:translateX(600px);background:#68d4dc}}</style>
    <div class="box"></div>"""
    if not moving:
        document = document.replace(b"animation:move .8s linear infinite alternate", b"")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(document)))
            self.end_headers()
            self.wfile.write(document)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(
        runtime,
        "_capture_target",
        lambda *_: (f"http://127.0.0.1:{server.server_port}/", "artifact"),
    )
    observed = []
    original_record = module.record_page_video

    def record_after_still(page, target, seconds):
        stills = list(target.parent.glob("*.png"))
        observed.append({"scroll_y": page.evaluate("scrollY"), "still_pngs": len(stills)})
        assert stills[0].read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        original_wait = page.wait_for_timeout
        if not moving:
            # A read-only screenshot can produce a second identical compositor
            # frame late in an idle interval. Sparse native streams previously
            # gained an unobserved tail from ffmpeg's timestamp estimation.
            def idle_readback(milliseconds):
                original_wait(milliseconds * 0.9)
                page.screenshot()
                original_wait(milliseconds * 0.1)

            page.wait_for_timeout = idle_readback
        try:
            return original_record(page, target, seconds)
        finally:
            page.wait_for_timeout = original_wait

    monkeypatch.setattr(module, "record_page_video", record_after_still)
    try:
        result = runtime.capture("run-1", video_seconds=3)
        check = result["validation"]["browser_checks"][-1]
        assert check["status"] == "passed", check
        assert observed == [{"scroll_y": 0, "still_pngs": 1}]
        still, video = result["evidence"]
        assert video["poster_id"] == still["id"]
        assert check["video_evidence_id"] == video["id"]
        assert check["video"]["sampled_frames"] > 0
        if moving:
            assert check["video"]["distinct_sampled_frames"] > 1
        path = store.root / video["path"]
        assert video["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        decoded = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-f",
                "framemd5",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert decoded.returncode == 0, decoded.stderr
        frame_hashes = [
            line.rsplit(",", 1)[-1].strip()
            for line in decoded.stdout.splitlines()
            if line and not line.startswith("#")
        ]
        assert len(frame_hashes) >= 60
        if moving:
            assert len(set(frame_hashes)) > 1
        assert 2.85 <= video["duration_seconds"] <= 3.15
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_opened_starts_a_web_app_only_on_request_and_stops_only_what_it_started(
    setup_runtime, monkeypatch
):
    runtime, _, _, _ = setup_runtime
    start = Mock(return_value={"status": "running", "port": 4321})
    stop = Mock()
    monkeypatch.setattr(runtime, "start", start)
    monkeypatch.setattr(runtime, "stop", stop)
    monkeypatch.setattr(
        runtime, "_resolve_output", lambda *_: {"kind": "web", "artifact": None, "launch": {}}
    )

    with runtime.opened("run-1", False) as url:
        assert url is None
    start.assert_not_called()

    with runtime.opened("run-1", True) as url:
        assert url == "http://127.0.0.1:4321"
        stop.assert_not_called()
    stop.assert_called_once_with("run-1")

    stop.reset_mock()
    monkeypatch.setattr(runtime, "_recover", lambda *_: True)
    with runtime.opened("run-1", True):
        pass
    stop.assert_not_called()


def test_opened_uses_the_saved_page_without_starting_anything(setup_runtime, monkeypatch):
    runtime, _, _, _ = setup_runtime
    start = Mock()
    monkeypatch.setattr(runtime, "start", start)
    monkeypatch.setattr(
        runtime,
        "_resolve_output",
        lambda *_: {"kind": "page", "artifact": {"path": "workspace/page.html"}, "launch": None},
    )
    with runtime.opened("run-1", True) as url:
        assert url.endswith("/artifacts/run-1/workspace/page.html")
    start.assert_not_called()
