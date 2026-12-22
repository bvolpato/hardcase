"""Safe argv construction for each harness CLI.

No adapter launches a process here. The runner supplies cwd=workspace and merges the
returned environment overrides. What a harness reported afterwards is read in
``telemetry``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .schema import valid_timeout

_SPECS = {
    "grok": {
        "name": "Grok CLI",
        "efforts": ["low", "medium", "high", "xhigh"],
        "notes": "Exact model and reasoning effort via Grok CLI in headless stream-json mode with sandbox enabled.",
    },
    "codex": {
        "name": "Codex",
        "efforts": ["minimal", "low", "medium", "high", "xhigh", "max", "ultra"],
        "notes": "Exact model/config effort. Workspace-write with automatic approval review. Cost may be unavailable.",
    },
    "claude": {
        "name": "Claude Code",
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "notes": "Exact model/effort with helper-model environment pins. Final result usage and reported cost are authoritative.",
    },
    "agy": {
        "name": "Antigravity (agy)",
        "efforts": ["low", "medium", "high", "max"],
        "notes": "xhigh is rejected, not downgraded. options.vertex_project routes a google/<model> through a per-run Vertex AI bridge in the outer workspace sandbox.",
    },
    "cursor-agent": {
        "name": "Cursor Agent",
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "notes": "Effort uses the model's [effort=...] override. The provider validates support. Sandbox and auto-review enabled.",
    },
    "custom": {
        "name": "Custom command",
        "efforts": ["minimal", "low", "medium", "high", "xhigh", "max", "ultra"],
        "notes": "Explicit argv only, never shell=True. Wrapper must honor HC_MODEL/HC_EFFORT and emit JSONL usage/result events.",
    },
    "opencode": {
        "name": "OpenCode",
        "efforts": ["low", "high", "max"],
        "notes": "Per-run OpenAI-compatible gateway, pinned primary/helper models, and an outer workspace sandbox.",
    },
}


_ALIASES = {"claude-code": "claude", "cursor": "cursor-agent", "antigravity": "agy"}


_BYPASS_FLAGS = {
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-bypass-hook-trust",
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--yolo",
    "--force",
    "--approve-mcps",
}


_PUBLIC_NETWORK_DOMAINS = (
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "registry.yarnpkg.com",
    "crates.io",
    "index.crates.io",
    "static.crates.io",
    "static.rust-lang.org",
    "doc.rust-lang.org",
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "github-releases.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "docs.python.org",
    "developer.mozilla.org",
    "react.dev",
    "vite.dev",
    "nextjs.org",
    "tailwindcss.com",
    "textual.textualize.io",
    "cdn.jsdelivr.net",
    "unpkg.com",
    "cdnjs.cloudflare.com",
)


_LOOPBACK_NETWORK_DOMAINS = ("localhost", "127.0.0.1", "[::1]")


# Everything a harness in the outer sandbox gets from the host, besides its own settings.
OUTER_SANDBOX_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
    "TERM",
    "COLORTERM",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
    "UV_CACHE_DIR",
    "PYTHONPATH",
    "PORT",
    "HARDCASE_PORT",
    "HARDCASE_RUN_ID",
    "HARDCASE_WORKSPACE",
    "GH_CONFIG_DIR",
)


def network_domains(options: dict) -> list[str]:
    """Add explicit per-case hosts to public dependency/docs hosts, never '*'."""
    extra = options.get("network_domains", [])
    if not isinstance(extra, list) or len(extra) > 128:
        raise ValueError("options.network_domains must be a list of at most 128 exact hostnames")
    domains = list(_PUBLIC_NETWORK_DOMAINS) + list(_LOOPBACK_NETWORK_DOMAINS)
    for domain in extra:
        if (
            not isinstance(domain, str)
            or len(domain) > 253
            or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", domain)
            or any(
                not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                for label in domain.split(".")
            )
        ):
            raise ValueError(
                "Network domains must be exact hostnames without schemes, paths, ports, or wildcards"
            )
        domain = domain.lower()
        if domain not in domains:
            domains.append(domain)
    return domains


def codex_network_config(domains: list[str]) -> list[str]:
    # 0.150.1 supports a boolean network_proxy feature plus profile policy, but
    # rejects the newer feature-table syntax. One inline table also avoids its
    # dotted CLI-key parser splitting quoted domain names at their dots.
    domain_table = "{" + ",".join(f'{json.dumps(domain)}="allow"' for domain in domains) + "}"
    values = [
        "features.network_proxy=true",
        'default_permissions="hardcase"',
        'permissions.hardcase.extends=":workspace"',
        "permissions.hardcase.network.enabled=true",
        'permissions.hardcase.network.mode="full"',
        'permissions.hardcase.network.proxy_url="http://127.0.0.1:0"',
        'permissions.hardcase.network.socks_url="socks5://127.0.0.1:0"',
        "permissions.hardcase.network.allow_local_binding=true",
        f"permissions.hardcase.network.domains={domain_table}",
    ]
    return [argument for value in values for argument in ("-c", value)]


def outer_sandbox_argv(
    codex: str,
    workspace: Path,
    domains: list[str],
    forwarded_names: list[str],
    context_permissions: list[str] | None = None,
) -> list[str]:
    """Run a harness in Codex's non-LLM OS sandbox with exact hosts and loopback access."""
    return [
        codex,
        "sandbox",
        *codex_network_config(domains),
        *(context_permissions or []),
        "-c",
        'shell_environment_policy.inherit="all"',
        "-c",
        "shell_environment_policy.ignore_default_excludes=true",
        "-c",
        "shell_environment_policy.include_only=" + json.dumps(forwarded_names),
        "-P",
        "hardcase",
        "--include-managed-config",
        "-C",
        str(workspace),
        "--",
    ]


