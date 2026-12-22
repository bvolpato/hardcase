import json
import tomllib
from pathlib import Path

import pytest

from hc import harnesses


def test_agy_print_deadline_tracks_the_task_budget(monkeypatch, tmp_path):
    from hc.harnesses import build_invocation

    monkeypatch.setattr("hc.harnesses.find_binary", lambda _: "/bin/agy")
    result = build_invocation(
        "agy", "chosen-model", "high", tmp_path, "Task", tmp_path, {"timeout_seconds": 28800}
    )
    argv = result["argv"]
    assert argv[argv.index("--print-timeout") + 1] == "28800s"
    with pytest.raises(ValueError, match="timeout_seconds"):
        build_invocation(
            "agy", "chosen-model", "high", tmp_path, "Task", tmp_path, {"timeout_seconds": -1}
        )


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(harnesses, "find_binary", lambda name: f"/bin/{name}")


def invocation(harness, model="gpt-5.4", effort="high", **options):
    return harnesses.build_invocation(
        harness,
        model,
        effort,
        Path("/tmp/work space"),
        "Implement the task.",
        Path("/tmp/run space"),
        options,
    )


def test_codex_exact_model_effort_and_safe_permissions(installed):
    plan = invocation("codex", "gpt-6.2-astra", "xhigh")
    argv = plan["argv"]
    assert argv[argv.index("--model") + 1] == "gpt-6.2-astra"
    assert 'model_reasoning_effort="xhigh"' in argv
    assert 'review_model="gpt-6.2-astra"' in argv
    assert 'approval_policy="on-request"' in argv
    assert 'approvals_reviewer="auto_review"' in argv
    assert 'default_permissions="hardcase"' in argv
    assert 'permissions.hardcase.extends=":workspace"' in argv
    assert "--ignore-user-config" not in argv
    assert argv[argv.index("-C") + 1] == str(Path("/tmp/work space").resolve())
    assert argv[argv.index("--output-last-message") + 1] == str(
        Path("/tmp/run space/last-message.txt").resolve()
    )
    assert argv[-1] == "-"
    assert "Prefer the same model and effort" in plan["stdin"]
    assert "fail explicitly" not in plan["stdin"]
    assert "gpt-6.2-astra" in plan["stdin"]
    assert plan["provenance"]["model_audit"] == "not_audited"


def test_codex_custom_provider_routes_through_a_loopback_responses_router(installed, tmp_path):
    catalog = tmp_path / "models.json"
    catalog.write_text("{}")
    provider = {
        "id": "local-router",
        "name": "Local Router",
        "base_url": "http://127.0.0.1:11435/v1",
        "wire_api": "responses",
        "model_catalog_json": str(catalog),
        "model_context_window": 272000,
    }
    plan = invocation("codex", "local-router/model", "max", model_provider=provider)
    argv = plan["argv"]
    for value in (
        'model_provider="local-router"',
        'model_providers.local-router.base_url="http://127.0.0.1:11435/v1"',
        'model_providers.local-router.wire_api="responses"',
        f"model_catalog_json={json.dumps(str(catalog))}",
        "model_context_window=272000",
    ):
        assert value in argv
    assert argv[argv.index("--model") + 1] == "local-router/model"
    assert plan["provenance"]["model_provider"]["base_url"] == "http://127.0.0.1:11435/v1"
    for bad in (
        {"id": "openai", "base_url": "http://127.0.0.1:11435/v1"},
        {"id": "local-router", "base_url": "http://router.example.com/v1"},
        {"id": "local-router", "base_url": "http://127.0.0.1:11435/v1", "wire_api": "grpc"},
        {
            "id": "local-router",
            "base_url": "http://127.0.0.1:11435/v1",
            "model_catalog_json": "/missing",
        },
    ):
        with pytest.raises(ValueError, match="model_provider"):
            invocation("codex", "local-router/model", "max", model_provider=bad)


