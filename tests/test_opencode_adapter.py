import copy
import json
import math
import os
from pathlib import Path

import pytest
import yaml

from hc import harnesses, opencode_adapter

MODEL = "baseten/zai-org/GLM-5.3"


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(harnesses, "find_binary", lambda name: f"/installed/{name}")
    monkeypatch.setattr(opencode_adapter.sys, "platform", "darwin")


def build(**options):
    return opencode_adapter.build_opencode(
        MODEL,
        "max",
        Path("/tmp/task workspace"),
        "Build it.",
        Path("/tmp/run"),
        {"gateway_base_url": "http://127.0.0.1:12345/v1", **options},
    )


def test_builder_requires_outer_sandbox_and_exact_model_variant(installed):
    plan = build()
    argv = plan["argv"]
    assert argv[:2] == ["/installed/codex", "sandbox"]
    assert argv[argv.index("-P") + 1] == "hardcase"
    assert "--include-managed-config" in argv
    boundary = argv.index("--")
    assert argv[boundary + 1 : boundary + 3] == ["/installed/opencode", "run"]
    assert argv[argv.index("--model") + 1] == "hardcase-gateway/" + MODEL
    assert argv[argv.index("--variant") + 1] == "max"
    assert argv[argv.index("--format") + 1] == "json"
    assert "--pure" in argv
    assert "--auto" not in argv
    assert "--dangerously-skip-permissions" not in argv
    assert "Prefer the same model and effort" in argv[-1]
    assert plan["stdin"] is None


def test_config_pins_helpers_single_variant_and_secret_reference(installed, monkeypatch):
    monkeypatch.setenv("HARDCASE_GATEWAY_API_KEY", "fictional-private-value")
    plan = build()
    config = json.loads(plan["env"]["OPENCODE_CONFIG_CONTENT"])
    assert config["snapshot"] is False
    selected = "hardcase-gateway/" + MODEL
    assert config["model"] == config["small_model"] == selected
    assert set(config["agent"]) == {
        "build",
        "plan",
        "general",
        "explore",
        "compaction",
        "title",
        "summary",
    }
    assert all(
        agent["model"] == selected and agent["variant"] == "max"
        for agent in config["agent"].values()
    )
    assert config["agent"]["plan"]["permission"]["edit"] == "deny"
    assert config["agent"]["compaction"]["permission"] == "deny"
    assert config["enabled_providers"] == ["hardcase-gateway"]
    provider = config["provider"]["hardcase-gateway"]
    assert provider["whitelist"] == [MODEL]
    assert provider["npm"] == "@ai-sdk/openai-compatible"
    assert provider["options"]["apiKey"] == "{env:HARDCASE_GATEWAY_API_KEY}"
    assert provider["models"][MODEL]["variants"] == {"max": {"reasoningEffort": "max"}}
    assert provider["models"][MODEL]["options"] == {"reasoningEffort": "max"}
    assert provider["models"][MODEL]["limit"] == {
        "context": 1048576,
        "input": 1048576,
        "output": 131072,
    }
    assert "cost" not in provider["models"][MODEL]
    assert "fictional-private-value" not in json.dumps(plan)
    policy = next(
        value
        for value in plan["argv"]
        if value.startswith("shell_environment_policy.include_only=")
    )
    names = json.loads(policy.split("=", 1)[1])
    assert "HARDCASE_GATEWAY_API_KEY" in names
    assert "OPENCODE_CONFIG_CONTENT" in names
    assert "XDG_DATA_HOME" in names
    assert "OPENAI_API_KEY" not in names


def test_state_is_workspace_local_and_external_tools_are_denied(installed):
    plan = build(network_domains=["api.example.org"])
    workspace = Path("/tmp/task workspace").resolve()
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        assert Path(plan["env"][name]).is_relative_to(workspace / "tmp")
    assert plan["provenance"]["native_snapshots"]["enabled"] is False
    assert plan["provenance"]["native_snapshots"]["config_source"] == "OPENCODE_CONFIG_CONTENT"
    assert plan["provenance"]["runtime_state_placement"] == "workspace_local_tmp"
    assert Path(plan["provenance"]["state_directory"]) == workspace / "tmp" / "hardcase-opencode"
    assert plan["env"]["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    policy = next(
        value
        for value in plan["argv"]
        if value.startswith("shell_environment_policy.include_only=")
    )
    forwarded = json.loads(policy.split("=", 1)[1])
    for flag in ("OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_DISABLE_EXTERNAL_SKILLS"):
        # The sandbox strips unlisted variables, which would silently re-enable the operator's files.
        assert plan["env"][flag] == "1" and flag in forwarded
    permission = json.loads(plan["env"]["OPENCODE_CONFIG_CONTENT"])["permission"]
    assert permission["*"] == "deny"
    assert permission["external_directory"] == "deny"
    assert permission["edit"]["*"] == "allow"
    assert permission["edit"]["../*"] == "deny"
    assert permission["task"] == {"*": "deny", "general": "allow", "explore": "allow"}
    assert "api.example.org" in plan["provenance"]["network_domains"]


