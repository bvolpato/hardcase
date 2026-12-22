from unittest.mock import Mock

import pytest

import hardcase
from hc import (
    browser,
    cleanup,
    maintenance,
    portable,
    redaction,
    server,
    service_worker,
)


def arguments(monkeypatch, root, *command):
    monkeypatch.setattr("sys.argv", ["hardcase.py", "--root", str(root), *map(str, command)])


@pytest.mark.parametrize(
    ("run_status", "capture_outcome", "watch_status", "exit_status"),
    [
        ("completed", "captured", 0, 0),
        ("completed", "deferred_for_review", 0, 0),
        ("completed", "capture_failed", 0, 1),
        ("failed", "captured", 0, 1),
        ("running", "capture_failed", 2, 2),
    ],
)
def test_run_capture_watches_the_submitted_ids(
    tmp_path, monkeypatch, run_status, capture_outcome, watch_status, exit_status
):
    submit = Mock(return_value={"runs": [{"id": "new-run"}]})
    capture_client = object()
    watcher = Mock(states={"new-run": run_status}, outcomes={"new-run": capture_outcome})
    watcher.run.return_value = watch_status
    watch = Mock(return_value=watcher)
    monkeypatch.setattr(hardcase, "request", submit)
    monkeypatch.setattr(hardcase.watch_campaign, "Client", lambda _url: capture_client)
    monkeypatch.setattr(hardcase.watch_campaign, "Watcher", watch)
    arguments(
        monkeypatch,
        tmp_path,
        "run",
        "--profile",
        "profile",
        "--case",
        "example",
        "--capture",
        "--defer-case",
        "extra-review",
    )

    assert hardcase.main() == exit_status

    submit.assert_called_once_with(
        hardcase.DEFAULT_URL, "/api/runs", {"case_ids": ["example"], "profile_ids": ["profile"]}
    )
    watch.assert_called_once_with(
        capture_client,
        interval=5,
        start_apps=False,
        run_ids=["new-run"],
        defer_cases={"03-dictate", "15-language-model-lab", "extra-review"},
    )
    watcher.run.assert_called_once_with()