def test_codex_runs_without_the_operators_instructions_integrations_or_skills(
    installed, monkeypatch, tmp_path
):
    source = tmp_path / "operator-codex"
    for directory in ("rules", "memories", "skills/mine", "agents"):
        (source / directory).mkdir(parents=True)
    for name in ("auth.json", "AGENTS.md", "hooks.json"):
        (source / name).write_text(name)
    (source / "config.toml").write_text(
        'personality = "pragmatic"\n'
        'notify = ["say", "done"]\n'
        "max_concurrent_threads_per_session = 16\n"
        "[features]\nmulti_agent = true\nmemories = true\napps = true\n"
        '[mcp_servers.gitlab]\ncommand = "gitlab-mcp"\n'
        '[plugins."slack@openai-curated"]\nenabled = true\n'
        '[projects."/Users/operator"]\ntrust_level = "trusted"\n'
    )
    skill = tmp_path / "home" / ".agents" / "skills" / "suite" / "nested" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: nested\n---\n")
    monkeypatch.setenv("CODEX_HOME", str(source))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "episode").mkdir()
    (tmp_path / "run").mkdir()

    home = harnesses.prepare_codex_home(tmp_path / "episode", tmp_path / "run" / "codex-sessions")

    assert sorted(entry.name for entry in home.iterdir()) == [
        "auth.json",
        "config.toml",
        "sessions",
    ]
    assert (home / "auth.json").read_text() == "auth.json"
    # A private copy, so a trusted-project write cannot land in the operator's config.
    assert not (home / "config.toml").is_symlink()
    config = tomllib.loads((home / "config.toml").read_text())
    assert set(config) == {"max_concurrent_threads_per_session", "features"}
    assert config["features"]["multi_agent"] is True
    # Connectors come from the ChatGPT login, so switching plugins off is what removes Slack.
    for feature in ("apps", "plugins", "remote_plugin", "memories", "computer_use", "browser_use"):
        assert config["features"][feature] is False
    (home / "sessions" / "rollout.jsonl").write_text("{}")
    assert (tmp_path / "run" / "codex-sessions" / "rollout.jsonl").is_file()
    argv = invocation("codex", "gpt-5.4", "max")["argv"]
    assert f"skills.config=[{{path={json.dumps(str(skill.resolve()))},enabled=false}}]" in argv


def test_codex_config_strings_survive_emoji_and_control_characters():
    # JSON escapes emoji as surrogate pairs, which TOML rejects, and TOML also requires DEL escaped.
    config = {"agents": {"reviewer 🤖": {"description": "checks 🤖 output\x7f\n"}}}
    assert tomllib.loads(harnesses._toml(config)) == config


def test_codex_host_tool_runs_skip_the_login_shell_so_broker_shims_come_first(installed):
    plain = invocation("codex", "gpt-5.4", "max")["argv"]
    broker = {"tools": ["blender"], "loopback": ["127.0.0.1:1", "localhost:1"]}
    brokered = invocation("codex", "gpt-5.4", "max", host_tool_broker=broker)["argv"]
    assert "allow_login_shell=false" not in plain
    assert brokered[brokered.index("allow_login_shell=false") - 1] == "-c"
    shimmed = invocation("codex", "gpt-5.4", "max", path_shims=True)["argv"]
    assert "allow_login_shell=false" in shimmed


def test_claude_pins_main_and_helper_models_without_fallback(installed):
    plan = invocation("claude-code", "claude-opus-5-5", "xhigh")
    argv = plan["argv"]
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert argv[argv.index("--effort") + 1] == "xhigh"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--fallback-model" not in argv
    assert argv[-2] == "--"
    assert "sandbox" in argv[argv.index("--settings") + 1]
    for key in (
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL",
    ):
        assert plan["env"][key] == "claude-opus-5-5"
    assert plan["env"]["CLAUDE_CODE_EFFORT_LEVEL"] == "xhigh"


def test_claude_native_capacity_retries_are_recorded_and_kept_out_of_the_model_pins(installed):
    plan = invocation("claude", "claude-opus-5-5", "xhigh")
    expected_retry_env = {"CLAUDE_CODE_RETRY_WATCHDOG": "1", "CLAUDE_CODE_MAX_RETRIES": "15"}
    assert {key: plan["env"][key] for key in expected_retry_env} == expected_retry_env
    retry = plan["provenance"]["retry_policy"]
    assert retry["env"] == expected_retry_env
    assert retry["mechanism"] == "native_claude_watchdog"
    assert retry["capacity_errors"] == [429, 529]
    assert retry["capacity_bound"] == "hardcase_case_deadline"
    assert retry["other_transient_max_retries"] == 15
    assert retry["spend_credit_caps"] == "native_fail_fast"
    assert "CLAUDE_CODE_RETRY_WATCHDOG" not in plan["provenance"]["model_env_pins"]


def test_agy_rejects_unsupported_effort_instead_of_downgrading(installed):
    with pytest.raises(ValueError, match="does not support effort 'xhigh'"):
        invocation("agy", effort="xhigh")
    plan = invocation("agy", effort="high")
    assert "--sandbox" in plan["argv"]
    assert plan["argv"][plan["argv"].index("--mode") + 1] == "accept-edits"