def test_runner_state_directory_keeps_opencode_state_out_of_the_workspace(installed):
    # Models often finish with `rm -rf tmp`, which deleted the session database under ./tmp mid-run.
    state = Path("/tmp/hardcase-episode/hardcase-opencode")
    plan = build(state_directory=str(state))
    workspace = Path("/tmp/task workspace").resolve()
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        assert Path(plan["env"][name]).is_relative_to(state)
        assert not Path(plan["env"][name]).is_relative_to(workspace)
    assert plan["provenance"]["runtime_state_placement"] == "episode_tmpdir"


def test_output_limit_is_explicit_in_child_env_and_sandbox_forwarding(installed, monkeypatch):
    flag = "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"
    monkeypatch.setenv(flag, "32000")
    plan = build()
    config = json.loads(plan["env"]["OPENCODE_CONFIG_CONTENT"])
    model_limit = config["provider"]["hardcase-gateway"]["models"][MODEL]["limit"]["output"]
    assert model_limit == 131072
    assert plan["env"][flag] == str(model_limit)
    policy = next(
        value
        for value in plan["argv"]
        if value.startswith("shell_environment_policy.include_only=")
    )
    forwarded = set(json.loads(policy.split("=", 1)[1]))
    assert flag in forwarded
    assert set(plan["env"]) <= forwarded
    assert plan["provenance"]["requested_output_token_max"] == model_limit
    assert plan["provenance"]["output_token_max_source"] == flag
    assert os.environ[flag] == "32000"  # Building a future plan does not mutate the caller.


def test_hardcase_archive_prunes_generated_runtime_state_before_descent(
    installed, tmp_path, monkeypatch
):
    from hc import artifacts

    run_dir = tmp_path / "run"
    workspace = run_dir / "workspace"
    workspace.mkdir(parents=True)
    plan = opencode_adapter.build_opencode(
        MODEL,
        "max",
        workspace,
        "Build it.",
        run_dir,
        {"gateway_base_url": "http://127.0.0.1:12345/v1"},
    )
    runtime = Path(plan["env"]["XDG_DATA_HOME"]) / "opencode" / "snapshot" / "project"
    runtime.mkdir(parents=True)
    (runtime / "index.html").write_text(
        "<html><body>Runtime snapshot, not a deliverable</body></html>"
    )
    (runtime / "runtime.json").write_text('{"runtime":true}')
    (workspace / "result.html").write_text("<html><body>Actual deliverable</body></html>")
    scandir = os.scandir

    def guarded_scandir(path):
        if not isinstance(path, int) and Path(path).is_relative_to(workspace / "tmp"):
            pytest.fail("Archive walker descended into the excluded runtime/cache subtree")
        return scandir(path)

    monkeypatch.setattr(artifacts.os, "scandir", guarded_scandir)
    captured = artifacts.snapshot_artifacts(
        run_dir, {"artifact_patterns": ["**/*.html", "**/*.json"]}
    )
    assert [item["path"] for item in captured] == ["workspace/result.html"]
    assert (runtime / "runtime.json").read_text() == '{"runtime":true}'


def test_opencode_sandbox_allows_the_rust_registries_once_each(installed):
    import tomllib

    hosts = {
        "crates.io",
        "index.crates.io",
        "static.crates.io",
        "static.rust-lang.org",
        "doc.rust-lang.org",
    }
    plan = build(network_domains=["additional.example.com"])
    domains = plan["provenance"]["network_domains"]
    assert hosts <= set(domains)
    assert all(domains.count(host) == 1 for host in hosts)
    assert "additional.example.com" in domains
    assert not any("*" in host for host in domains)
    argument = next(
        value for value in plan["argv"] if value.startswith("permissions.hardcase.network.domains=")
    )
    rules = tomllib.loads("domains=" + argument.split("=", 1)[1])["domains"]
    assert all(rules[host] == "allow" for host in hosts)
    assert plan["argv"][:2] == ["/installed/codex", "sandbox"]


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1",
        "http://example.com:1234/v1",
        "http://127.0.0.1/v1",
        "http://user:secret@127.0.0.1:1234/v1",
        "http://127.0.0.1:1234/v1?token=secret",
        "http://127.0.0.1:1234/other",
        "http://127.0.0.1:invalid/v1",
    ],
)
def test_adapter_requires_local_scoped_gateway_proxy(installed, url):
    with pytest.raises(ValueError):
        build(gateway_base_url=url)


