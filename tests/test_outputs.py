import json
import os
import subprocess
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from hc import outputs

HTML = "<!doctype html><html><body>Delivered report</body></html>"
RAW_VITE = '<html><script type="module" src="/src/main.tsx"></script></html>'


@pytest.fixture
def run(tmp_path, monkeypatch):
    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(
        outputs.shutil, "which", lambda name: "/tools/pnpm" if name == "pnpm" else None
    )
    monkeypatch.setattr(
        subprocess, "Popen", Mock(side_effect=AssertionError("No process execution"))
    )
    monkeypatch.setattr(os, "system", Mock(side_effect=AssertionError("No shell execution")))
    return {"id": "run-1", "status": "completed", "artifacts": [], "evidence": []}


def archive(tmp_path, run, name="index.html", content=HTML, *, kind="html", **metadata):
    path = tmp_path / "artifacts" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    item = {"path": name, "name": path.name, "kind": kind, **metadata}
    run["artifacts"].append(item)
    return item


def vite(
    tmp_path, *, subdir="", script="vite", script_name="dev", dependencies=True, installed=True
):
    package = tmp_path / "workspace" / subdir
    package.mkdir(parents=True, exist_ok=True)
    manifest = {"scripts": {script_name: script}}
    if dependencies:
        manifest["devDependencies"] = {"vite": "^7.0.0"}
    (package / "package.json").write_text(json.dumps(manifest))
    (package / "index.html").write_text(RAW_VITE)
    if installed:
        binary = package / "node_modules/.bin/vite"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        vite_package = package / "node_modules/vite"
        (vite_package / "bin").mkdir(parents=True)
        (vite_package / "bin/vite.js").write_text("// Fixture only. Never execute.\n")
        (vite_package / "package.json").write_text(
            json.dumps({"name": "vite", "version": "7.0.0", "bin": {"vite": "bin/vite.js"}})
        )
    return package


@pytest.mark.parametrize("status", ["queued", "running"])
def test_active_runs_are_pending_without_reading_files_or_manifests(
    tmp_path, run, monkeypatch, status
):
    run["status"] = status
    archive(tmp_path, run)
    loader = Mock(side_effect=AssertionError("No manifest inspection while active"))
    monkeypatch.setattr(Path, "stat", Mock(side_effect=AssertionError("No filesystem inspection")))
    result = outputs.resolve_output(tmp_path, run, {}, manifest_loader=loader)
    assert result["kind"] == "pending"
    assert result["artifact"] is result["launch"] is None
    assert isinstance(result["warnings"], list)
    loader.assert_not_called()


