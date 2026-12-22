import pytest

from hc import cleanup, runtime
from hc.store import Store

CASE = """---
id: example
title: Example task
timeout_seconds: 60
---

Build the example.
"""
KEPT = (
    "index.html",
    "src/app.js",
    "package.json",
    "pnpm-lock.yaml",
    "pyproject.toml",
    "uv.lock",
    "dist/index.html",
    "hardcase-app.json",
    ".git/HEAD",
    ".hardcase-tools/blender",
    "web/tmp/fixture.json",
    "notes/venv/readme.md",
)
REMOVED = {
    "tmp/uv-cache": "tmp/uv-cache/archive/wheel.whl",
    "node_modules": "node_modules/vite/package.json",
    "web/node_modules": "web/node_modules/react/index.js",
    ".venv": ".venv/pyvenv.cfg",
    "venv": "venv/pyvenv.cfg",
    "src/__pycache__": "src/__pycache__/app.cpython-314.pyc",
    ".pnpm-store": ".pnpm-store/v10/files/aa",
    "target": "target/debug/app",
}


def write(path, content=b"x" * 4096):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


@pytest.fixture
def run_dir(tmp_path):
    workspace = tmp_path / "run" / "workspace"
    for relative in (*KEPT, *REMOVED.values()):
        write(workspace / relative)
    write(workspace / "target/CACHEDIR.TAG", cleanup.CACHEDIR_SIGNATURE + b"\n")
    return tmp_path / "run"


def test_cleanup_keeps_sources_and_removes_recreatable_trees(run_dir):
    workspace = run_dir / "workspace"
    report = cleanup.clean_workspace(run_dir)
    assert all((workspace / relative).is_file() for relative in KEPT)
    assert not any((workspace / relative).exists() for relative in REMOVED)
    assert {item["path"] for item in report["paths"]} == set(REMOVED)
    assert set(report["dependency_dirs"]) == {"node_modules", "web/node_modules", ".venv", "venv"}
    assert report["bytes_freed"] >= len(REMOVED) * 4096
    assert report["errors"] == []
    assert cleanup.clean_workspace(run_dir)["paths"] == []


def test_dry_run_reports_without_removing(run_dir):
    report = cleanup.clean_workspace(run_dir, dry_run=True)
    assert {item["path"] for item in report["paths"]} == set(REMOVED)
    assert all((run_dir / "workspace" / relative).is_file() for relative in REMOVED.values())


def test_scratch_keeps_small_scripts_and_drops_everything_else(tmp_path):
    workspace = tmp_path / "run" / "workspace"
    for relative in (
        "tmp/build/scene.py",
        "tmp/harness/package.json",
        "tmp/renders/frame.png",
        "tmp/notes.txt",
        "tmp/models/weights.onnx",
        "tmp/hardcase-opencode/storage/session.json",
        "tmp/jsdom-env/node_modules/jsdom/index.js",
    ):
        write(workspace / relative)
    write(workspace / "tmp/build/huge.py", b"x" * (cleanup.MAX_KEPT_SCRIPT_BYTES + 1))
    report = cleanup.clean_workspace(tmp_path / "run")
    assert report["kept_scripts"] == ["tmp/build/scene.py", "tmp/harness/package.json"]
    assert (workspace / "tmp/build/scene.py").is_file()
    assert (workspace / "tmp/harness/package.json").is_file()
    for removed in (
        "tmp/build/huge.py",
        "tmp/renders",
        "tmp/models",
        "tmp/notes.txt",
        "tmp/jsdom-env",
    ):
        assert not (workspace / removed).exists()
    assert {item["path"] for item in report["paths"]} == {
        "tmp",
        "tmp/hardcase-opencode",
        "tmp/jsdom-env/node_modules",
    }
    assert next(item for item in report["paths"] if item["path"] == "tmp")["files"] == 4
    assert report["dependency_dirs"] == []


def test_scratch_removes_managed_python_installations_as_a_whole(tmp_path):
    workspace = tmp_path / "run" / "workspace"
    installation = workspace / "tmp/python/cpython-3.11.15-macos-aarch64-none"
    write(installation / "bin/python3.11", b"native executable")
    write(installation / "lib/python3.11/fractions.py", b"stdlib source")
    write(workspace / "tmp/verify_pipeline.py", b"validation driver")
    write(workspace / "tmp/cpython-notes/validate.py", b"validation driver")
    deliverable = workspace / "src/cpython-3.11.15-macos-aarch64-none/example.py"
    write(deliverable, b"deliverable source")

    report = cleanup.clean_workspace(tmp_path / "run")

    assert not installation.exists()
    assert deliverable.is_file()
    assert (workspace / "tmp/verify_pipeline.py").is_file()
    assert (workspace / "tmp/cpython-notes/validate.py").is_file()
    assert set(report["kept_scripts"]) == {
        "tmp/verify_pipeline.py",
        "tmp/cpython-notes/validate.py",
    }


