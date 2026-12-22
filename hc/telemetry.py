"""Conservative normalization of what a harness CLI reported about its own run.

The runner records raw JSONL before it calls parse_events. Reported models are telemetry
observations, not an exhaustive provider audit.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from .harnesses import canonical_harness, claude_cli_model
from .opencode_adapter import parse_opencode_events
from .schema import mapping
from .store import iter_jsonl_records
from .usage import (
    TOKEN_FIELDS,
    BoundedMessages,
    ParsedEventStream,
    attach_requests,
    empty_usage,
    first_number,
    normalize_usage,
    number,
    request_record,
    requests_reconcile,
    sum_usage,
    with_stream_status,
)


def collect_session_provenance(
    harness: str,
    session_id: str | None,
    started_at: str | datetime | None,
    workspace: Path,
    *,
    sessions_base: Path | None = None,
) -> dict:
    """Read one UUID-identified Codex log without searching unrelated sessions.

    Only the UTC start date and its adjacent dates are checked, covering the
    local-date layout used by Codex. A turn_context contributes observations only
    when its absolute cwd resolves to the requested workspace. This is evidence
    about that task session, not proof of the models used by hidden helper calls.
    """
    result = {
        "reported_models": [],
        "reported_efforts": [],
        "source": "unavailable",
        "session_id": session_id if isinstance(session_id, str) else None,
        "matched_workspace": False,
        "usage": None,
        "event_stream": None,
        "limitations": [
            "Local turn_context records do not audit hidden helper calls or separate subagent sessions."
        ],
    }
    if harness != "codex":
        result["limitations"].append("Local session provenance is supported only for Codex.")
        return result
    if not isinstance(session_id, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        session_id,
    ):
        result["limitations"].append(
            "Session id must be a canonical UUID; no lookup was performed."
        )
        return result
    session_id = str(UUID(session_id))
    result["session_id"] = session_id
    try:
        started = datetime.fromisoformat(started_at) if isinstance(started_at, str) else started_at
        if not isinstance(started, datetime):
            raise ValueError("Missing start time")
        if started.tzinfo is None:
            result["limitations"].append(
                "Start time has no timezone; lookup uses its calendar date and adjacent dates."
            )
            start_date = started.date()
        else:
            start_date = started.astimezone(UTC).date()
        dates = [start_date + timedelta(days=offset) for offset in (-1, 0, 1)]
    except (ValueError, OverflowError, TypeError):
        result["limitations"].append("A valid run start time is required; no lookup was performed.")
        return result
    try:
        if sessions_base is None:
            # Runs with a per-run CODEX_HOME keep rollouts beside the workspace.
            per_run = Path(workspace).parent / "codex-sessions"
            shared = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "sessions"
            sessions_base = per_run if per_run.is_dir() else shared
        base = Path(sessions_base).resolve()
        expected_workspace = Path(workspace).resolve()
        candidates = []
        for date in dates:
            directory = base / date.strftime("%Y/%m/%d")
            if not directory.resolve().is_relative_to(base):
                continue
            for candidate in directory.glob(f"rollout-*-{session_id}.jsonl"):
                if candidate.is_symlink() or not candidate.resolve().is_relative_to(base):
                    continue
                if candidate.is_file():
                    candidates.append(candidate)
                    if len(candidates) > 1:
                        result["limitations"].append(
                            "Multiple logs match the session UUID in the bounded date window; provenance is ambiguous."
                        )
                        return result
        if not candidates:
            result["limitations"].append(
                "No regular session log matched the UUID in the run start date window (+/- 1 day)."
            )
            return result
        session_file = candidates[0]
        models: list[str] = []
        efforts: list[str] = []
        matched = 0
        ignored = 0
        metadata_seen = False
        observed_gap_count = 0
        active_context: dict | None = None
        session_usage: dict | None = None
        session_requests: dict[str, dict] = {}
        with session_file.open("rb") as handle:
            stream = ParsedEventStream(
                iter_jsonl_records(
                    handle,
                    source="codex_session",
                    byte_limit=os.fstat(handle.fileno()).st_size,
                    strict=True,
                )
            )
            for event in stream:
                if stream.gap_count != observed_gap_count:
                    # A lost record could have changed cwd/model. Do not attach
                    # later usage to stale context until it is reported again.
                    active_context = None
                    observed_gap_count = stream.gap_count
                payload = mapping(event.get("payload"))
                if event.get("type") == "session_meta":
                    metadata_seen = True
                    if payload.get("id") != session_id:
                        result["limitations"].append(
                            "Session metadata id does not match the requested UUID."
                        )
                        return result
                if (
                    event.get("type") == "event_msg"
                    and payload.get("type") == "token_count"
                    and active_context is not None
                ):
                    info = mapping(payload.get("info"))
                    cumulative = mapping(info.get("total_token_usage"))
                    if cumulative:
                        tier = active_context.get("service_tier")
                        tier = tier if isinstance(tier, str) and tier else None
                        session_usage = normalize_usage(cumulative)
                        session_usage.update(
                            coverage="partial_session",
                            source="codex_local_session_token_count",
                            service_tier=tier,
                        )
                        last = mapping(info.get("last_token_usage"))
                        if last:
                            # Rate-limit-only events can repeat a token snapshot.
                            # Cumulative identity preserves identical-sized but
                            # distinct requests without counting retransmits.
                            identity = json.dumps([session_usage[key] for key in TOKEN_FIELDS])
                            session_requests.setdefault(
                                identity,
                                request_record(
                                    normalize_usage(last),
                                    model=active_context.get("model"),
                                    source="codex_local_session_token_count",
                                    request_id=f"session-request-{len(session_requests) + 1}",
                                    complete=True,
                                    model_source="matching_turn_context",
                                    service_tier=tier,
                                ),
                            )
                if event.get("type") != "turn_context":
                    continue
                active_context = None
                cwd = payload.get("cwd")
                if (
                    not isinstance(cwd, str)
                    or not Path(cwd).is_absolute()
                    or Path(cwd).resolve() != expected_workspace
                ):
                    ignored += 1
                    continue
                active_context = payload
                matched += 1
                for key, observations in (("model", models), ("effort", efforts)):
                    value = payload.get(key)
                    if isinstance(value, str) and value and value not in observations:
                        observations.append(value)
        result["event_stream"] = stream.metadata()
        if stream.gap_count:
            result["limitations"].append(
                f"Skipped or malformed {stream.gap_count} session record(s); observations and accounting may be incomplete."
            )
        if not matched:
            result["limitations"].append("No turn_context record matched the exact workspace.")
            return result
        result.update(
            reported_models=models,
            reported_efforts=efforts,
            source="codex_local_session_turn_context",
            session_file=str(session_file),
            matched_workspace=True,
        )
        if session_usage is not None:
            attach_requests(session_usage, list(session_requests.values()))
            session_usage["event_stream"] = result["event_stream"]
            result["usage"] = session_usage
            result["limitations"].append(
                "Session token counts cover reported completed requests only; in-flight or unreported usage may be missing."
            )
        if not metadata_seen:
            result["limitations"].append(
                "Session metadata was absent; identity is bounded by filename UUID and matching workspace."
            )
        if ignored:
            result["limitations"].append(
                f"Ignored {ignored} turn_context record(s) from other or invalid workspaces."
            )
        if not models or not efforts:
            result["limitations"].append(
                "Matching turn_context records did not report both model and effort."
            )
    except (OSError, ValueError, RuntimeError):
        result["limitations"].append(
            "The narrowly identified local session log could not be inspected."
        )
    return result


def claude_execution_metrics(event: dict) -> dict | None:
    """Extract native parent counters without inventing a timing breakdown."""
    if (
        not isinstance(event, dict)
        or event.get("type") != "result"
        or event.get("parent_tool_use_id") is not None
    ):
        return None
    durations = {}
    for output, field in (
        ("harness_duration_ms", "duration_ms"),
        ("api_duration_ms", "duration_api_ms"),
    ):
        value = event.get(field)
        durations[output] = value if number(value, integer=False) is not None else None
    return {
        "source": "claude_result",
        **durations,
        "harness_turns": number(event.get("num_turns")),
        "scope": "Native top-level result counters. API timing can overlap and is not a CPU-time breakdown.",
    }


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            item["text"]
            for item in value
            if isinstance(item, dict)
            and isinstance(item.get("type"), str)
            and item["type"] in {"text", "output_text", "input_text"}
            and isinstance(item.get("text"), str)
        )
    return ""


def _error(event: dict) -> str:
    for key in ("error", "errors", "message", "result"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            detail = value.get("message") or value.get("code")
            if detail:
                return str(detail)
        if isinstance(value, list) and value:
            return "; ".join(str(item) for item in value)
    subtype = event.get("subtype")
    return str(subtype) if subtype and subtype != "success" else "Harness reported an error"


def _claude_synthetic_api_error(event: dict, message: dict) -> bool:
    """Recognize Claude's local API-error message, not an actual model call.

    Do not ignore arbitrary placeholder names or modelUsage entries. A changed
    shape remains auditable until its origin is understood.
    """
    usage = mapping(message.get("usage"))
    text = _text(message.get("content"))
    return (
        event.get("type") == "assistant"
        and message.get("model") == "<synthetic>"
        and message.get("role") == "assistant"
        and message.get("type") == "message"
        and bool(text)
        and (text.startswith("API Error:") or event.get("error") == "model_not_found")
        and all(
            number(usage.get(key)) == 0
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
            )
        )
    )


MAX_API_ERRORS = 20


def _api_error_record(event: dict, message: dict) -> dict:
    request_id = event.get("request_id")
    return {
        "message": _text(message.get("content")),
        "request_id": request_id if isinstance(request_id, str) and request_id else None,
    }


def claude_api_errors(events: Iterable[dict]) -> list[dict]:
    """Claude Code's local API error messages, each with the request ID needed to report it."""
    errors = []
    for event in events:
        if isinstance(event, dict):
            message = mapping(event.get("message"))
            if _claude_synthetic_api_error(event, message):
                errors.append(_api_error_record(event, message))
    return errors[-MAX_API_ERRORS:]


