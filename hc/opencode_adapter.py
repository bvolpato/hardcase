"""OpenCode through a per-run, exact-model AI Gateway and an OS sandbox.

Configuration contains environment references, never gateway credentials. The
outer Codex sandbox is a non-LLM command supervisor. OpenCode's own permission
rules supplement that boundary; they do not replace filesystem isolation.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from . import harnesses
from .schema import mapping
from .usage import BoundedMessages, attach_requests, empty_usage, number, request_record, sum_usage

PROVIDER_ID = "hardcase-gateway"
EFFORTS = ("low", "high", "max")
OUTPUT_TOKEN_MAX = 131072
_AGENTS = ("build", "plan", "general", "explore", "compaction", "title", "summary")


def _read_only_context_dirs(
    run_dir: Path, workspace: Path, options: dict
) -> tuple[list[Path], str]:
    """Read only trusted invocation metadata, never infer access from a prompt."""
    if "read_only_context_dirs" in options:
        paths, source = options["read_only_context_dirs"], "explicit_options"
    else:
        source = "case_snapshot"
        snapshot = run_dir / "case.md"
        try:
            descriptor = os.open(
                snapshot, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
            )
        except FileNotFoundError:
            return [], "none"
        except OSError as exc:
            raise ValueError(
                "Case snapshot must be a readable regular file, not a symlink"
            ) from exc
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or snapshot.is_symlink()
                or snapshot.resolve().parent != run_dir
            ):
                raise ValueError(
                    "Case snapshot must be a regular file confined to the run directory"
                )
            content = stream.read(256 * 1024 + 1)
        if len(content) > 256 * 1024:
            raise ValueError("Case snapshot exceeds the 256 KiB metadata limit")
        try:
            text = content.decode("utf-8")
            frontmatter = re.match(
                r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.DOTALL
            )
            if not frontmatter:
                raise ValueError("Case snapshot must contain YAML frontmatter")
            data = yaml.safe_load(frontmatter.group(1)) or {}
        except (UnicodeError, yaml.YAMLError, RecursionError) as exc:
            raise ValueError("Case snapshot contains invalid UTF-8 or YAML frontmatter") from exc
        if not isinstance(data, dict):
            raise ValueError("Case snapshot frontmatter must be a mapping")
        paths = data.get("context_paths", [])
    if not isinstance(paths, list) or len(paths) > 16:
        raise ValueError("Read-only context paths must be a list of at most 16 exact directories")
    result = []
    for value in paths:
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 4096
            or value != value.strip()
            or any(ord(character) < 32 or character in "*?[]{}" for character in value)
        ):
            raise ValueError(
                "Read-only context paths must be exact directory paths without wildcards"
            )
        try:
            path = Path(value).expanduser()
            if not path.is_absolute():
                raise ValueError("Read-only context paths must be absolute or home-relative")
            path = path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError("Read-only context path could not be resolved") from exc
        if path == Path(path.anchor) or workspace.is_relative_to(path):
            raise ValueError(
                "Read-only context cannot be the filesystem root or contain the task workspace"
            )
        if path.exists() and not path.is_dir():
            raise ValueError("Read-only context paths must name directories, not individual files")
        if path not in result:
            result.append(path)
    return result, source


def build_opencode(
    model: str,
    effort: str,
    workspace: Path,
    prompt: str,
    run_dir: Path,
    options: dict | None = None,
) -> dict:
    options = options or {}
    if sys.platform != "darwin":
        raise ValueError(
            "OpenCode requires the verified macOS Codex sandbox; no unsandboxed fallback is available"
        )
    if (
        not isinstance(model, str)
        or not model
        or model != model.strip()
        or any(character.isspace() for character in model)
        or "\x00" in model
    ):
        raise ValueError("An exact gateway model route is required")
    if effort not in EFFORTS:
        raise ValueError("GLM gateway effort must be exactly low, high, or max")
    base_url = options.get("gateway_base_url")
    if not isinstance(base_url, str):
        raise ValueError("options.gateway_base_url must name the per-run gateway proxy")
    try:
        parsed_url = urlsplit(base_url)
        port = parsed_url.port
    except ValueError as exc:
        raise ValueError("Invalid gateway proxy URL") from exc
    if (
        parsed_url.scheme != "http"
        or parsed_url.hostname not in {"127.0.0.1", "localhost", "::1"}
        or not port
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
        or parsed_url.path.rstrip("/") != "/v1"
    ):
        raise ValueError(
            "Gateway URL must be an authenticated per-run loopback HTTP endpoint ending in /v1"
        )
    key_env = options.get("gateway_api_key_env", "HARDCASE_GATEWAY_API_KEY")
    if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
        raise ValueError(
            "gateway_api_key_env must be an environment variable name, not a credential"
        )
    opencode, codex = harnesses.find_binary("opencode"), harnesses.find_binary("codex")
    if not opencode or not codex:
        raise ValueError(
            "Both opencode and codex executables are required for the sandboxed adapter"
        )
    workspace = Path(workspace).resolve()
    run_dir = Path(run_dir).resolve()
    context_dirs, context_source = _read_only_context_dirs(run_dir, workspace, options)
    selected_model = f"{PROVIDER_ID}/{model}"
    policy = (
        f"Hardcase selected {model} at effort {effort} for this run. "
        "Prefer the same model and effort for any subagent and helper. "
        "Do not invoke other models through another CLI, API, MCP server, tool, or fallback. "
        "Keep all task files and temporary data "
        "inside the current workspace. Never bypass the sandbox or approval rules.\n\n"
    )
    if context_dirs:
        policy += (
            "Authorized read-only context directories: " + ", ".join(map(str, context_dirs)) + ". "
            "Read these as reference context only; never edit them. Do not work around a denied "
            "directory permission with Bash or another tool.\n\n"
        )
    permission = {
        "*": "deny",
        "read": {"*": "allow", "*.env": "deny", "*.env.*": "deny", "*.env.example": "allow"},
        # Native file tools submit worktree-relative permission patterns, not
        # absolute paths. external_directory and the OS sandbox guard escapes.
        "edit": {"*": "allow", "..": "deny", "../*": "deny"},
        "external_directory": {"*": "deny", **{f"{path}/*": "allow" for path in context_dirs}}
        if context_dirs
        else "deny",
        "glob": "allow",
        "grep": "allow",
        "list": "allow",
        # Arbitrary task code is contained by the mandatory outer OS sandbox,
        # including its exact-host network policy. This is not --auto.
        "bash": "allow",
        "webfetch": "allow",
        "todowrite": "allow",
        "lsp": "allow",
        "task": {"*": "deny", "general": "allow", "explore": "allow"},
        "question": "deny",
        "skill": "deny",
        "doom_loop": "ask",
    }
    for context in context_dirs:
        relative = os.path.relpath(context, workspace)
        permission["edit"][relative] = "deny"
        permission["edit"][relative + "/*"] = "deny"
    config = {
        "$schema": "https://opencode.ai/config.json",
        "model": selected_model,
        "small_model": selected_model,
        "default_agent": "build",
        "enabled_providers": [PROVIDER_ID],
        "share": "disabled",
        "autoupdate": False,
        # Native snapshots would capture OpenCode's own growing runtime state;
        # Hardcase archives evidence separately.
        "snapshot": False,
        "provider": {
            PROVIDER_ID: {
                "name": "Hardcase per-run OpenAI-compatible Gateway",
                "npm": "@ai-sdk/openai-compatible",
                "whitelist": [model],
                "options": {"baseURL": base_url.rstrip("/"), "apiKey": f"{{env:{key_env}}}"},
                "models": {
                    model: {
                        "id": model,
                        "name": model,
                        "reasoning": True,
                        "tool_call": True,
                        "limit": {"context": 1048576, "input": 1048576, "output": OUTPUT_TOKEN_MAX},
                        "options": {"reasoningEffort": effort},
                        # Helper smallOptions() uses the first variant; exposing only
                        # the selected variant prevents a lower-effort helper default.
                        "variants": {effort: {"reasoningEffort": effort}},
                    }
                },
            }
        },
        "agent": {
            name: {
                "model": selected_model,
                "variant": effort,
                "options": {"reasoningEffort": effort},
            }
            for name in _AGENTS
        },
        "permission": permission,
    }
    for name in ("plan", "explore"):
        config["agent"][name]["permission"] = {"edit": "deny"}
    for name in ("compaction", "title", "summary"):
        config["agent"][name]["permission"] = "deny"
    # The runner passes a folder outside the workspace: models often finish with `rm -rf tmp`,
    # which deleted OpenCode's session database mid-run and crashed it.
    state = Path(options.get("state_directory") or workspace / "tmp" / "hardcase-opencode")
    env = {
        "OPENCODE_CONFIG_CONTENT": json.dumps(config, separators=(",", ":")),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_PURE": "1",
        # HOME is forwarded for tools, so OpenCode would otherwise add the operator's
        # ~/.claude/CLAUDE.md and personal skills to every benchmark prompt.
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
        # Native maxOutputTokens takes min(model.limit.output, this override);
        # setting only the model limit leaves an implicit 32,000-token ceiling.
        "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": str(OUTPUT_TOKEN_MAX),
        "XDG_CONFIG_HOME": str(state / "config"),
        "XDG_DATA_HOME": str(state / "data"),
        "XDG_CACHE_HOME": str(state / "cache"),
        "XDG_STATE_HOME": str(state / "state"),
    }
    domains = harnesses.network_domains(options)
    context_permissions = []
    if context_dirs:
        # Explicit read rules narrow inherited workspace/temp writes. They do
        # not add a context directory to the writable-root set.
        table = "{" + ",".join(f'{json.dumps(str(path))}="read"' for path in context_dirs) + "}"
        context_permissions = ["-c", "permissions.hardcase.filesystem=" + table]
    forwarded_names = sorted({*harnesses.OUTER_SANDBOX_ENV, key_env, *env})
    argv = [
        *harnesses.outer_sandbox_argv(
            codex, workspace, domains, forwarded_names, context_permissions
        ),
        opencode,
        "run",
        "--pure",
        "--format",
        "json",
        "--model",
        selected_model,
        "--variant",
        effort,
        "--agent",
        "build",
        "--dir",
        str(workspace),
        "--title",
        f"Hardcase {run_dir.name}",
        "--",
        policy + prompt,
    ]
    return {
        "argv": argv,
        "env": env,
        "stdin": None,
        "provenance": {
            "requested_model": model,
            "requested_effort": effort,
            "requested_output_token_max": OUTPUT_TOKEN_MAX,
            "output_token_max_source": "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX",
            "effective_model_argument": selected_model,
            "provider_id": PROVIDER_ID,
            "upstream_provider": options.get("gateway_provider", "ai-gateway"),
            "gateway_base_url": base_url.rstrip("/"),
            "gateway_api_key_env": key_env,
            "model_enforcement": "single_provider_model_whitelist_and_gateway_proxy",
            "subagent_enforcement": "all_builtin_agents_and_small_model_pinned",
            "model_config_pins": {
                "model": selected_model,
                "small_model": selected_model,
                "agents": list(_AGENTS),
            },
            "model_audit": "not_audited",
            "fallback_enabled": False,
            "sandbox": "codex_workspace_profile",
            "permission_profile": "hardcase",
            "network_policy": "scoped_exact_hosts",
            "network_domains": domains,
            "external_plugins": "disabled",
            "operator_instructions": "excluded",
            "state_directory": str(state),
            "runtime_state_placement": "episode_tmpdir"
            if options.get("state_directory")
            else "workspace_local_tmp",
            "native_snapshots": {
                "enabled": False,
                "config_source": "OPENCODE_CONFIG_CONTENT",
                "reason": "Prevent native snapshots from recursively capturing workspace-local runtime state.",
                "file_undo_available": False,
            },
            "read_only_context_dirs": list(map(str, context_dirs)),
            "read_only_context_source": context_source,
            "forwarded_environment_names": forwarded_names,
            "limitations": [
                "OpenCode tool permissions are supplemented by the outer OS sandbox; they are not an OS boundary themselves.",
                "The gateway proxy must enforce the configured model and effort; configuration alone is not a provider audit.",
                "CLI step costs are catalog estimates, not verified provider billing; hidden helper usage may be absent from stdout.",
                "Native snapshot file undo/revert is disabled. Runtime state stays in the episode's temporary directory, outside the workspace; Hardcase artifact capture remains separate.",
                "The explicit output cap replaces OpenCode's implicit 32,000-token default; provider limits can still be lower and length termination remains possible.",
            ],
        },
    }


def parse_opencode_events(events: Iterable[dict], model: str) -> dict:
    result = {
        "usage": empty_usage(),
        "messages": [],
        "reported_models": [],
        "reported_providers": [],
        "session_id": None,
        "error": None,
        "completed": False,
        "warnings": [],
    }
    steps, messages, message_models = {}, BoundedMessages(), {}
    last_finish_reason = None

    def observed(value):
        if not isinstance(value, str) or not value:
            return None
        value = value.removeprefix(PROVIDER_ID + "/")
        if value not in result["reported_models"]:
            result["reported_models"].append(value)
        return value

    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        properties = mapping(event.get("properties"))
        part = mapping(event.get("part", properties.get("part")))
        info = mapping(event.get("info", properties.get("info")))
        for source in (event, part, info):
            session = source.get("sessionID", source.get("session_id"))
            if isinstance(session, str) and session:
                result["session_id"] = session
            provider = source.get("providerID")
            if isinstance(provider, str) and provider not in result["reported_providers"]:
                result["reported_providers"].append(provider)
            reported = source.get("modelID", source.get("model"))
            if isinstance(reported, dict):
                reported = reported.get("modelID")
            observed(reported)
        if info.get("role") == "assistant" and isinstance(info.get("id"), str):
            message_models[info["id"]] = observed(info.get("modelID"))
        kind = event.get("type")
        if kind == "message.part.updated":
            kind = (
                {"step-finish": "step_finish", "step-start": "step_start", "text": "text"}.get(
                    part.get("type"), ""
                )
                if isinstance(part.get("type"), str)
                else ""
            )
        if kind == "step_start":
            result["completed"] = False
        if kind == "text" and isinstance(part.get("text"), str):
            if event.get("type") != "message.part.updated" or mapping(part.get("time")).get("end"):
                messages[str(part.get("id") or f"text-{index}")] = {
                    "role": "assistant",
                    "text": part["text"],
                }
        if kind == "step_finish":
            tokens = mapping(part.get("tokens"))
            cache = mapping(tokens.get("cache"))
            raw_input, raw_output = number(tokens.get("input")), number(tokens.get("output"))
            read, write, reasoning = (
                number(cache.get("read")),
                number(cache.get("write")),
                number(tokens.get("reasoning")),
            )
            input_tokens = (
                raw_input + read + write
                if all(value is not None for value in (raw_input, read, write))
                else None
            )
            output_tokens = (
                raw_output + reasoning if raw_output is not None and reasoning is not None else None
            )
            total = number(tokens.get("total"))
            if total is None and input_tokens is not None and output_tokens is not None:
                total = input_tokens + output_tokens
            usage = empty_usage()
            usage.update(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total,
                cached_input_tokens=read,
                cache_creation_input_tokens=write,
                uncached_input_tokens=raw_input,
                reasoning_tokens=reasoning,
            )
            identity = str(part.get("id") or f"step-{index}")
            message_id = part.get("messageID")
            reported_model = observed(part.get("modelID", part.get("model"))) or (
                message_models.get(message_id) if isinstance(message_id, str) else None
            )
            steps[identity] = {
                "usage": usage,
                "model": reported_model,
                "catalog_cost": number(part.get("cost"), integer=False),
                "raw": {"messageID": message_id},
            }
            reason = part.get("reason")
            last_finish_reason = reason
            result["completed"] = reason in ("stop", "end_turn")
            if result["completed"]:
                result["error"] = None
            elif reason in ("length", "content-filter", "error"):
                result["error"] = f"OpenCode model finished with reason: {reason}"
        if kind in ("error", "session.error"):
            raw_error = event.get("error", properties.get("error"))
            error = mapping(raw_error)
            detail = (
                raw_error
                if isinstance(raw_error, str)
                else mapping(error.get("data")).get(
                    "message", error.get("message", error.get("name"))
                )
            )
            result["error"] = (
                detail
                if isinstance(detail, str) and detail
                else "OpenCode reported a session error"
            )
            result["warnings"].append(result["error"])
            result["completed"] = False
    if last_finish_reason == "unknown" and not result["completed"] and not result["error"]:
        # Attribute an incomplete native ending before Runner considers stderr,
        # which can contain unrelated startup diagnostics. Wait until the whole
        # stream is parsed so native errors and later clean retries still win.
        result["error"] = (
            "OpenCode stream incomplete: last step finish reason is unknown; "
            "no clean terminal completion was reported."
        )
        result["warnings"].append(result["error"])
    for step in steps.values():
        message_id = step["raw"].get("messageID")
        if step["model"] is None and isinstance(message_id, str):
            step["model"] = message_models.get(message_id)
    usage = sum_usage([step["usage"] for step in steps.values()])
    usage["coverage"] = "step_finish_telemetry" if steps else "unknown"
    catalog_costs = [step["catalog_cost"] for step in steps.values()]
    usage["harness_reported_cost_usd"] = (
        sum(catalog_costs)
        if catalog_costs and all(cost is not None for cost in catalog_costs)
        else None
    )
    usage["harness_cost_basis"] = "opencode_catalog_estimate" if catalog_costs else "unknown"
    for reported_model in dict.fromkeys(
        step["model"] for step in steps.values() if isinstance(step["model"], str)
    ):
        usage["model_usage"][reported_model] = sum_usage(
            [step["usage"] for step in steps.values() if step["model"] == reported_model]
        )
    requests = [
        request_record(
            step["usage"],
            model=step["model"],
            source="opencode_step_finish",
            request_id=identity,
            complete=True,
            model_source="reported" if step["model"] else "unreported",
        )
        for identity, step in steps.items()
    ]
    attach_requests(usage, requests)
    if steps:
        result["warnings"].append(
            "OpenCode step costs are catalog estimates, not provider billing; missing provider counters may already have been normalized to zero by the CLI."
        )
    result.update(
        usage=usage,
        messages=list(messages.values()),
        trace_event_count=len(events),
        transcript_truncated=getattr(messages, "truncated", False),
    )
    # Requested model is intentionally not substituted for absent telemetry.
    return result
