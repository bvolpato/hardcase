import json
import os
import subprocess
import time
import urllib.error
import urllib.request

import psutil
import pytest

from hc import host_tools
from hc.host_tools import HostToolBroker, validate_tools

DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def install(bin_dir, name, body):
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.fixture
def broker(tmp_path, monkeypatch):
    install(
        tmp_path / "bin",
        "render",
        'echo "cwd=$(pwd) args=$* quality=$RENDER_QUALITY cache=$RENDER_CACHE'
        ' leak=${ANTHROPIC_API_KEY:-none}"\n'
        "echo warning >&2\nexit ${RENDER_EXIT:-0}\n",
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-reach-host-tools")
    workspace = tmp_path / "workspace"
    (workspace / "scene").mkdir(parents=True)
    spec = {"name": "render", "env": {"RENDER_CACHE": "{workspace}/cache"}}
    result = HostToolBroker(workspace, [spec], tmp_path / "host-tools.jsonl", max_seconds=30)
    result.start()
    shim = result.write_shims(workspace / ".hardcase-tools")[0]
    yield result, workspace, shim
    result.close()


def call(shim, cwd, *args, env=None):
    environment = {**os.environ, **(env or {})}
    return subprocess.run(
        [str(shim), *args], cwd=cwd, env=environment, capture_output=True, text=True, timeout=30
    )


def test_shim_runs_the_host_tool_and_replays_output_and_exit_code(broker, tmp_path):
    result, workspace, shim = broker
    completed = call(
        shim,
        workspace / "scene",
        "--frames",
        "24",
        env={"RENDER_QUALITY": "high", "RENDER_EXIT": "3"},
    )
    assert completed.returncode == 3
    assert f"cwd={(workspace / 'scene').resolve()}" in completed.stdout
    cache = f"cache={workspace.resolve()}/cache"
    assert f"args=--frames 24 quality=high {cache} leak=none" in completed.stdout
    assert completed.stderr.strip() == "warning"
    record = json.loads((tmp_path / "host-tools.jsonl").read_text().splitlines()[-1])
    assert (record["tool"], record["cwd"], record["exit_code"]) == ("render", "scene", 3)
    assert result.summary()["invocations"] == 1


def test_broker_rejects_outside_cwd_undeclared_tools_and_bad_capability(broker, tmp_path):
    result, workspace, shim = broker
    outside = call(shim, tmp_path)
    assert outside.returncode == 126
    assert "inside this run's workspace" in outside.stderr
    for token, tool, status in ((result.token, "sh", 400), ("wrong", "render", 403)):
        request = urllib.request.Request(
            result.url + "/run",
            data=json.dumps({"tool": tool, "args": [], "cwd": str(workspace)}).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as rejected:
            DIRECT.open(request)
        assert rejected.value.code == status


def test_closing_a_run_kills_a_child_that_outlived_the_tools_shell(tmp_path, monkeypatch):
    # The child ignores SIGTERM, as a child forked after the signal would never see it. The
    # shell exits at once, and the child still holds the output pipe of the invocation.
    install(tmp_path / "bin", "stubborn", "(trap '' TERM; exec sleep 60) &\necho $!\nwait\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    broker = HostToolBroker(workspace, ["stubborn"], tmp_path / "log.jsonl", max_seconds=60)
    broker.start()
    shim = broker.write_shims(workspace / ".hardcase-tools")[0]
    process = subprocess.Popen([str(shim)], cwd=workspace, stdout=subprocess.PIPE, text=True)
    child = int(process.stdout.readline())
    assert psutil.pid_exists(child)
    broker.close()
    assert process.wait(timeout=30) != 0
    deadline = time.monotonic() + 10
    while psutil.pid_exists(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not psutil.pid_exists(child)


def direct(result, workspace, **payload):
    """Call the broker as a process in the sandbox could, without the shim's own checks."""
    request = urllib.request.Request(
        result.url + "/run",
        data=json.dumps({"tool": "render", "args": [], "cwd": str(workspace), **payload}).encode(),
        headers={"Authorization": f"Bearer {result.token}", "Content-Type": "application/json"},
    )
    try:
        with DIRECT.open(request) as response:
            return response.status, ""
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


@pytest.mark.parametrize(
    "name", ["PATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "ANTHROPIC_API_KEY"]
)
def test_broker_forwards_only_the_tools_own_variables(broker, name):
    # The tool runs outside the sandbox, so a forwarded variable is a way out of it.
    result, workspace, _ = broker
    status, message = direct(result, workspace, env={name: "/tmp/planted"})
    assert status == 400
    assert "RENDER_*" in message
    assert not (result.log_path.exists() and result.log_path.read_text())


def test_broker_refuses_more_invocations_than_its_limit(broker):
    result, workspace, _ = broker
    for _ in range(host_tools.MAX_CONCURRENT):
        assert result.slots.acquire(blocking=False)
    try:
        status, message = direct(result, workspace)
        assert status == 429
        assert str(host_tools.MAX_CONCURRENT) in message
    finally:
        for _ in range(host_tools.MAX_CONCURRENT):
            result.slots.release()
    assert direct(result, workspace)[0] == 200


@pytest.mark.parametrize("stop", ["close", "timeout"])
def test_running_invocations_stop_with_the_run_or_its_budget(tmp_path, monkeypatch, stop):
    install(tmp_path / "bin", "slow", "echo started\nsleep 60\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    broker = HostToolBroker(
        workspace, ["slow"], tmp_path / "log.jsonl", max_seconds=60 if stop == "close" else 1
    )
    broker.start()
    shim = broker.write_shims(workspace / ".hardcase-tools")[0]
    process = subprocess.Popen([str(shim)], cwd=workspace, stdout=subprocess.PIPE, text=True)
    if stop == "close":
        # Close while the tool runs. The one-second budget of the other case starts before the
        # tool does, so under load that tool can be stopped before it prints anything.
        assert process.stdout.readline().strip() == "started"
        broker.close()
    assert process.wait(timeout=30) != 0
    if stop == "timeout":
        assert json.loads((tmp_path / "log.jsonl").read_text())["timed_out"] is True
        broker.close()


def test_host_tool_names_are_validated_and_must_exist(tmp_path):
    invalid = (
        [],
        ["../blender"],
        ["blender", {"name": "blender"}],
        "blender",
        [{"name": "blender", "env": {"PATH": "/tmp"}}],
    )
    for value in invalid:
        with pytest.raises(ValueError, match="host_tools"):
            validate_tools(value)
    assert validate_tools(["blender"]) == [{"name": "blender", "env": {}}]
    with pytest.raises(ValueError, match="not found"):
        HostToolBroker(
            tmp_path, ["definitely-not-installed-tool"], tmp_path / "log.jsonl", max_seconds=5
        )