def test_agy_vertex_route_runs_in_the_outer_sandbox_without_operator_access(installed):
    plan = invocation("agy", "google/gemini-4-carbon", "high", vertex_project="my-project")
    argv = plan["argv"]
    # macOS cannot nest sandboxes, so agy's own must stay off.
    assert argv[1] == "sandbox"
    assert "--sandbox" not in argv
    hidden = next(item for item in argv if item.startswith("permissions.hardcase.filesystem="))
    assert '.config/gcloud"="none"' in hidden and '.ssh"="none"' in hidden
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["permissions"]["deny"] == ["read_url(*)", "execute_url(*)"]
    assert plan["provenance"]["sandbox"] == "codex_workspace_profile"
    assert "GEMINI_API_KEY" in plan["provenance"]["forwarded_environment_names"]


def test_agy_vertex_route_requires_a_google_model(installed):
    with pytest.raises(ValueError, match="google/<model>"):
        invocation("agy", "carbon", "high", vertex_project="my-project")


def test_cursor_uses_bracket_effort_preserving_other_parameters(installed):
    plan = invocation("cursor-agent", "exact-model[context=1m,fast=false]", "xhigh")
    assert (
        plan["argv"][plan["argv"].index("--model") + 1]
        == "exact-model[context=1m,fast=false,effort=xhigh]"
    )
    assert plan["argv"][plan["argv"].index("--sandbox") + 1] == "enabled"
    assert "--force" not in plan["argv"]
    same = invocation("cursor", "exact-model[effort=high]", "high")
    assert same["argv"][same["argv"].index("--model") + 1] == "exact-model[effort=high]"
    with pytest.raises(ValueError, match="conflicts"):
        invocation("cursor", "exact-model[effort=low]", "high")


def test_missing_executable_fails_before_launch(monkeypatch):
    monkeypatch.setattr(harnesses, "find_binary", lambda name: None)
    with pytest.raises(ValueError, match="not installed"):
        invocation("codex")
    descriptors = {item["id"]: item for item in harnesses.describe_harnesses()}
    assert descriptors["codex"]["installed"] is False
    assert descriptors["custom"]["installed"] is True


def test_custom_argv_interpolation_is_not_shell_expansion():
    command = [
        "wrapper",
        "--model",
        "{model}",
        "--effort={effort}",
        '--json={"a":1}',
        "{workspace}",
    ]
    plan = invocation(
        "custom",
        "literal; $(no-command)",
        "xhigh",
        command=command,
        env={"EXTRA": "value", "HC_MODEL": "wrong"},
    )
    assert plan["argv"] == [
        "wrapper",
        "--model",
        "literal; $(no-command)",
        "--effort=xhigh",
        '--json={"a":1}',
        str(Path("/tmp/work space").resolve()),
    ]
    assert plan["env"]["HC_MODEL"] == "literal; $(no-command)"
    assert plan["env"]["HC_EFFORT"] == "xhigh"
    assert plan["env"]["EXTRA"] == "value"
    assert plan["stdin"].endswith("Implement the task.")
    assert command[2] == "{model}"


def test_custom_prompt_placeholder_prevents_double_stdin():
    plan = invocation("custom", command=["wrapper", "{prompt}"])
    assert plan["stdin"] is None
    assert "gpt-5.4" in plan["argv"][1]


@pytest.mark.parametrize(
    "command",
    [
        "wrapper --model x",
        [],
        [""],
        [1],
        ["wrapper", "--dangerously-skip-permissions"],
        ["wrapper", "--sandbox=disabled"],
        ["wrapper", "--sandbox", "disabled"],
        ["wrapper", "--force"],
    ],
)
def test_custom_rejects_invalid_or_permission_bypass_commands(command):
    with pytest.raises(ValueError):
        invocation("custom", command=command)