def test_build_is_dry_and_rejects_uncontained_configuration(installed, monkeypatch):
    monkeypatch.delenv("HARDCASE_GATEWAY_API_KEY", raising=False)
    build()
    with pytest.raises(ValueError, match="environment variable"):
        build(gateway_api_key_env="raw-secret-is-not-an-env-name")
    with pytest.raises(ValueError, match="effort"):
        opencode_adapter.build_opencode(MODEL, "xhigh", Path("/tmp/w"), "p", Path("/tmp/r"), {})
    monkeypatch.setattr(opencode_adapter.sys, "platform", "linux")
    with pytest.raises(ValueError, match="no unsandboxed fallback"):
        build()


def step(identity, *, reason="stop", cost=0.1, model=None):
    part = {
        "id": identity,
        "messageID": "message-1",
        "sessionID": "session-1",
        "type": "step-finish",
        "reason": reason,
        "tokens": {"input": 100, "output": 10, "reasoning": 5, "cache": {"read": 20, "write": 30}},
        "cost": cost,
    }
    if model is not None:
        part["modelID"] = model
    return {"type": "step_finish", "sessionID": "session-1", "part": part}


def test_cli_token_format_normalizes_cache_reasoning_and_dedups_without_trusting_cost():
    event = step("part-1")
    parsed = opencode_adapter.parse_opencode_events([event, copy.deepcopy(event)], MODEL)
    usage = parsed["usage"]
    assert parsed["completed"] is True
    assert parsed["session_id"] == "session-1"
    assert parsed["reported_models"] == []
    assert usage["input_tokens"] == 150
    assert usage["uncached_input_tokens"] == 100
    assert usage["cached_input_tokens"] == 20
    assert usage["cache_creation_input_tokens"] == 30
    assert usage["output_tokens"] == 15
    assert usage["reasoning_tokens"] == 5
    assert usage["total_tokens"] == 165
    assert usage["cost_usd"] is None
    assert usage["cost_source"] == "unknown"
    assert usage["harness_reported_cost_usd"] == 0.1
    assert usage["harness_cost_basis"] == "opencode_catalog_estimate"
    assert usage["request_usage_coverage"] == "complete"
    assert len(usage["request_usage"]) == 1


def test_distinct_steps_sum_but_tool_call_finish_is_not_terminal_success():
    events = [step("one", reason="tool-calls"), {"type": "step_start", "part": {"id": "two"}}]
    assert opencode_adapter.parse_opencode_events(events, MODEL)["completed"] is False
    parsed = opencode_adapter.parse_opencode_events([*events, step("two")], MODEL)
    assert parsed["completed"] is True
    assert parsed["usage"]["input_tokens"] == 300
    assert parsed["usage"]["output_tokens"] == 30
    assert parsed["usage"]["harness_reported_cost_usd"] == 0.2


def test_only_known_namespace_is_stripped_and_late_metadata_joins_without_mutating_trace():
    events = [
        step("one"),
        {
            "type": "message.updated",
            "properties": {
                "info": {
                    "id": "message-1",
                    "sessionID": "session-1",
                    "role": "assistant",
                    "modelID": "hardcase-gateway/" + MODEL,
                    "providerID": "hardcase-gateway",
                }
            },
        },
        step("two", model="other-gateway/" + MODEL),
    ]
    before = copy.deepcopy(events)
    parsed = opencode_adapter.parse_opencode_events(events, MODEL)
    assert parsed["reported_models"] == [MODEL, "other-gateway/" + MODEL]
    assert parsed["reported_providers"] == ["hardcase-gateway"]
    assert parsed["usage"]["model_usage"][MODEL]["input_tokens"] == 150
    assert parsed["usage"]["model_usage"]["other-gateway/" + MODEL]["input_tokens"] == 150
    assert events == before