def test_symlinks_are_unlinked_or_skipped_never_followed(tmp_path):
    outside = tmp_path / "outside"
    write(outside / "node_modules/keep.js")
    write(outside / "important.txt")
    workspace = tmp_path / "run" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "node_modules").symlink_to(outside, target_is_directory=True)
    (workspace / "linked").symlink_to(outside, target_is_directory=True)
    report = cleanup.clean_workspace(tmp_path / "run")
    assert not (workspace / "node_modules").is_symlink()
    assert (workspace / "linked").is_symlink()
    assert (outside / "important.txt").is_file()
    assert (outside / "node_modules/keep.js").is_file()
    assert [item["path"] for item in report["paths"]] == ["node_modules"]


def test_episode_tmpdir_is_short_private_and_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "EPISODE_TMP_ROOT", tmp_path)
    path = cleanup.create_episode_tmpdir("20260911T120000Z-0123456789ab")
    assert path == tmp_path / "hardcase-0123456789ab"
    assert path.stat().st_mode & 0o777 == 0o700
    write(path / "chrome-profile/Default/cache.bin")
    record = cleanup.remove_episode_tmpdir(path)
    assert record["path"] == str(path)
    assert record["bytes"] > 0
    assert not path.exists()
    path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="not a real directory"):
        cleanup.create_episode_tmpdir("20260911T120000Z-0123456789ab")


def test_prune_runs_skips_active_work_and_keeps_restorable_dependency_record(tmp_path, monkeypatch):
    monkeypatch.setattr(cleanup, "EPISODE_TMP_ROOT", tmp_path / "system-tmp")
    (tmp_path / "system-tmp").mkdir()
    store = Store(tmp_path / "project")
    case = store.save_case("example", CASE)
    profile = {"id": "profile", "harness": "custom", "model": "test-model", "effort": "high"}
    finished, active = store.new_run(case, profile), store.new_run(case, profile)
    store.update_run(finished["id"], status="completed")
    store.update_run(active["id"], status="running")
    for run in (finished, active):
        workspace = store.run_dir(run["id"]) / "workspace"
        for relative in ("package.json", "pnpm-lock.yaml", "node_modules/vite/package.json"):
            write(workspace / relative)
    leftover = cleanup.create_episode_tmpdir(finished["id"])
    write(leftover / "scratch.bin")

    preview = cleanup.prune_runs(store, dry_run=True)
    assert [row["id"] for row in preview["runs"]] == [finished["id"]]
    assert (store.run_dir(finished["id"]) / "workspace/node_modules").is_dir()
    assert "workspace_cleanup" not in store.run(finished["id"])

    summary = cleanup.prune_runs(store)
    assert summary["skipped"] == [{"id": active["id"], "reason": "run is still active"}]
    assert summary["bytes_freed"] > 0
    assert not leftover.exists()
    assert (store.run_dir(active["id"]) / "workspace/node_modules").is_dir()
    assert cleanup.prune_runs(store)["runs"] == []
    record = store.run(finished["id"])["workspace_cleanup"]
    assert record["dependency_dirs"] == ["node_modules"]
    workspace = store.run_dir(finished["id"]) / "workspace"
    assert cleanup.restore_plan(workspace, record) == [
        {"cwd": str(workspace.resolve()), "argv": ["pnpm", "install", "--frozen-lockfile"]}
    ]


@pytest.mark.parametrize("alive", [False, True])
def test_prune_runs_skips_only_verified_running_apps(tmp_path, monkeypatch, alive):
    monkeypatch.setattr(cleanup, "EPISODE_TMP_ROOT", tmp_path / "system-tmp")
    (tmp_path / "system-tmp").mkdir()
    monkeypatch.setattr(runtime, "_owned_members", lambda app: [app] if alive else [])
    store = Store(tmp_path / "project")
    case = store.save_case("example", CASE)
    profile = {"id": "profile", "harness": "custom", "model": "test-model", "effort": "high"}
    run = store.new_run(case, profile)
    store.update_run(run["id"], status="completed", app={"status": "running", "pid": 4242})
    write(store.run_dir(run["id"]) / "workspace/tmp/cache.bin")
    summary = cleanup.prune_runs(store)
    assert (store.run_dir(run["id"]) / "workspace/tmp").exists() is alive
    assert [row["id"] for row in summary["skipped"]] == ([run["id"]] if alive else [])


def test_restore_plan_uses_nearest_lockfile_and_skips_restored_or_unsafe_entries(tmp_path):
    workspace = tmp_path / "workspace"
    for relative in (
        "pnpm-lock.yaml",
        "web/package.json",
        "api/pyproject.toml",
        "api/uv.lock",
        "tools/package.json",
        "tools/package-lock.json",
        "restored/node_modules/index.js",
    ):
        write(workspace / relative)
    record = {
        "dependency_dirs": [
            "web/node_modules",
            "api/.venv",
            "tools/node_modules",
            "restored/node_modules",
            "../outside/node_modules",
            "/absolute/node_modules",
        ]
    }
    root = workspace.resolve()
    assert cleanup.restore_plan(workspace, record) == [
        {"cwd": str(root), "argv": ["pnpm", "install", "--frozen-lockfile"]},
        {"cwd": str(root / "api"), "argv": ["uv", "sync", "--frozen"]},
        {"cwd": str(root / "tools"), "argv": ["npm", "ci"]},
    ]
    assert cleanup.restore_plan(workspace, None) == []