# Login, provider/sandbox config, and exec-policy rules. The operator's AGENTS.md, memories,
# skills, hooks, and agents stay out, or Codex adds them to every benchmark prompt.
# Capacity settings carry over from the operator's config. Integrations and preferences do not: MCP
# servers, plugins, hooks, rules, memories, notify, personality, and trusted projects would give an
# evaluated model the operator's accounts, approvals, and instructions.
_CODEX_KEPT_SETTINGS = ("service_tier", "max_concurrent_threads_per_session", "agents", "features")


# Account connectors load from the ChatGPT login even without config entries, and the browser and
# computer-use features drive the operator's own signed-in browser and desktop.
_CODEX_DISABLED_FEATURES = (
    "apps",
    "plugins",
    "remote_plugin",
    "hooks",
    "memories",
    "image_generation",
    "computer_use",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "in_app_browser",
)


def _toml_scalar(value: Any) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    return None


def _toml_string(value: str) -> str:
    # JSON escapes characters outside the Basic Multilingual Plane as surrogate pairs, which TOML
    # rejects, so non-ASCII text stays literal. TOML also requires DEL to be escaped.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml(config: dict) -> str:
    """Serialize nested tables of scalars; other values are dropped, never guessed."""
    lines: list[str] = []

    def table(prefix: str | None, values: dict) -> None:
        scalars = [(key, _toml_scalar(value)) for key, value in values.items()]
        scalars = [(key, text) for key, text in scalars if text is not None]
        if prefix is not None and scalars:
            lines.append(f"[{prefix}]")
        lines.extend(f"{_toml_string(key)} = {text}" for key, text in scalars)
        for key, value in values.items():
            if isinstance(value, dict):
                name = _toml_string(key)
                table(name if prefix is None else f"{prefix}.{name}", value)

    table(None, config)
    return "\n".join(lines) + "\n"


def _codex_config(source: Path) -> str:
    try:
        personal = tomllib.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        personal = {}
    config = {key: personal[key] for key in _CODEX_KEPT_SETTINGS if key in personal}
    features = config.get("features") if isinstance(config.get("features"), dict) else {}
    config["features"] = {**features, **dict.fromkeys(_CODEX_DISABLED_FEATURES, False)}
    return _toml(config)