def _agy_usage(data: dict) -> dict:
    # agy's input_tokens and total_tokens exclude cache reads, and output_tokens includes thinking.
    inputs = number(data.get("input_tokens"))
    cached = number(data.get("cache_read_tokens"))
    return normalize_usage(
        {
            "input_tokens": inputs + (cached or 0) if inputs is not None else None,
            "cached_input_tokens": cached,
            "output_tokens": data.get("output_tokens"),
            "reasoning_tokens": data.get("thinking_tokens"),
        }
    )


AGY_RECOVERABLE_ERRORS = (
    "The stream was interrupted",
    "Your previous response was cut off because it exceeded the output token limit",
)


def parse_agy_events(events: Iterable[dict], model: str) -> dict:
    """Read agy's stream-json events. Print mode reports SUCCESS even after a denied tool."""
    result = {
        "usage": empty_usage(),
        "messages": [],
        "reported_models": [],
        "session_id": None,
        "error": None,
        "completed": False,
        "warnings": [],
        "synthetic_error_count": 0,
        "synthetic_terminal_error": False,
        "api_errors": [],
        "execution_metrics": None,
    }
    messages = BoundedMessages()
    responses: dict[str, str] = {}
    steps: dict[str, dict] = {}
    final: dict | None = None
    last_step: dict = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("event")
        if isinstance(event.get("conversation_id"), str):
            result["session_id"] = event["conversation_id"]
        if kind == "init":
            reported = mapping(event.get("init")).get("model")
            if isinstance(reported, str) and reported and reported not in result["reported_models"]:
                result["reported_models"].append(reported)
        elif kind == "step_update":
            step = mapping(event.get("step_update"))
            last_step = step
            if step.get("step_type") != "agent_response":
                continue
            identity = str(step.get("step_index"))
            if isinstance(step.get("text_delta"), str):
                responses[identity] = responses.get(identity, "") + step["text_delta"]
                if responses[identity].strip():
                    messages[identity] = {"role": "assistant", "text": responses[identity]}
            if mapping(step.get("usage")):
                steps[identity] = _agy_usage(mapping(step.get("usage")))
        elif kind == "result":
            final = mapping(event.get("result"))
        elif kind == "error":
            result["error"] = _error(event)
            result["warnings"].append(result["error"])
    if final is not None:
        denied = [
            str(mapping(action).get("action")) for action in final.get("denied_actions") or []
        ]
        response = _text(final.get("response"))
        if response.strip() and (
            not messages or list(messages.values())[-1]["text"].strip() != response.strip()
        ):
            messages["final-result"] = {"role": "assistant", "text": response}
        result["completed"] = final.get("status") == "SUCCESS"
        # agy can finish a response after a retry but still report the earlier error.
        if (
            final.get("status") == "ERROR"
            and str(final.get("error")).startswith(AGY_RECOVERABLE_ERRORS)
            and response.strip()
            and last_step.get("step_type") == "agent_response"
            and last_step.get("state") == "DONE"
            and last_step.get("step_index") is not None
            and responses.get(str(last_step["step_index"]), "").strip()
        ):
            result["completed"] = True
            result["warnings"].append(f"agy recovered from an error: {final['error']}")
        if denied:
            result["warnings"].append(f"agy denied these tool actions: {', '.join(denied)}")
        if not result["completed"]:
            result["error"] = _error(final) or f"agy finished with status {final.get('status')}."
        elif denied and not response.strip():
            result["completed"] = False
            result["error"] = (
                f"agy stopped without a response after denying these tool actions: {', '.join(denied)}"
            )
    records = [
        request_record(
            usage,
            model=model,
            source="agy_step",
            request_id=f"step-{identity}",
            complete=True,
            model_source="single_model_final_aggregate",
        )
        for identity, usage in steps.items()
    ]
    if final is not None and mapping(final.get("usage")):
        usage = _agy_usage(mapping(final.get("usage")))
        usage["coverage"] = "reported_snapshot"
    else:
        usage = sum_usage(list(steps.values()))
        usage["coverage"] = "partial_message_telemetry" if steps else "unknown"
    attach_requests(usage, records)
    result["usage"] = usage
    result["messages"] = list(messages.values())
    result["transcript_truncated"] = messages.truncated
    return result


