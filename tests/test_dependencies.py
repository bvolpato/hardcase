import time

import pytest

from hc.dependencies import DependencyError, run_dependency_script, script_path
from hc.store import parse_case


def script(root, name, body, executable=True):
    path = root / "cases" / "dependencies" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    if executable:
        path.chmod(0o755)
    return path


def run(root, case, **options):
    return run_dependency_script(
        root, case, root / "dependencies.log", lock_dir=root / "locks", **options
    )


def test_idempotent_script_runs_on_the_host_and_records_provenance(tmp_path):
    script(
        tmp_path,
        "tool.sh",
        'if [ -f "$HARDCASE_ROOT/installed" ]; then echo present; exit 0; fi\n'
        'echo installing; touch "$HARDCASE_ROOT/installed"\n',
    )
    case = {"id": "3d", "dependency_script": "dependencies/tool.sh"}
    first, second = run(tmp_path, case), run(tmp_path, case)
    assert first["exit_code"] == second["exit_code"] == 0
    assert first["sha256"] == second["sha256"]
    assert first["path"] == "cases/dependencies/tool.sh"
    log = (tmp_path / "dependencies.log").read_text()
    assert "installing" in log
    assert "present" in log
    assert run(tmp_path, {"id": "plain"}) is None


def test_failure_carries_exit_code_and_log_tail(tmp_path):
    script(tmp_path, "broken.sh", "echo 'sudo: not allowed' >&2\nexit 3\n", executable=False)
    with pytest.raises(DependencyError, match="exit 3") as raised:
        run(tmp_path, {"id": "3d", "dependency_script": "dependencies/broken.sh"})
    assert "sudo: not allowed" in str(raised.value)
    assert raised.value.record["exit_code"] == 3


@pytest.mark.parametrize("trigger", ["timeout", "cancel"])
def test_long_script_stops_on_timeout_or_cancellation(tmp_path, trigger):
    script(tmp_path, "slow.sh", "sleep 30\n")
    case = {
        "id": "3d",
        "dependency_script": "dependencies/slow.sh",
        "dependency_timeout_seconds": 1 if trigger == "timeout" else 60,
    }
    started = time.monotonic()
    with pytest.raises(DependencyError, match="timed out" if trigger == "timeout" else "cancelled"):
        run(tmp_path, case, should_cancel=lambda: trigger == "cancel")
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("value", ["/etc/hosts", "../outside.sh", "dependencies/missing.sh"])
def test_script_reference_must_exist_under_cases(tmp_path, value):
    (tmp_path / "cases").mkdir()
    (tmp_path / "outside.sh").write_text("#!/bin/sh\n")
    with pytest.raises(ValueError, match="dependency_script"):
        script_path(tmp_path, value)


def test_frontmatter_rejects_traversal_and_invalid_timeout():
    template = "---\nid: example\ntitle: Example\n{extra}\n---\n\nBuild it.\n"
    parsed = parse_case("example", template.format(extra="dependency_script: dependencies/x.sh"))
    assert parsed["dependency_script"] == "dependencies/x.sh"
    with pytest.raises(ValueError, match="traversal"):
        parse_case("example", template.format(extra="dependency_script: ../../evil.sh"))
    with pytest.raises(ValueError, match="dependency_timeout_seconds"):
        parse_case(
            "example",
            template.format(
                extra="dependency_script: dependencies/x.sh\ndependency_timeout_seconds: 0"
            ),
        )