@pytest.mark.parametrize("command", ["serve", "worker"])
def test_services_restore_browser_before_starting_execution(tmp_path, monkeypatch, command):
    order = []
    monkeypatch.delenv("HARDCASE_DATA_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(browser, "ensure_browser", lambda data: order.append(("browser", data)))
    monkeypatch.setattr(server, "serve", lambda *args: order.append(("serve", args[0].data)))
    monkeypatch.setattr(
        service_worker, "run_worker", lambda *args: order.append(("worker", args[0].data))
    )
    arguments(monkeypatch, tmp_path / "project", command)
    assert hardcase.main() == 0
    assert order == [("browser", tmp_path / ".hardcase"), (command, tmp_path / ".hardcase")]


def test_failed_browser_recovery_prevents_starting_worker(tmp_path, monkeypatch):
    def unavailable(data):
        raise RuntimeError("Headless Chrome unavailable")

    monkeypatch.setattr(browser, "ensure_browser", unavailable)
    worker = Mock()
    monkeypatch.setattr(service_worker, "run_worker", worker)
    arguments(monkeypatch, tmp_path, "worker")
    with pytest.raises(RuntimeError, match="Headless Chrome unavailable"):
        hardcase.main()
    worker.assert_not_called()


def test_hydration_uses_selected_project_and_explicit_runtime_directory(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    runtime = tmp_path / "private-state"
    calls = []

    def hydrate(store, source):
        calls.append((store.root, store.data, source))
        return {"imported": 0, "skipped": 0}

    monkeypatch.setattr(portable, "hydrate_results", hydrate)
    arguments(monkeypatch, project, "--data-dir", runtime, "hydrate-results")
    assert hardcase.main() == 0
    assert calls == [(project, runtime, project / "results")]
    assert not runtime.exists()


@pytest.mark.parametrize("explicit_source,dry_run", [(False, False), (True, True)])
def test_organize_uses_selected_bundle_and_preserves_dry_run(
    tmp_path, monkeypatch, explicit_source, dry_run
):
    project = tmp_path / "project"
    project.mkdir()
    runtime = tmp_path / "private-state"
    source = tmp_path / "existing-bundle" if explicit_source else project / "results"
    calls = []

    def organize(store, source, *, dry_run):
        calls.append((store.root, store.data, source, dry_run))
        return {"dry_run": dry_run, "moves": []}

    monkeypatch.setattr(portable, "organize_results", organize)
    command = ["--data-dir", runtime, "organize-results"]
    if explicit_source:
        command.append(source)
    if dry_run:
        command.append("--dry-run")
    arguments(monkeypatch, project, *command)
    assert hardcase.main() == 0
    assert calls == [(project, runtime, source, dry_run)]
    assert not runtime.exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_prune_runs_uses_selected_state_directory_and_dry_run(tmp_path, monkeypatch, dry_run):
    project = tmp_path / "project"
    project.mkdir()
    runtime = tmp_path / "private-state"
    calls = []

    def prune(store, run_ids, *, dry_run):
        calls.append((store.data, run_ids, dry_run))
        return {"dry_run": dry_run, "bytes_freed": 0, "runs": [], "skipped": []}

    monkeypatch.setattr(cleanup, "prune_runs", prune)
    command = ["--data-dir", runtime, "prune-runs", "--run-id", "run-1"]
    if dry_run:
        command.append("--dry-run")
    arguments(monkeypatch, project, *command)
    assert hardcase.main() == 0
    assert calls == [(runtime, ["run-1"], dry_run)]


@pytest.mark.parametrize("dry_run", [False, True])
def test_maintenance_uses_selected_state_and_published_bundle(tmp_path, monkeypatch, dry_run):
    runtime, results = tmp_path / "private-state", tmp_path / "published"
    calls = []

    def maintain(store, *, dry_run, results):
        calls.append((store.data, dry_run, results))
        return {"bytes_freed": 0}

    monkeypatch.setattr(maintenance, "maintain", maintain)
    command = ["--data-dir", runtime, "maintain", "--results", results]
    if dry_run:
        command.append("--dry-run")
    arguments(monkeypatch, tmp_path, *command)
    assert hardcase.main() == 0
    assert calls == [(runtime, dry_run, results)]


def test_export_publishes_only_after_redaction_and_final_scan(tmp_path, monkeypatch, capsys):
    destination = tmp_path / "published"
    order = []
    original = tmp_path / "original.txt"
    original.write_text("original evidence")

    def export(store, bundle, *, run_ids):
        assert not destination.exists()
        assert not bundle.is_relative_to(tmp_path)
        assert run_ids == ["sample-run"]
        bundle.mkdir()
        (bundle / "output.txt").write_text("private fixture value")
        order.append("export")

    def redact(bundle, known=()):
        assert not destination.exists()
        assert (bundle / "output.txt").read_text() == "private fixture value"
        (bundle / "output.txt").write_text("REDACTED")
        order.append("redact")
        return {"clean": True, "redactions": [{"path": "output.txt"}]}

    def reseal(bundle):
        assert not destination.exists()
        assert (bundle / "redactions.json").is_file()
        order.append("reseal")
        return {"runs": [{"id": "sample-run"}], "files": [{"path": "output.txt"}]}

    def scan(bundle, known=()):
        assert not destination.exists()
        assert (bundle / "output.txt").read_text() == "REDACTED"
        order.append("scan")
        return {"clean": True}

    monkeypatch.setattr(portable, "export_results", export)
    monkeypatch.setattr(redaction, "redact_tree", redact)
    monkeypatch.setattr(portable, "reseal_results", reseal)
    monkeypatch.setattr(redaction, "scan_tree", scan)
    arguments(
        monkeypatch, tmp_path, "export-results", destination, "--run-id", "sample-run", "--tree"
    )
    assert hardcase.main() == 0
    assert order == ["export", "redact", "reseal", "scan"]
    assert (destination / "output.txt").read_text() == "REDACTED"
    assert original.read_text() == "original evidence"
    assert "private fixture value" not in capsys.readouterr().out


@pytest.mark.parametrize("failed_stage", ["redact", "scan"])
def test_failed_secret_checks_leave_no_published_bundle(tmp_path, monkeypatch, failed_stage):
    destination = tmp_path / "published"

    def export(store, bundle, *, run_ids):
        bundle.mkdir()
        (bundle / "output.txt").write_text("unpublished evidence")

    monkeypatch.setattr(portable, "export_results", export)
    monkeypatch.setattr(
        redaction,
        "redact_tree",
        lambda _, known=(): {"clean": failed_stage != "redact", "findings": []},
    )
    monkeypatch.setattr(portable, "reseal_results", lambda _: {"runs": [], "files": []})
    monkeypatch.setattr(
        redaction, "scan_tree", lambda _, known=(): {"clean": False, "findings": []}
    )
    arguments(monkeypatch, tmp_path, "export-results", destination)
    with pytest.raises(ValueError, match="blocked"):
        hardcase.main()
    assert not destination.exists()


@pytest.mark.parametrize("existing_kind", ["directory", "broken_symlink"])
def test_export_never_replaces_existing_paths(tmp_path, monkeypatch, existing_kind):
    destination = tmp_path / "published"
    if existing_kind == "directory":
        destination.mkdir()
    else:
        destination.symlink_to(tmp_path / "missing")
    export = Mock(side_effect=AssertionError("Existing paths must be rejected before export"))
    monkeypatch.setattr(portable, "export_results", export)
    arguments(monkeypatch, tmp_path, "export-results", destination)
    with pytest.raises(ValueError, match="already exists"):
        hardcase.main()
    export.assert_not_called()
    assert destination.is_dir() if existing_kind == "directory" else destination.is_symlink()


def test_export_destination_cannot_write_into_original_run_workspace(tmp_path, monkeypatch):
    data_dir = tmp_path / "state"
    workspace = data_dir / "runs/original/workspace"
    workspace.mkdir(parents=True)
    marker = workspace / "original.txt"
    marker.write_text("Original model output")
    destination = workspace / "results"
    export = Mock(side_effect=AssertionError("Reject source archives before preparing a copy"))
    monkeypatch.setattr(portable, "export_results", export)
    arguments(monkeypatch, tmp_path, "--data-dir", data_dir, "export-results", destination)
    with pytest.raises(ValueError, match="outside the original run archive"):
        hardcase.main()
    export.assert_not_called()
    assert not destination.exists()
    assert marker.read_text() == "Original model output"


@pytest.mark.parametrize("clean,code", [(True, 0), (False, 1)])
def test_scan_results_exit_code_tells_a_script_whether_the_bundle_is_clean(
    tmp_path, monkeypatch, clean, code
):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "manifest.json").write_text('{"version": 2}')
    monkeypatch.setattr(redaction, "known_secrets", list)
    monkeypatch.setattr(
        redaction, "scan_tree", lambda source, known: {"clean": clean, "findings": []}
    )
    arguments(monkeypatch, tmp_path, "scan-results", bundle)
    assert hardcase.main() == code