def parse_events(harness: str, events: Iterable[dict], model: str) -> dict:
    """Normalize captured events without guessing prices or model identity.

    Codex terminal usage/token_count values are cumulative snapshots, not deltas.
    Claude's final result takes precedence over streamed assistant usage. If that
    result is absent, distinct message IDs are aggregated and usage is partial.
    Retransmitted IDs replace snapshots; identical counts on different IDs still
    count. A final success clears recoverable errors but retains them in warnings.
    """
    harness = canonical_harness(harness)
    stream = ParsedEventStream(events)
    if harness == "opencode":
        return with_stream_status(parse_opencode_events(stream, model), stream)
    if harness == "agy":
        return with_stream_status(parse_agy_events(stream, model), stream)
    result = {
        "usage": empty_usage(),
        "messages": [],
        "reported_models": [],
        "session_id": None,
        "error": None,
        "completed": False,
        "warnings": [],
        "synthetic_error_count": 0,
        "synthetic_terminal_error": False,
        "api_errors": [],
        "execution_metrics": None,
        # "success" or "error" while a top-level result is the last conversation event.
        "terminal_event": None,
    }
    # Claude Code and Grok CLI report uncached inputTokens separately from cache reads/writes.
    exclusive_input = harness in {"claude", "grok"}
    # Claude Code reports the long-context setting as "{model}[1m]" in init and modelUsage
    # events and as the plain model in assistant messages. Only the requested model's own
    # tagged name is folded back; any other name stays a separate, auditable observation.
    long_context_name = claude_cli_model(model) if harness == "claude" else None

    def model_identity(name):
        return model if long_context_name is not None and name == long_context_name else name

    messages = BoundedMessages()
    request_usage: dict[str, tuple[str | None, dict]] = {}
    request_records: dict[str, dict] = {}
    snapshot: dict | None = None
    final: dict | None = None
    last_synthetic_error: str | None = None
    for index, raw in enumerate(stream):
        if not isinstance(raw, dict):
            continue
        event = raw
        if (
            isinstance(event.get("type"), str)
            and event["type"] in {"event_msg", "session_meta", "turn_context"}
            and isinstance(event.get("payload"), dict)
        ):
            payload = event["payload"]
            if event["type"] == "session_meta":
                if isinstance(payload.get("id"), str):
                    result["session_id"] = payload["id"]
            event = payload
        kind = event.get("type") if isinstance(event.get("type"), str) else ""
        if kind in {"assistant", "user"} and not event.get("parent_tool_use_id"):
            result["terminal_event"] = None  # The session continued after an earlier result.
        message = mapping(event.get("message"))
        item = mapping(event.get("item"))
        synthetic_error = harness == "claude" and _claude_synthetic_api_error(event, message)
        if synthetic_error:
            result["synthetic_error_count"] += 1
            result["api_errors"] = [*result["api_errors"], _api_error_record(event, message)][
                -MAX_API_ERRORS:
            ]
            result["error"] = _text(message.get("content"))
            last_synthetic_error = result["error"]
            result["completed"] = False
            result["warnings"].append(result["error"])
        for container in (event, message, mapping(event.get("metadata"))):
            if synthetic_error and container is message:
                continue
            reported = model_identity(container.get("model"))
            if isinstance(reported, str) and reported and reported not in result["reported_models"]:
                result["reported_models"].append(reported)
        # Nested subagent results and failed/retried results are model evidence
        # even when only the final parent result supplies authoritative totals.
        for reported, counters in mapping(
            event.get("modelUsage", event.get("model_usage"))
        ).items():
            reported = model_identity(reported)
            if (
                isinstance(reported, str)
                and reported
                and isinstance(counters, dict)
                and reported not in result["reported_models"]
            ):
                result["reported_models"].append(reported)
        for key in ("session_id", "thread_id", "conversation_id", "sessionId"):
            if isinstance(event.get(key), str):
                result["session_id"] = event[key]
                break
        if kind == "error" or kind == "turn.failed":
            result["error"] = _error(event)
            result["completed"] = False
            result["warnings"].append(result["error"])
        if kind in {"assistant", "user"}:
            text = _text(message.get("content", event.get("content", event.get("text"))))
            if text:
                identity = message.get("id") or event.get("uuid") or f"message-{index}"
                messages[str(identity)] = {"role": kind, "text": text}
            data = mapping(message.get("usage", event.get("usage")))
            if kind == "assistant" and data and not synthetic_error:
                identity = message.get("id") or event.get("uuid") or f"usage-{index}"
                normalized = normalize_usage(data, anthropic=exclusive_input)
                observed_model = model_identity(message.get("model") or event.get("model"))
                request_usage[str(identity)] = (
                    observed_model,
                    normalized,
                )
                request_records[str(identity)] = request_record(
                    normalized,
                    model=observed_model,
                    source="assistant_message",
                    request_id=str(event.get("request_id") or identity),
                    complete=isinstance(message.get("stop_reason"), str)
                    and bool(message["stop_reason"]),
                )
        if kind == "item.completed" and item.get("type") == "agent_message":
            text = _text(item.get("text"))
            if text:
                messages[str(item.get("id") or f"item-{index}")] = {
                    "role": "assistant",
                    "text": text,
                }
        if kind == "token_count":
            data = mapping(mapping(event.get("info")).get("total_token_usage"))
            if data:
                snapshot = normalize_usage(data)
        if kind == "turn.completed":
            data = mapping(event.get("usage"))
            if data:
                snapshot = normalize_usage(data)
            result.update(completed=True, error=None)
        if kind in {"usage", "usage_update"}:
            data = mapping(event.get("usage", event.get("data", event)))
            snapshot = normalize_usage(data, anthropic=exclusive_input)
        if kind == "result" and not event.get("parent_tool_use_id"):
            final = event
            if harness in {"claude", "grok"}:
                metrics = claude_execution_metrics(event)
                if metrics is not None:
                    if harness == "grok":
                        metrics["source"] = "grok_result"
                    result["execution_metrics"] = metrics
            failed = (
                event.get("is_error") is True
                or event.get("isError") is True
                or bool(event.get("error"))
                or str(event.get("subtype", "")).startswith("error")
                or event.get("status") in ("failed", "error", "cancelled")
                or event.get("completed") is False
            )
            terminal_success = (
                event.get("subtype") == "success"
                or event.get("status") in ("success", "completed")
                or event.get("is_error") is False
                or event.get("isError") is False
                or event.get("completed") is True
                or isinstance(event.get("result"), str)
            )
            result["completed"] = terminal_success and not failed
            result["error"] = _error(event) if failed else None
            result["terminal_event"] = "error" if failed else "success"
            text = _text(event.get("result", event.get("text")))
            if text and (not messages or list(messages.values())[-1]["text"] != text):
                messages["final-result"] = {"role": "assistant", "text": text}
    if final is not None:
        data = mapping(final.get("usage", final.get("usageMetadata")))
        if data:
            snapshot = normalize_usage(data, anthropic=exclusive_input)
        model_usage = mapping(final.get("modelUsage", final.get("model_usage")))
        normalized_models = {}
        for name, counters in model_usage.items():
            if not isinstance(name, str) or not isinstance(counters, dict):
                continue
            name = model_identity(name)
            usage = {**normalize_usage(counters, anthropic=exclusive_input), "raw": counters}
            if name in normalized_models:
                # The same model reported with and without the long-context tag.
                earlier = normalized_models[name]
                usage = {
                    **sum_usage([earlier, usage]),
                    "raw": {"merged": [earlier["raw"], counters]},
                }
            normalized_models[name] = usage
            if name not in result["reported_models"]:
                result["reported_models"].append(name)
        if snapshot is None and normalized_models:
            snapshot = sum_usage(list(normalized_models.values()))
        if snapshot is None:
            snapshot = sum_usage([usage for _, usage in request_usage.values()])
            snapshot["coverage"] = "partial_message_telemetry" if request_usage else "unknown"
        snapshot["model_usage"] = normalized_models
        cost = first_number(final, "total_cost_usd", "cost_usd", "costUSD", integer=False)
        if cost is not None:
            snapshot.update(cost_usd=cost, cost_source="reported")
        elif snapshot["cost_usd"] is None and normalized_models:
            aggregate_cost = sum_usage(list(normalized_models.values()))["cost_usd"]
            if aggregate_cost is not None:
                snapshot.update(cost_usd=aggregate_cost, cost_source="reported_model_sum")
        if normalized_models:
            bases = {usage["cost_basis"] for usage in normalized_models.values()}
            snapshot["cost_basis"] = next(iter(bases)) if len(bases) == 1 else "mixed"
            if "unknown" in bases and snapshot["cost_usd"] is not None:
                result["warnings"].append(
                    "Harness reported a cost with unknown model pricing basis; this is not verified pricing or an invoice."
                )
        for key in ("subagent_stats", "permission_denials", "terminal_reason"):
            if key in final:
                result[key] = final[key]
        # Reconciliation may correct only a legacy synthetic-model failure whose
        # terminal cause is exactly the local diagnostic we recognized above.
        result["synthetic_terminal_error"] = (
            last_synthetic_error is not None
            and result["completed"] is False
            and result.get("terminal_reason") == "api_error"
            and result["error"] == _error(final) == last_synthetic_error
        )
    if snapshot is None:
        snapshot = sum_usage([usage for _, usage in request_usage.values()])
        if request_usage:
            snapshot["coverage"] = "partial_message_telemetry"
            for name in dict.fromkeys(
                name for name, _ in request_usage.values() if isinstance(name, str)
            ):
                snapshot["model_usage"][name] = sum_usage(
                    [
                        usage
                        for request_model, usage in request_usage.values()
                        if request_model == name
                    ]
                )
        else:
            snapshot["coverage"] = "unknown"
    else:
        snapshot.setdefault("coverage", "reported_snapshot")
    records = list(request_records.values())
    if harness == "claude" and final is not None:
        final_usage = mapping(final.get("usage"))
        iterations = final_usage.get("iterations")
        if isinstance(iterations, list) and iterations:
            sole_model = (
                next(iter(snapshot["model_usage"])) if len(snapshot["model_usage"]) == 1 else None
            )
            iteration_records = []
            for index, iteration in enumerate(iterations):
                if not isinstance(iteration, dict):
                    continue
                explicit_model = model_identity(iteration.get("model"))
                iteration_records.append(
                    request_record(
                        normalize_usage(iteration, anthropic=True),
                        model=explicit_model if isinstance(explicit_model, str) else sole_model,
                        source="claude_final_usage_iterations",
                        request_id=f"iteration-{index + 1}",
                        complete=True,
                        model_source="iteration"
                        if isinstance(explicit_model, str)
                        else "single_model_final_aggregate"
                        if sole_model
                        else "unreported",
                        service_tier=snapshot.get("service_tier"),
                    )
                )
            # The final iterations supersede early output_tokens=1 assistant
            # snapshots only after the complete priced counters reconcile.
            if len(iteration_records) == len(iterations) and requests_reconcile(
                iteration_records, snapshot
            ):
                records = iteration_records
            elif iteration_records:
                for record in iteration_records:
                    record.update(coverage="partial", complete=False)
                records = iteration_records
                result["warnings"].append(
                    "Final iteration counters do not reconcile with aggregate usage; per-request pricing is incomplete."
                )
    attach_requests(snapshot, records)
    result["usage"] = snapshot
    result["messages"] = list(messages.values())
    result["transcript_truncated"] = messages.truncated
    # The requested model is deliberately not added to reported_models.
    return with_stream_status(result, stream)