def test_claude_long_context_reaches_the_cli_but_not_the_model_identity(installed):
    model = "claude-opus-5-5"
    plan = invocation("claude", model, "xhigh", context_window="1m")
    argv = plan["argv"]
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5[1m]"
    # A subagent must not fall back to the short context.
    assert plan["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "claude-opus-5-5[1m]"
    assert plan["provenance"]["requested_model"] == model
    assert plan["provenance"]["cli_model"] == "claude-opus-5-5[1m]"
    assert plan["provenance"]["context_window"] == "1m"
    with pytest.raises(ValueError, match="context_window"):
        invocation("claude", model, "xhigh", context_window="2m")


def test_grok_invocation_pins_model_effort_sandbox_and_stream_json(installed):
    plan = invocation("grok", "grok-4.7", "xhigh")
    argv = plan["argv"]
    assert argv[argv.index("--model") + 1] == "grok-4.7"
    assert argv[argv.index("--reasoning-effort") + 1] == "xhigh"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--sandbox") + 1] == "enabled"
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert "--no-memory" in argv
    assert "--no-plan" in argv
    assert "--no-subagents" in argv
    assert "--verbatim" in argv
    assert "grok-4.7" in argv[argv.index("-p") + 1]
    assert plan["stdin"] is None
    assert plan["provenance"]["sandbox"] == "enabled"
    with pytest.raises(ValueError, match="does not support effort"):
        invocation("grok", "grok-4.7", "max")


def test_claude_scoped_network_keeps_filesystem_and_fail_closed_controls(installed):
    plan = invocation("claude", network_domains=["api.example.org", "docs.example.org"])
    settings = json.loads(plan["argv"][plan["argv"].index("--settings") + 1])
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["filesystem"]["disabled"] is False
    assert sandbox["autoAllowBashIfSandboxed"] is True
    assert sandbox["network"]["strictAllowlist"] is True
    assert sandbox["network"]["allowLocalBinding"] is True
    assert "pypi.org" in sandbox["network"]["allowedDomains"]
    assert "api.example.org" in sandbox["network"]["allowedDomains"]
    assert "*" not in sandbox["network"]["allowedDomains"]
    default = invocation("claude")
    assert "api.example.org" not in default["provenance"]["network_domains"]


def test_claude_host_tools_allow_only_their_loopback_broker_and_commands(installed):
    broker = {"tools": ["blender"], "loopback": ["127.0.0.1:43123", "localhost:43123"]}
    settings = json.loads(
        (plan := invocation("claude", host_tool_broker=broker))["argv"][
            plan["argv"].index("--settings") + 1
        ]
    )
    assert settings["permissions"]["allow"][-1] == "Bash(blender *)"
    assert settings["sandbox"]["network"]["allowedDomains"][-2:] == broker["loopback"]
    assert settings["sandbox"]["allowUnsandboxedCommands"] is False
    assert "127.0.0.1:43123" not in plan["provenance"]["network_domains"]
    default = invocation("claude")
    allowed = json.loads(default["argv"][default["argv"].index("--settings") + 1])["permissions"]
    assert "Bash(blender *)" not in allowed["allow"]
    assert "Bash(uv *)" in allowed["allow"]


def test_codex_network_uses_boolean_feature_and_quoted_domain_table(installed):
    plan = invocation("codex", network_domains=["api.example.org"])
    argv = plan["argv"]
    assert "features.network_proxy=true" in argv
    assert 'permissions.hardcase.network.mode="full"' in argv
    assert 'permissions.hardcase.network.proxy_url="http://127.0.0.1:0"' in argv
    assert 'permissions.hardcase.network.socks_url="socks5://127.0.0.1:0"' in argv
    table = next(arg for arg in argv if arg.startswith("permissions.hardcase.network.domains="))
    assert '"pypi.org"="allow"' in table
    assert '"api.example.org"="allow"' in table
    assert '"*"' not in table
    assert "--approve-for-me" not in argv
    assert "--sandbox" not in argv


@pytest.mark.parametrize(
    "domains",
    [
        ["*"],
        ["*.example.com"],
        ["https://pypi.org"],
        ["pypi.org/path"],
        ["pypi.org:443"],
        ["bad..example"],
        [None],
        "pypi.org",
    ],
)
def test_network_domain_configuration_rejects_broad_or_invalid_rules(installed, domains):
    with pytest.raises(ValueError, match=r"[Nn]etwork"):
        invocation("codex", network_domains=domains)


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_rust_dependency_hosts_are_exact_default_network_allowances(installed, harness):
    hosts = {
        "crates.io",
        "index.crates.io",
        "static.crates.io",
        "static.rust-lang.org",
        "doc.rust-lang.org",
    }
    plan = invocation(harness, network_domains=["crates.io", "additional.example.com"])
    domains = plan["provenance"]["network_domains"]
    assert hosts <= set(domains)
    assert all(domains.count(host) == 1 for host in hosts)
    assert "additional.example.com" in domains
    assert not any("*" in host for host in domains)
    if harness == "claude":
        settings = json.loads(plan["argv"][plan["argv"].index("--settings") + 1])
        assert hosts <= set(settings["sandbox"]["network"]["allowedDomains"])
        assert settings["sandbox"]["network"]["strictAllowlist"] is True
    else:
        import tomllib

        argument = next(
            value
            for value in plan["argv"]
            if value.startswith("permissions.hardcase.network.domains=")
        )
        rules = tomllib.loads("domains=" + argument.split("=", 1)[1])["domains"]
        assert all(rules[host] == "allow" for host in hosts)
        assert "*" not in rules