def test_text_snapshots_replace_and_missing_usage_is_not_zero():
    parsed = opencode_adapter.parse_opencode_events(
        [
            {"type": "text", "part": {"id": "text-1", "text": "Partial"}},
            {"type": "text", "part": {"id": "text-1", "text": "Final"}},
        ],
        MODEL,
    )
    assert parsed["messages"] == [{"role": "assistant", "text": "Final"}]
    assert parsed["usage"]["input_tokens"] is None
    assert parsed["usage"]["cost_usd"] is None
    assert parsed["completed"] is False


def test_error_and_truncation_never_claim_success_and_retry_warning_is_retained():
    error = {
        "type": "error",
        "error": {"name": "APIError", "data": {"message": "Exact model is unavailable"}},
    }
    parsed = opencode_adapter.parse_opencode_events([step("one"), error], MODEL)
    assert parsed["completed"] is False
    assert parsed["error"] == "Exact model is unavailable"
    parsed = opencode_adapter.parse_opencode_events([error, step("one")], MODEL)
    assert parsed["completed"] is True
    assert parsed["error"] is None
    assert "Exact model is unavailable" in parsed["warnings"]
    assert (
        opencode_adapter.parse_opencode_events([step("one", reason="length")], MODEL)["completed"]
        is False
    )
    assert (
        opencode_adapter.parse_opencode_events(
            [{"type": "error", "error": "Full error text"}], MODEL
        )["error"]
        == "Full error text"
    )


@pytest.mark.parametrize("wrapped", [False, True])
def test_unknown_last_finish_reports_native_incompleteness_without_changing_usage(wrapped):
    event = step("one", reason="unknown", model=MODEL)
    if wrapped:
        event = {"type": "message.part.updated", "properties": {"part": event["part"]}}
    before = copy.deepcopy(event)
    parsed = opencode_adapter.parse_opencode_events([event], MODEL)
    assert parsed["completed"] is False
    assert parsed["error"] == (
        "OpenCode stream incomplete: last step finish reason is unknown; "
        "no clean terminal completion was reported."
    )
    assert parsed["error"] in parsed["warnings"]
    assert parsed["usage"]["input_tokens"] == 150
    assert parsed["usage"]["output_tokens"] == 15
    assert parsed["usage"]["cost_usd"] is None
    assert parsed["reported_models"] == [MODEL]
    assert event == before


@pytest.mark.parametrize("reason", ["stop", "end_turn"])
def test_later_clean_finish_recovers_unknown_but_later_unknown_does_not(reason):
    unknown, clean = step("one", reason="unknown"), step("two", reason=reason)
    recovered = opencode_adapter.parse_opencode_events([unknown, clean], MODEL)
    assert recovered["completed"] is True
    assert recovered["error"] is None
    assert recovered["usage"]["input_tokens"] == 300
    incomplete = opencode_adapter.parse_opencode_events([clean, unknown], MODEL)
    assert incomplete["completed"] is False
    assert "last step finish reason is unknown" in incomplete["error"]


@pytest.mark.parametrize("error_first", [False, True])
def test_unknown_finish_does_not_mask_native_error(error_first):
    unknown = step("one", reason="unknown")
    error = {"type": "session.error", "properties": {"error": {"message": "Upstream reset"}}}
    events = [error, unknown] if error_first else [unknown, error]
    parsed = opencode_adapter.parse_opencode_events(events, MODEL)
    assert parsed["completed"] is False
    assert parsed["error"] == "Upstream reset"


def test_malformed_events_and_catalog_zero_do_not_become_billable_zero():
    event = step("one", cost=0)
    event["part"]["tokens"] = {
        "input": True,
        "output": -1,
        "reasoning": math.nan,
        "cache": {"read": "2", "write": None},
    }
    event["part"]["messageID"] = []
    parsed = opencode_adapter.parse_opencode_events([None, [], "noise", {"type": []}, event], MODEL)
    assert parsed["usage"]["input_tokens"] is None
    assert parsed["usage"]["output_tokens"] is None
    assert parsed["usage"]["harness_reported_cost_usd"] == 0
    assert parsed["usage"]["cost_usd"] is None
    assert parsed["usage"]["request_usage_coverage"] == "partial"