def test_inferred_vite_survives_dependency_cleanup_only_with_a_saved_lockfile(tmp_path, run):
    package = vite(tmp_path, installed=False)
    run["workspace_cleanup"] = {"dependency_dirs": ["node_modules"]}
    assert outputs.resolve_output(tmp_path, run, {})["kind"] == "unavailable"
    (package / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "web"
    assert result["launch"]["source"] == outputs.INFERRED_VITE_SOURCE
    assert any("reinstalls them from the saved lockfile" in item for item in result["warnings"])
    run["workspace_cleanup"] = None
    assert outputs.resolve_output(tmp_path, run, {})["kind"] == "unavailable"


@pytest.mark.parametrize(
    "names, patterns, expected",
    [
        (["other.html", "index.html", "report.html"], ["report.html", "**/*.html"], "report.html"),
        (["other.html", "nested/index.html"], ["**/*.html"], "nested/index.html"),
        (["poster.svg", "other.html"], ["**/*"], "other.html"),
        (["poster.svg"], ["**/*"], "poster.svg"),
    ],
)
def test_static_selection_uses_case_then_index_then_html_then_image(
    tmp_path, run, names, patterns, expected
):
    for name in names:
        archive(tmp_path, run, name, kind="image" if name.endswith("svg") else "html")
    result = outputs.resolve_output(tmp_path, run, {"artifact_patterns": patterns})
    assert result["artifact"]["path"] == expected
    assert result["kind"] == ("image" if expected.endswith("svg") else "page")
    assert result["launch"] is None


def test_resolver_preserves_registered_metadata_without_mutation_or_url_derivation(tmp_path, run):
    item = archive(tmp_path, run, "workspace/index.html", custom="registered", size=57)
    before = deepcopy(run)
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["artifact"] == item
    assert result["artifact"] is not item
    assert "url" not in result["artifact"]
    result["artifact"]["custom"] = "changed"
    assert run == before


@pytest.mark.parametrize("source", ["case", "hardcase-app.json"])
@pytest.mark.parametrize("kind", ["web", "terminal"])
def test_explicit_launch_wins_without_losing_independent_static_artifact(
    tmp_path, run, source, kind
):
    item = archive(tmp_path, run, url="/registered/url")
    launch = {"command": ["python", "server.py"], "kind": kind}
    case = {"launch": launch} if source == "case" else {}
    if source == "hardcase-app.json":
        (tmp_path / "workspace/hardcase-app.json").write_text(json.dumps(launch))
    result = outputs.resolve_output(tmp_path, run, case)
    assert result["kind"] == kind
    assert result["source"] == source
    assert result["artifact"] == item
    assert result["launch"]["command"] == launch["command"]
    assert result["launch"]["cwd"] == str(tmp_path / "workspace")
    assert result["launch"]["port"] == 0
    assert result["launch"]["port_env"] == "PORT"


@pytest.mark.parametrize("fallback", ["page", "image", None])
def test_invalid_manifest_warns_and_blocks_vite_but_preserves_static_fallback(
    tmp_path, run, fallback
):
    vite(tmp_path)
    (tmp_path / "workspace/hardcase-app.json").write_text('{"command": "not argv"}')
    if fallback:
        archive(
            tmp_path,
            run,
            "report.html" if fallback == "page" else "poster.svg",
            kind="html" if fallback == "page" else "image",
        )
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == (fallback or "unavailable")
    assert result["launch"] is None
    assert "manifest" in " ".join(result["warnings"]).lower()
    if fallback is None:
        assert result["artifact"] is None


@pytest.mark.parametrize("workspace_state", ["missing", "symlink"])
def test_archived_output_survives_missing_or_symlinked_workspace(tmp_path, run, workspace_state):
    item = archive(tmp_path, run)
    workspace = tmp_path / "workspace"
    workspace.rmdir()
    if workspace_state == "symlink":
        workspace.symlink_to(tmp_path.parent, target_is_directory=True)
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "page"
    assert result["artifact"] == item
    assert result["launch"] is None


@pytest.mark.parametrize(
    "unsafe",
    [
        "missing",
        "absolute",
        "traversal",
        "file_link",
        "parent_link",
        "root_link",
        "internal_file_link",
        "internal_parent_link",
    ],
)
def test_archive_paths_must_exist_and_reject_all_symlink_or_escape_forms(tmp_path, run, unsafe):
    root = tmp_path / "artifacts"
    root.mkdir()
    target = tmp_path / "outside.html"
    target.write_text(HTML)
    path = "missing.html"
    if unsafe == "absolute":
        path = str(target)
    elif unsafe == "traversal":
        path = "../outside.html"
    elif unsafe == "file_link":
        (root / "index.html").symlink_to(target)
        path = "index.html"
    elif unsafe == "parent_link":
        (root / "linked").symlink_to(tmp_path, target_is_directory=True)
        path = "linked/outside.html"
    elif unsafe == "root_link":
        root.rmdir()
        root.symlink_to(tmp_path, target_is_directory=True)
        path = "outside.html"
    elif unsafe == "internal_file_link":
        (root / "real.html").write_text(HTML)
        (root / "index.html").symlink_to(root / "real.html")
        path = "index.html"
    elif unsafe == "internal_parent_link":
        (root / "real").mkdir()
        (root / "real/index.html").write_text(HTML)
        (root / "linked").symlink_to(root / "real", target_is_directory=True)
        path = "linked/index.html"
    run["artifacts"] = [{"path": path, "name": "index.html", "kind": "html"}]
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "unavailable"
    assert result["artifact"] is result["launch"] is None


def test_unregistered_pages_and_qa_evidence_are_not_primary_outputs(tmp_path, run):
    (tmp_path / "workspace/index.html").write_text(HTML)
    screenshot = archive(tmp_path, run, "evidence/independent-qa/screenshot.png", kind="image")
    run["evidence"] = [screenshot]
    run["artifacts"] = []
    result = outputs.resolve_output(tmp_path, run, {"hero_images": ["evidence:*.png"]})
    assert result["kind"] == "unavailable"
    assert result["artifact"] is None


@pytest.mark.parametrize(
    "resource",
    [
        '<script src="./src/main.ts"></script>',
        '<script type="module" src="./src/main.tsx"></script>',
        '<script type="module" src="./src/main.jsx"></script>',
        '<script type="module" src="/src/main.js"></script>',
        '<script type="module">import ui from "./ui.ts"</script>',
        '<script>import("./ui.ts")</script>',
        '<script src="/@vite/client"></script>',
        '<script src="/assets/app.js"></script>',
        '<link rel="stylesheet" href="/assets/app.css">',
        '<img src="/assets/poster.png">',
    ],
)
def test_non_standalone_html_is_not_a_browser_artifact(tmp_path, run, resource):
    archive(tmp_path, run, content=f"<html><body>{resource}</body></html>")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "unavailable"
    assert result["artifact"] is result["launch"] is None
    assert any(
        term in result["reason"].lower() for term in ("server", "manifest", "vite", "standalone")
    )


def test_command_help_in_a_classic_script_is_not_a_module_path(tmp_path, run):
    help_text = json.dumps("Operation name from 'docs api <topic>'").replace("<", r"\u003c")
    archive(tmp_path, run, content=f"<html><script>const help = {help_text};</script></html>")
    assert outputs.resolve_output(tmp_path, run, {})["kind"] == "page"


def test_built_relative_assets_and_non_resource_root_links_remain_static(tmp_path, run):
    vite(tmp_path, subdir="web")
    item = archive(
        tmp_path,
        run,
        content='<html><head><link rel="canonical" href="/report">'
        '<link rel="stylesheet" href="./assets/style.css"></head><body>'
        '<a href="/help">Help</a><script type="module" src="./assets/main-123.js"></script>'
        '<script type="module" src="./src/main.js"></script>'
        '<img src="./assets/poster.svg"></body></html>',
    )
    archive(tmp_path, run, "assets/main-123.js", "console.log('built')", kind="code")
    archive(tmp_path, run, "src/main.js", "console.log('browser ESM')", kind="code")
    archive(tmp_path, run, "assets/style.css", "body {}", kind="code")
    archive(tmp_path, run, "assets/poster.svg", "<svg/>", kind="image")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "page"
    assert result["artifact"] == item
    assert result["launch"] is None


def test_optional_root_absolute_favicons_do_not_block_standalone_html(tmp_path, run):
    item = archive(
        tmp_path,
        run,
        content='<!doctype html><html><head><link rel="icon" href="/favicon.ico">'
        '<link rel="shortcut icon" href="/shortcut.ico"></head>'
        "<body><h1>Standalone report</h1></body></html>",
    )
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "page"
    assert result["artifact"] == item
    assert result["launch"] is None


@pytest.mark.parametrize("subdir", ["", "web", "app", "client", "frontend", "ui"])
def test_recognized_offline_vite_project_gets_normalized_launch(tmp_path, run, subdir):
    package = vite(tmp_path, subdir=subdir)
    archive(tmp_path, run, content=RAW_VITE)
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "web"
    assert result["source"] == "inferred_vite"
    assert result["artifact"] is None
    assert result["launch"] == {
        "command": [
            "pnpm",
            "exec",
            "vite",
            "--host",
            "127.0.0.1",
            "--port",
            "{port}",
            "--strictPort",
        ],
        "cwd": str(package),
        "kind": "web",
        "port": 0,
        "port_env": "PORT",
        "source": "inferred_vite",
    }


@pytest.mark.parametrize("script", ["vite --host", "vite --host 0.0.0.0 --port 5173 --strictPort"])
def test_safe_vite_options_are_normalized_not_replayed(tmp_path, run, script):
    vite(tmp_path, script=script)
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "web"
    command = result["launch"]["command"]
    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert command[command.index("--port") + 1] == "{port}"


@pytest.mark.parametrize("script_name", ["start", "serve"])
def test_recognized_alternative_vite_script_names(tmp_path, run, script_name):
    vite(tmp_path, script_name=script_name)
    assert outputs.resolve_output(tmp_path, run, {})["kind"] == "web"


@pytest.mark.parametrize(
    "script",
    [
        "vite && touch marker",
        "vite; echo unsafe",
        "node server.js",
        "pnpm run custom",
        "vite --config arbitrary.js",
        "env PORT=1234 vite",
    ],
)
def test_arbitrary_or_shell_package_scripts_are_not_inferred(tmp_path, run, script):
    vite(tmp_path, script=script)
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "unavailable"
    assert result["launch"] is None


@pytest.mark.parametrize(
    "missing",
    [
        "dependency",
        "installation",
        "pnpm",
        "raw_entrypoint",
        "conventional_root",
        "executable",
        "package_manifest",
        "package_entrypoint",
    ],
)
def test_vite_inference_requires_all_offline_prerequisites(tmp_path, run, monkeypatch, missing):
    package = vite(
        tmp_path,
        dependencies=missing != "dependency",
        installed=missing != "installation",
        subdir="examples/deep" if missing == "conventional_root" else "",
    )
    if missing == "pnpm":
        monkeypatch.setattr(outputs.shutil, "which", lambda name: None)
    if missing == "raw_entrypoint":
        (package / "index.html").write_text(HTML)
    if missing == "executable":
        (package / "node_modules/.bin/vite").chmod(0o644)
    if missing == "package_manifest":
        (package / "node_modules/vite/package.json").unlink()
    if missing == "package_entrypoint":
        (package / "node_modules/vite/bin/vite.js").unlink()
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "unavailable"
    assert result["launch"] is None
    assert result["reason"]


def test_raw_vite_can_keep_independent_image_fallback(tmp_path, run):
    vite(tmp_path)
    archive(tmp_path, run, content=RAW_VITE)
    poster = archive(tmp_path, run, "poster.svg", "<svg/>", kind="image")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "web"
    assert result["artifact"] == poster


def test_case_literal_image_beats_unrelated_vite_project(tmp_path, run):
    vite(tmp_path)
    poster = archive(tmp_path, run, "poster.svg", "<svg/>", kind="image")
    result = outputs.resolve_output(tmp_path, run, {"artifact_patterns": ["poster.svg", "**/*"]})
    assert result["kind"] == "image"
    assert result["artifact"] == poster
    assert result["launch"] is None


@pytest.mark.parametrize("target", ["binary", "package"])
@pytest.mark.parametrize("external", [False, True])
def test_vite_symlinks_are_allowed_only_when_confined_to_workspace(tmp_path, run, target, external):
    package = vite(tmp_path)
    path = package / ("node_modules/.bin/vite" if target == "binary" else "node_modules/vite")
    destination = (tmp_path if external else package) / (
        "linked-vite" if target == "binary" else "linked-package"
    )
    path.rename(destination)
    path.symlink_to(destination, target_is_directory=target == "package")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == ("unavailable" if external else "web")
    assert (result["launch"] is None) == external


def test_generic_python_and_javascript_files_do_not_guess_launch_commands(tmp_path, run):
    for name in ("server.py", "app.py", "index.js", "server.js"):
        (tmp_path / "workspace" / name).write_text("// Never execute or infer this file")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "unavailable"
    assert result["launch"] is None


def test_oversized_html_is_not_partially_classified_as_standalone(tmp_path, run):
    archive(tmp_path, run, content=HTML + " " * (8 * 1024 * 1024) + RAW_VITE)
    poster = archive(tmp_path, run, "poster.svg", "<svg/>", kind="image")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "image"
    assert result["artifact"] == poster


def test_large_standalone_report_remains_available_without_changing_records(tmp_path, run):
    rows = "<tr><td>Trial</td><td>42</td></tr>" * 110_000
    document = (
        "<!doctype html><html><head><title>Experiment report</title></head><body>"
        "<h1>Experiment measurements</h1><table><thead><tr><th>Label</th><th>Value</th>"
        f"</tr></thead><tbody>{rows}</tbody></table></body></html>"
    )
    assert 3 * 1024 * 1024 < len(document) < 4 * 1024 * 1024
    item = archive(tmp_path, run, "report.html", document)
    before = deepcopy(run)
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "page"
    assert result["artifact"] == item
    assert result["launch"] is None
    assert run == before


def test_total_html_inspection_budget_cannot_be_bypassed_by_many_candidates(tmp_path, run):
    for index in range(5):
        archive(tmp_path, run, f"{index}.html", RAW_VITE + " " * (2 * 1024 * 1024 - len(RAW_VITE)))
    archive(tmp_path, run, "last.html")
    result = outputs.resolve_output(tmp_path, run, {})
    assert result["kind"] == "unavailable"
    assert result["artifact"] is None