def prepare_codex_home(root: Path, sessions: Path) -> Path:
    source = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    home = root / "codex-home"
    home.mkdir(mode=0o700)
    if (source / "auth.json").exists():
        (home / "auth.json").symlink_to(source / "auth.json")
    # A copy, not a link: Codex writes trusted projects into its config file.
    config = home / "config.toml"
    config.write_text(_codex_config(source / "config.toml"), encoding="utf-8")
    config.chmod(0o600)
    # Rollouts stay with the run. Linking the shared folder makes Codex index every past session.
    sessions.mkdir(exist_ok=True)
    (home / "sessions").symlink_to(sessions, target_is_directory=True)
    return home


def _codex_personal_skill_overrides() -> list[str]:
    # Codex loads $HOME/.agents/skills whatever CODEX_HOME is, so each personal skill is disabled.
    root = Path.home() / ".agents" / "skills"
    paths = (
        sorted({str(path.resolve()) for path in root.resolve().rglob("SKILL.md")})
        if root.is_dir()
        else []
    )
    if not paths:
        return []
    entries = ",".join(f"{{path={json.dumps(path)},enabled=false}}" for path in paths)
    return ["-c", f"skills.config=[{entries}]"]


_PROVIDER_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _codex_provider_config(provider: Any) -> tuple[list[str], dict]:
    """Codex overrides for a custom model provider, such as a local router."""
    if not isinstance(provider, dict):
        raise ValueError("options.model_provider must be a mapping")
    provider_id = provider.get("id")
    if (
        not isinstance(provider_id, str)
        or not _PROVIDER_ID.fullmatch(provider_id)
        or provider_id == "openai"
    ):
        raise ValueError("options.model_provider.id must be a simple custom provider name")
    base_url = provider.get("base_url")
    parsed = urlsplit(base_url) if isinstance(base_url, str) else None
    if (
        parsed is None
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        # Plain HTTP is only acceptable for a router on this machine.
        or (parsed.scheme == "http" and parsed.hostname not in _LOOPBACK_HOSTS)
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "options.model_provider.base_url must be HTTPS, or HTTP on loopback, without credentials"
        )
    wire_api = provider.get("wire_api", "responses")
    if wire_api not in {"responses", "chat"}:
        raise ValueError("options.model_provider.wire_api must be responses or chat")
    name = provider.get("name", provider_id)
    if not isinstance(name, str) or not name or len(name) > 100:
        raise ValueError("options.model_provider.name must be a short string")
    values = [
        f"model_provider={json.dumps(provider_id)}",
        f"model_providers.{provider_id}.name={json.dumps(name)}",
        f"model_providers.{provider_id}.base_url={json.dumps(base_url)}",
        f"model_providers.{provider_id}.wire_api={json.dumps(wire_api)}",
    ]
    catalog = provider.get("model_catalog_json")
    catalog_path = None
    if catalog is not None:
        catalog_path = Path(str(catalog)).expanduser()
        if not catalog_path.is_file():
            raise ValueError("options.model_provider.model_catalog_json must name an existing file")
        values.append(f"model_catalog_json={json.dumps(str(catalog_path))}")
    context = provider.get("model_context_window")
    if context is not None:
        if isinstance(context, bool) or not isinstance(context, int) or context <= 0:
            raise ValueError(
                "options.model_provider.model_context_window must be a positive integer"
            )
        values.append(f"model_context_window={context}")
    provenance = {
        "id": provider_id,
        "name": name,
        "base_url": base_url,
        "wire_api": wire_api,
        "model_catalog_json": str(catalog_path) if catalog_path else None,
        "model_context_window": context,
    }
    return [argument for value in values for argument in ("-c", value)], provenance


# Package managers whose network use is already limited to the exact-host allowlist. Claude
# Code asks for approval on them (for example `uv run --with` and `uv pip install`), and a
# non-interactive run cannot answer, so the agent stalls. Only commands that start with these
# names are pre-approved, and the sandbox still confines files and network.
_CLAUDE_PACKAGE_TOOLS = ("uv", "pnpm", "npm", "yarn", "cargo")