def _context_plan(tmp_path, metadata, *, options=None):
    run_dir = tmp_path / "run"
    workspace = run_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (run_dir / "case.md").write_text(
        "---\n" + yaml.safe_dump(metadata) + "---\nPrompt mentions /unrelated/private-data.\n"
    )
    plan = opencode_adapter.build_opencode(
        MODEL,
        "max",
        workspace,
        "Read /unrelated/private-data too.",
        run_dir,
        {"gateway_base_url": "http://127.0.0.1:12345/v1", **(options or {})},
    )
    return plan, json.loads(plan["env"]["OPENCODE_CONFIG_CONTENT"])


def test_trusted_case_context_allows_one_external_read_root_only(installed, tmp_path):
    context = tmp_path / "read-only-reference"
    context.mkdir()
    plan, config = _context_plan(tmp_path, {"context_paths": [str(context)]})
    permission = config["permission"]
    assert permission["external_directory"] == {"*": "deny", f"{context}/*": "allow"}
    assert permission["edit"]["../*"] == "deny"
    assert str(context) not in permission["edit"]
    relative = os.path.relpath(context, tmp_path / "run" / "workspace")
    assert permission["edit"][relative + "/*"] == "deny"
    assert "/unrelated/private-data/*" not in permission["external_directory"]
    assert plan["provenance"]["read_only_context_dirs"] == [str(context)]
    assert plan["provenance"]["read_only_context_source"] == "case_snapshot"
    assert f'permissions.hardcase.filesystem={{{json.dumps(str(context))}="read"}}' in plan["argv"]
    assert "Do not work around a denied directory permission with Bash" in plan["argv"][-1]
    assert "--add-dir" not in plan["argv"]


def test_context_paths_expand_home_resolve_symlinks_and_deduplicate(installed, tmp_path):
    context = tmp_path / "reference"
    context.mkdir()
    link = tmp_path / "reference-alias"
    link.symlink_to(context, target_is_directory=True)
    plan, config = _context_plan(
        tmp_path, {"context_paths": [str(link), str(context), "~/hardcase-only-unit-context"]}
    )
    expanded = Path.home() / "hardcase-only-unit-context"
    assert plan["provenance"]["read_only_context_dirs"] == [str(context), str(expanded)]
    assert config["permission"]["external_directory"] == {
        "*": "deny",
        f"{context}/*": "allow",
        f"{expanded}/*": "allow",
    }


@pytest.mark.parametrize(
    "paths",
    [
        "/reference",
        [None],
        ["/reference/*"],
        ["relative/reference"],
        ["/"],
        ["/reference\nother"],
        ["/reference"] * 17,
    ],
)
def test_context_metadata_rejects_unbounded_broad_or_ambiguous_paths(installed, tmp_path, paths):
    with pytest.raises(ValueError):
        _context_plan(tmp_path, {"context_paths": paths})


def test_context_cannot_contain_the_task_workspace(installed, tmp_path):
    with pytest.raises(ValueError, match="contain the task workspace"):
        _context_plan(tmp_path, {"context_paths": [str(tmp_path)]})


def test_context_snapshot_is_bounded_and_cannot_be_a_symlink(installed, tmp_path):
    run_dir = tmp_path / "run"
    workspace = run_dir / "workspace"
    workspace.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("---\ncontext_paths: []\n---\n")
    case = run_dir / "case.md"
    case.symlink_to(outside)
    args = (
        MODEL,
        "max",
        workspace,
        "p",
        run_dir,
        {"gateway_base_url": "http://127.0.0.1:12345/v1"},
    )
    with pytest.raises(ValueError, match="symlink"):
        opencode_adapter.build_opencode(*args)
    case.unlink()
    case.write_text("---\ncontext_paths: []\n---\n" + "x" * (256 * 1024))
    with pytest.raises(ValueError, match="256 KiB"):
        opencode_adapter.build_opencode(*args)
    case.write_text("---\ncontext_paths: [\n---\n")
    with pytest.raises(ValueError, match="YAML"):
        opencode_adapter.build_opencode(*args)


def test_explicit_trusted_context_option_is_recorded_without_loading_snapshot(installed, tmp_path):
    context = tmp_path / "explicit-reference"
    plan = opencode_adapter.build_opencode(
        MODEL,
        "max",
        tmp_path / "workspace",
        "p",
        tmp_path / "missing-run",
        {"gateway_base_url": "http://127.0.0.1:12345/v1", "read_only_context_dirs": [str(context)]},
    )
    assert plan["provenance"]["read_only_context_dirs"] == [str(context)]
    assert plan["provenance"]["read_only_context_source"] == "explicit_options"