def _claude_settings(domains: list[str], broker: dict | None) -> dict:
    settings = {
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"disabled": False},
            "network": {
                "allowedDomains": domains,
                "strictAllowlist": True,
                "allowLocalBinding": True,
            },
        }
    }
    allowed = [*_CLAUDE_PACKAGE_TOOLS]
    if broker:
        # Host tool shims must reach the run's loopback broker. Allow only that port and
        # only the declared tool names; every other command stays sandbox-gated.
        settings["sandbox"]["network"]["allowedDomains"] = [*domains, *broker["loopback"]]
        allowed += broker["tools"]
    settings["permissions"] = {"allow": [f"Bash({tool} *)" for tool in allowed]}
    return settings


CLAUDE_LONG_CONTEXT = "1m"


def claude_cli_model(model: str) -> str:
    """Claude Code's name for ``model`` with the long-context setting."""
    return f"{model}[{CLAUDE_LONG_CONTEXT}]"


def canonical_harness(harness: str) -> str:
    value = _ALIASES.get(harness, harness)
    if value not in _SPECS:
        raise ValueError(f"Unknown harness: {harness}")
    return value


def find_binary(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    if name == "grok":
        grok_bin = Path.home() / ".grok" / "bin" / "grok"
        if grok_bin.is_file() and os.access(grok_bin, os.X_OK):
            return str(grok_bin)
    shim = Path.home() / ".omnisession" / "shims" / name
    return str(shim) if shim.is_file() and os.access(shim, os.X_OK) else None


def describe_harnesses() -> list[dict]:
    """Inspect executable availability without running CLIs or querying accounts."""
    result = []
    for name, spec in _SPECS.items():
        binary = None if name == "custom" else find_binary(name)
        result.append(
            {
                "id": name,
                "name": spec["name"],
                "installed": name == "custom" or binary is not None,
                "binary": binary,
                "efforts": list(spec["efforts"]),
                "supports_usage": True,
                "notes": spec["notes"],
                "aliases": [alias for alias, target in _ALIASES.items() if target == name],
            }
        )
    return result


def _cursor_model(model: str, effort: str) -> str:
    match = re.fullmatch(r"([^\[\]]+)(?:\[([^\[\]]*)\])?", model)
    if not match:
        raise ValueError("Invalid Cursor model override syntax")
    fields = [field.strip() for field in (match.group(2) or "").split(",") if field.strip()]
    efforts = [field.split("=", 1)[1].strip() for field in fields if re.match(r"effort\s*=", field)]
    if len(efforts) > 1 or (efforts and efforts[0] != effort):
        raise ValueError("Cursor model effort override conflicts with the requested effort")
    if not efforts:
        fields.append(f"effort={effort}")
    return f"{match.group(1)}[{','.join(fields)}]"


# Unreadable in the outer sandbox: SSH keys and the source of the bridge's credential.
AGY_HIDDEN_PATHS = (".ssh", ".config/gcloud")


def _toml_inline(table: dict[str, str]) -> str:
    return (
        "{"
        + ",".join(f"{json.dumps(key)}={json.dumps(value)}" for key, value in table.items())
        + "}"
    )


def _agy_vertex_settings(model: str, project: Any) -> dict:
    """Settings for a model that agy reaches through the run's Vertex AI bridge."""
    if not isinstance(project, str) or not project:
        raise ValueError("options.vertex_project must be a Google Cloud project ID")
    if not model.startswith("google/") or model == "google/":
        raise ValueError("options.vertex_project requires a google/<model> model")
    return {
        "toolPermission": "always-proceed",
        # A rule that asks in print mode is a denial, and a denial ends the turn. The outer OS
        # sandbox confines files and network, so a blocked command is an ordinary tool error.
        # agy's own browser could open a window on the operator's screen, so runs use the managed
        # browser over CDP. read_url also covers navigation, and curl still reaches allowed hosts.
        "permissions": {
            "allow": ["command(*)", "read_file(*)", "write_file(*)"],
            "deny": ["read_url(*)", "execute_url(*)"],
        },
        "enableTerminalSandbox": False,
        # agy reads custom models only in Gemini API mode.
        "modelProvider": "gemini",
        "customModelsConfig": {
            "customModels": {
                model: {
                    "modelName": f"gemini-api://{model.removeprefix('google/')}",
                    "label": model,
                    "maxTokens": 1048576,
                }
            }
        },
    }


def build_invocation(
    harness: str,
    model: str,
    effort: str,
    workspace: Path,
    prompt: str,
    run_dir: Path,
    options: dict | None = None,
) -> dict:
    """Return an argv/env/stdin plan. Authentication and base routes are inherited.

    Custom commands accept ``options.command`` as a string array. Known literal
    placeholders are {model}, {effort}, {workspace}, {run_dir}, and {prompt}.
    Other braces are left untouched, so JSON and code arguments remain valid.
    Without a {prompt} placeholder, the full prompt is delivered on stdin.
    """
    harness = canonical_harness(harness)
    options = options or {}
    if harness == "opencode":
        from .opencode_adapter import build_opencode

        return build_opencode(model, effort, workspace, prompt, run_dir, options)
    if not isinstance(model, str) or not model.strip() or model != model.strip() or "\x00" in model:
        raise ValueError("A nonempty exact model name is required")
    if effort not in _SPECS[harness]["efforts"]:
        raise ValueError(
            f"{harness} does not support effort {effort!r}; supported: {', '.join(_SPECS[harness]['efforts'])}"
        )
    workspace, run_dir = Path(workspace).resolve(), Path(run_dir).resolve()
    policy = (
        # A suggestion, not an identity check: models whose system prompt names another model
        # refused whole tasks under "use exactly X ... fail explicitly". The CLI already pins the model.
        f"Hardcase selected {model} at reasoning effort {effort} for this run. "
        "Prefer the same model and effort for any subagent or delegated executor. "
        "Do not call another LLM through a tool, API, CLI, MCP server, or fallback. "
        "Do not relax permissions or disable a sandbox.\n\n"
    )
    full_prompt = policy + prompt
    env: dict[str, str] = {}
    stdin = None
    provenance = {
        "requested_model": model,
        "requested_effort": effort,
        "model_enforcement": "cli_selection_and_prompt_constraint",
        "subagent_enforcement": "prompt_only",
        "model_audit": "not_audited",
        "fallback_enabled": False,
        "limitations": [
            "CLI configuration and a prompt constraint do not prove the models used by hidden helper calls or external tools.",
            "Reported models are telemetry observations, not an exhaustive provider audit.",
        ],
    }
    if harness == "custom":
        command = options.get("command", options.get("argv"))
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and "\x00" not in arg for arg in command)
        ):
            raise ValueError("Custom options.command must be a nonempty argv array of strings")
        if not command[0]:
            raise ValueError("Custom command executable cannot be empty")
        replacements = {
            "model": model,
            "effort": effort,
            "workspace": str(workspace),
            "run_dir": str(run_dir),
            "prompt": full_prompt,
        }
        pattern = re.compile(r"\{(model|effort|workspace|run_dir|prompt)\}")
        argv = [pattern.sub(lambda match: replacements[match.group(1)], arg) for arg in command]
        for index, arg in enumerate(argv):
            flag = arg.split("=", 1)[0]
            if flag in _BYPASS_FLAGS or arg in {
                "danger-full-access",
                "bypassPermissions",
            }:
                raise ValueError(f"Permission-bypass argument is not allowed: {arg}")
            if flag == "--sandbox" and (
                arg.endswith("=disabled")
                or (index + 1 < len(argv) and argv[index + 1] == "disabled")
            ):
                raise ValueError("Disabling the sandbox is not allowed")
        custom_env = options.get("env", {})
        if not isinstance(custom_env, dict) or not all(
            isinstance(key, str)
            and key
            and "=" not in key
            and "\x00" not in key
            and isinstance(value, str)
            and "\x00" not in value
            for key, value in custom_env.items()
        ):
            raise ValueError("Custom options.env must map valid environment names to strings")
        env.update(custom_env)
        env.update(
            HC_MODEL=model,
            HC_EFFORT=effort,
            HC_WORKSPACE=str(workspace),
            HC_RUN_DIR=str(run_dir),
        )
        stdin = None if any("{prompt}" in arg for arg in command) else full_prompt
        provenance.update(
            model_enforcement="wrapper_env_and_prompt_constraint",
            model_placeholders=[
                key for key in ("model", "effort") if any("{" + key + "}" in arg for arg in command)
            ],
            sandbox="custom_wrapper_responsibility",
        )
    else:
        binary = find_binary(harness)
        if binary is None:
            raise ValueError(f"Harness executable is not installed: {harness}")
        domains = network_domains(options) if harness in {"codex", "claude", "agy"} else []
        if harness == "codex":
            provider_arguments, provider_provenance = (
                _codex_provider_config(options["model_provider"])
                if "model_provider" in options
                else ([], None)
            )
            argv = [
                binary,
                "exec",
                "--json",
                "--model",
                model,
                "-c",
                f"model_reasoning_effort={json.dumps(effort)}",
                "-c",
                f"review_model={json.dumps(model)}",
                *provider_arguments,
                *_codex_personal_skill_overrides(),
                # A login shell re-sources the operator's profile, which puts ~/.local/bin and Homebrew
                # ahead of Hardcase's PATH shims, so a brokered host tool could run unguarded.
                *(
                    ["-c", "allow_login_shell=false"]
                    if options.get("host_tool_broker") or options.get("path_shims")
                    else []
                ),
                "-c",
                'approval_policy="on-request"',
                "-c",
                'approvals_reviewer="auto_review"',
                *codex_network_config(domains),
                "-C",
                str(workspace),
                "--output-last-message",
                str(run_dir / "last-message.txt"),
                "-",
            ]
            stdin = full_prompt
            provenance.update(
                sandbox="workspace-write",
                model_config_pins={"model": model, "review_model": model},
                permission_profile="hardcase",
                network_domains=domains,
                network_policy="limited_exact_hosts_with_proxy",
                local_binding=True,
                operator_instructions="excluded",
            )
            if provider_provenance:
                provenance["model_provider"] = provider_provenance
                provenance["limitations"].append(
                    "A custom model provider chooses physical models itself; Hardcase pins only the "
                    "requested route, not the models it calls."
                )
            provenance["limitations"].append(
                "Automatic approval review may use a service-controlled classifier model."
            )
        elif harness == "grok":
            argv = [
                binary,
                "--model",
                model,
                "--reasoning-effort",
                effort,
                "--cwd",
                str(workspace),
                "--output-format",
                "stream-json",
                "--sandbox",
                "enabled",
                "--permission-mode",
                "auto",
                "--no-memory",
                "--no-plan",
                "--no-subagents",
                "--verbatim",
                "-p",
                full_prompt,
            ]
            provenance.update(
                sandbox="enabled",
                permission_mode="auto",
                memory="disabled",
                subagents="disabled",
            )
        elif harness == "claude":
            # "[1m]" is a Claude Code context setting on the same model, not another model.
            context_window = options.get("context_window")
            if context_window not in (None, CLAUDE_LONG_CONTEXT):
                raise ValueError(
                    f"claude supports options.context_window {CLAUDE_LONG_CONTEXT!r} only, "
                    f"not {context_window!r}"
                )
            cli_model = claude_cli_model(model) if context_window else model
            settings = _claude_settings(domains, options.get("host_tool_broker"))
            env.update(
                dict.fromkeys(
                    (
                        "ANTHROPIC_MODEL",
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL",
                        "ANTHROPIC_SMALL_FAST_MODEL",
                        "CLAUDE_CODE_SUBAGENT_MODEL",
                    ),
                    cli_model,
                )
            )
            env["CLAUDE_CODE_EFFORT_LEVEL"] = effort
            argv = [
                binary,
                "--print",
                "--model",
                cli_model,
                "--effort",
                effort,
                "--output-format",
                "stream-json",
                "--verbose",
                "--forward-subagent-text",
                "--permission-mode",
                "acceptEdits",
                "--settings",
                json.dumps(settings),
                "--append-system-prompt",
                policy,
                "--",
                full_prompt,
            ]
            provenance.update(
                sandbox="claude_sandbox_enabled",
                subagent_enforcement="environment_pins_and_prompt_constraint",
                model_env_pins=dict(env),
                network_domains=domains,
                network_policy="strict_exact_hosts",
                local_binding=True,
            )
            if context_window:
                provenance.update(context_window=context_window, cli_model=cli_model)
            retry_env = {
                "CLAUDE_CODE_RETRY_WATCHDOG": "1",
                "CLAUDE_CODE_MAX_RETRIES": "15",
            }
            env.update(retry_env)
            provenance["retry_policy"] = {
                "mechanism": "native_claude_watchdog",
                "env": retry_env,
                "capacity_errors": [429, 529],
                "capacity_bound": "hardcase_case_deadline",
                "other_transient_max_retries": 15,
                "spend_credit_caps": "native_fail_fast",
            }
        elif harness == "agy":
            timeout = valid_timeout(options.get("timeout_seconds", 3600))
            project = options.get("vertex_project")
            if project is None:
                # Print mode cannot answer a prompt, so a command that needs approval is denied.
                # This setting runs sandboxed commands without one. read_url rules are the
                # sandbox's outbound allowlist. It also blocks all loopback traffic, so this login
                # route cannot reach the managed browser or a host tool broker.
                settings = {
                    "toolPermission": "proceed-in-sandbox",
                    "permissions": {"allow": [f"read_url({domain})" for domain in domains]},
                }
                wrapper, sandbox_flags = [], ["--sandbox"]
                provenance.update(sandbox="enabled", network_policy="strict_exact_hosts")
                provenance["limitations"].append(
                    "agy's terminal sandbox blocks loopback, so the managed browser is unreachable."
                )
            else:
                codex = find_binary("codex")
                if not codex:
                    raise ValueError("options.vertex_project needs codex for the outer sandbox")
                forwarded = sorted({*OUTER_SANDBOX_ENV, "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL"})
                settings = _agy_vertex_settings(model, project)
                # The bridge holds the Vertex AI credential, so the model must not read its source.
                hidden = {str(Path.home() / path): "none" for path in AGY_HIDDEN_PATHS}
                wrapper = outer_sandbox_argv(
                    codex,
                    workspace,
                    domains,
                    forwarded,
                    ["-c", "permissions.hardcase.filesystem=" + _toml_inline(hidden)],
                )
                full_prompt = (
                    "agy's built-in browser and URL tools are disabled in this run. Use the browser "
                    "that Hardcase provides over CDP, and use shell commands for allowed hosts.\n\n"
                ) + full_prompt
                # macOS cannot nest sandboxes, so the outer one replaces --sandbox.
                sandbox_flags = []
                provenance.update(
                    sandbox="codex_workspace_profile",
                    permission_profile="hardcase",
                    network_policy="scoped_exact_hosts",
                    local_binding=True,
                    vertex_project=project,
                    subagent_enforcement="bridge_pins_every_request",
                    operator_instructions="excluded",
                    forwarded_environment_names=forwarded,
                    hidden_paths=sorted(hidden),
                )
                provenance["limitations"].append(
                    "agy's search_web tool runs on the model provider's side, outside the exact-host "
                    "network policy."
                )
                provenance["limitations"].append(
                    "agy's tool permissions are open because a denied tool silently ends a print-mode "
                    "turn. The outer OS sandbox is the boundary."
                )
            argv = [
                *wrapper,
                binary,
                "--model",
                model,
                "--effort",
                effort,
                "--settings",
                json.dumps(settings),
                "--output-format",
                "stream-json",
                *sandbox_flags,
                "--mode",
                "accept-edits",
                "--print-timeout",
                f"{timeout}s",
                "--print",
                full_prompt,
            ]
            provenance.update(harness_timeout_seconds=timeout, network_domains=domains)
        else:
            selected_model = _cursor_model(model, effort)
            argv = [
                binary,
                "--print",
                "--model",
                selected_model,
                "--output-format",
                "stream-json",
                "--sandbox",
                "enabled",
                "--auto-review",
                "--workspace",
                str(workspace),
                full_prompt,
            ]
            provenance.update(sandbox="enabled", effective_model_argument=selected_model)
            provenance["limitations"].append(
                "Automatic approval review may use a service-controlled classifier model."
            )
    return {"argv": argv, "env": env, "stdin": stdin, "provenance": provenance}
