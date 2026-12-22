import json
import math
import os
from pathlib import Path

import pytest

from hc import telemetry, usage


def test_codex_actual_canary_format_and_repeated_snapshots():
    # Captured from installed Codex xhigh telemetry (2026-08-29); model arguments use the current alias.
    terminal = {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 24152,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 24149,
            "output_tokens": 43,
            "reasoning_output_tokens": 33,
        },
    }
    parsed = telemetry.parse_events(
        "codex",
        [
            {"type": "thread.started", "thread_id": "thread-1"},
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {
                    "id": "item_0",
                    "type": "agent_message",
                    "text": "HARDCASE_READY",
                },
            },
            terminal,
            terminal,
        ],
        "gpt-6.2-sol",
    )
    assert parsed["completed"] is True
    assert parsed["session_id"] == "thread-1"
    assert parsed["reported_models"] == []
    assert parsed["messages"] == [{"role": "assistant", "text": "HARDCASE_READY"}]
    usage = parsed["usage"]
    assert usage["input_tokens"] == 24152
    assert usage["output_tokens"] == 43
    assert usage["reasoning_tokens"] == 33
    assert usage["cache_creation_input_tokens"] == 24149
    assert usage["cached_input_tokens"] == 0
    assert usage["uncached_input_tokens"] == 3
    assert usage["total_tokens"] == 24195
    assert usage["cost_usd"] is None
    assert usage["cost_source"] == "unknown"


def test_codex_cumulative_token_count_snapshots_are_not_summed():
    def snapshot(count):
        return {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": count, "output_tokens": 10},
                    "last_token_usage": {"input_tokens": 5, "output_tokens": 1},
                },
            },
        }

    parsed = telemetry.parse_events("codex", [snapshot(100), snapshot(100), snapshot(200)], "model")
    assert parsed["usage"]["input_tokens"] == 200
    assert parsed["usage"]["total_tokens"] == 210
    assert parsed["completed"] is False


def test_codex_retry_error_does_not_override_later_success():
    parsed = telemetry.parse_events(
        "codex",
        [
            {"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"},
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 20, "output_tokens": 3},
            },
        ],
        "model",
    )
    assert parsed["completed"] is True
    assert parsed["error"] is None
    assert parsed["warnings"] == ["Reconnecting... 1/5 (stream disconnected)"]
    failed = telemetry.parse_events(
        "codex",
        [{"type": "turn.failed", "error": {"message": "Model exact-model not found"}}],
        "exact-model",
    )
    assert failed["completed"] is False
    assert failed["error"] == "Model exact-model not found"


def test_claude_actual_canary_final_overrides_partial_assistant_usage():
    # Counters and costBasis match the installed Claude Code stream-json format.
    events = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": "claude-session",
            "model": "claude-opus-5-5",
        },
        {
            "type": "assistant",
            "message": {
                "id": "msg-1",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": "HARDCASE_READY"}],
                "usage": {
                    "input_tokens": 2,
                    "cache_creation_input_tokens": 6394,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 1,
                },
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "HARDCASE_READY",
            "total_cost_usd": 0.0402475,
            "usage": {
                "input_tokens": 2,
                "cache_creation_input_tokens": 6394,
                "cache_read_input_tokens": 0,
                "output_tokens": 11,
                "output_tokens_details": {"thinking_tokens": 0},
            },
            "modelUsage": {
                "claude-opus-5-5": {
                    "inputTokens": 2,
                    "outputTokens": 11,
                    "cacheReadInputTokens": 0,
                    "cacheCreationInputTokens": 6394,
                    "costUSD": 0.0402475,
                    "canonicalModel": "claude-opus-5-5",
                    "provider": "firstParty",
                    "costBasis": "unknown",
                }
            },
            "subagent_stats": {"spawned": 0},
            "permission_denials": [],
            "terminal_reason": "completed",
        },
    ]
    parsed = telemetry.parse_events("claude", events, "claude-opus-5-5")
    usage = parsed["usage"]
    assert parsed["completed"] is True
    assert parsed["reported_models"] == ["claude-opus-5-5"]
    assert len(parsed["messages"]) == 1
    assert usage["input_tokens"] == 6396
    assert usage["uncached_input_tokens"] == 2
    assert usage["cache_creation_input_tokens"] == 6394
    assert usage["cached_input_tokens"] == 0
    assert usage["output_tokens"] == 11
    assert usage["reasoning_tokens"] == 0
    assert usage["total_tokens"] == 6407
    assert usage["cost_usd"] == 0.0402475
    assert usage["cost_source"] == "reported"
    assert usage["cost_basis"] == "unknown"
    assert usage["model_usage"]["claude-opus-5-5"]["raw"]["costBasis"] == "unknown"
    assert "not verified pricing" in parsed["warnings"][0]
    assert parsed["subagent_stats"] == {"spawned": 0}


def test_long_context_tag_is_audited_as_the_requested_model_only():
    model = "claude-sonnet-5-5"

    def counters(tokens):
        return {"inputTokens": tokens, "outputTokens": tokens, "costBasis": "unknown"}

    # The installed CLI tags init and modelUsage with "[1m]" but not assistant messages.
    events = [
        {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5[1m]"},
        {
            "type": "assistant",
            "message": {
                "id": "msg-1",
                "model": model,
                "usage": {"input_tokens": 3, "output_tokens": 3},
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "done",
            "usage": {"input_tokens": 3, "output_tokens": 3},
            "modelUsage": {
                "claude-sonnet-5-5[1m]": {**counters(2), "contextWindow": 1000000},
                model: counters(1),
                "claude-other-model[1m]": counters(5),
            },
        },
    ]
    parsed = telemetry.parse_events("claude", events, model)
    # Another model stays a mismatch for the run audit, with or without the tag.
    assert parsed["reported_models"] == [model, "claude-other-model[1m]"]
    usage = parsed["usage"]["model_usage"]
    assert set(usage) == {model, "claude-other-model[1m]"}
    # The tagged and untagged counters of the requested model are one total.
    assert usage[model]["input_tokens"] == usage[model]["output_tokens"] == 3
    assert usage[model]["raw"]["merged"][0]["contextWindow"] == 1000000


def test_claude_zero_cost_is_reported_not_assumed_unknown():
    parsed = telemetry.parse_events(
        "claude",
        [
            {
                "type": "result",
                "subtype": "success",
                "total_cost_usd": 0,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            }
        ],
        "custom-model",
    )
    assert parsed["usage"]["cost_usd"] == 0
    assert parsed["usage"]["cost_source"] == "reported"
    assert parsed["usage"]["input_tokens"] == 0
    assert parsed["usage"]["total_tokens"] == 0


def test_claude_execution_metrics_use_latest_parent_result_without_altering_usage_or_status():
    event = {
        "type": "result",
        "subtype": "success",
        "duration_ms": 9595285,
        "duration_api_ms": 7469640,
        "num_turns": 493,
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "total_cost_usd": 0.5,
    }
    parsed = telemetry.parse_events(
        "claude",
        [
            {**event, "duration_ms": 100, "num_turns": 1},
            event,
            {**event, "parent_tool_use_id": "child", "duration_ms": 999, "num_turns": 999},
        ],
        "requested",
    )
    assert parsed["execution_metrics"] == {
        "source": "claude_result",
        "harness_duration_ms": 9595285,
        "api_duration_ms": 7469640,
        "harness_turns": 493,
        "scope": "Native top-level result counters. API timing can overlap and is not a CPU-time breakdown.",
    }
    assert parsed["completed"] is True
    assert parsed["usage"]["input_tokens"] == 10
    assert parsed["usage"]["output_tokens"] == 20
    assert parsed["usage"]["cost_usd"] == 0.5


@pytest.mark.parametrize("value", [None, True, False, -1, float("nan"), float("inf"), "493", {}])
def test_invalid_native_execution_counters_remain_unknown(value):
    metrics = telemetry.claude_execution_metrics(
        {"type": "result", "duration_ms": value, "duration_api_ms": value, "num_turns": value}
    )
    assert metrics["harness_duration_ms"] is None
    assert metrics["api_duration_ms"] is None
    assert metrics["harness_turns"] is None


def test_native_execution_metrics_allow_overlapping_api_time_and_explicit_zero():
    metrics = telemetry.claude_execution_metrics(
        {"type": "result", "duration_ms": 0, "duration_api_ms": 1.5, "num_turns": 0}
    )
    assert metrics["harness_duration_ms"] == 0
    assert metrics["api_duration_ms"] == 1.5
    assert metrics["harness_turns"] == 0
    metrics = telemetry.claude_execution_metrics({"type": "result", "num_turns": 1.5})
    assert metrics["harness_duration_ms"] is None
    assert metrics["api_duration_ms"] is None
    assert metrics["harness_turns"] is None


@pytest.mark.parametrize("harness", ["claude", "codex", "custom"])
def test_execution_metrics_do_not_use_nested_or_non_claude_results(harness):
    event = {"type": "result", "duration_ms": 123, "num_turns": 4}
    if harness == "claude":
        event["parent_tool_use_id"] = "child"
    assert telemetry.parse_events(harness, [event], "requested")["execution_metrics"] is None


def test_claude_distinct_requests_are_counted_and_retransmissions_replaced():
    def message(identity, output, model="same"):
        return {
            "type": "assistant",
            "message": {
                "id": identity,
                "model": model,
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": 30,
                    "cache_creation_input_tokens": 5,
                    "output_tokens": output,
                },
            },
        }

    parsed = telemetry.parse_events(
        "claude",
        [message("a", 1), message("a", 7), message("b", 7), message("c", 3, "other")],
        "same",
    )
    assert parsed["usage"]["input_tokens"] == 135
    assert parsed["usage"]["output_tokens"] == 17
    assert parsed["usage"]["cached_input_tokens"] == 90
    assert parsed["usage"]["model_usage"]["same"]["output_tokens"] == 14
    assert parsed["usage"]["coverage"] == "partial_message_telemetry"
    assert parsed["reported_models"] == ["same", "other"]
    assert parsed["completed"] is False


def test_claude_parent_result_wins_over_nested_subagent_result():
    parsed = telemetry.parse_events(
        "claude",
        [
            {
                "type": "result",
                "subtype": "success",
                "parent_tool_use_id": "task-1",
                "total_cost_usd": 5,
            },
            {
                "type": "result",
                "subtype": "error_max_turns",
                "is_error": True,
                "errors": ["Maximum turns reached"],
                "total_cost_usd": 6,
            },
        ],
        "model",
    )
    assert parsed["completed"] is False
    assert parsed["error"] == "Maximum turns reached"
    assert parsed["usage"]["cost_usd"] == 6


def test_model_usage_sum_requires_all_model_costs_and_keeps_breakdown():
    parsed = telemetry.parse_events(
        "claude",
        [
            {
                "type": "result",
                "subtype": "success",
                "modelUsage": {
                    "one": {"inputTokens": 4, "outputTokens": 8, "costUSD": 1},
                    "two": {"inputTokens": 5, "outputTokens": 9},
                },
            }
        ],
        "one",
    )
    assert parsed["usage"]["input_tokens"] == 9
    assert parsed["usage"]["output_tokens"] == 17
    assert parsed["usage"]["cost_usd"] is None
    assert parsed["usage"]["model_usage"]["one"]["cost_usd"] == 1
    assert parsed["usage"]["model_usage"]["two"]["cost_usd"] is None


@pytest.mark.parametrize("harness", ["cursor-agent"])
def test_result_without_telemetry_does_not_invent_tokens_or_cost(harness):
    parsed = telemetry.parse_events(
        harness,
        [
            {
                "type": "system",
                "subtype": "init",
                "session_id": "session",
                "model": "requested",
            },
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Done"}]},
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Done",
            },
        ],
        "requested",
    )
    assert parsed["completed"] is True
    assert parsed["messages"] == [{"role": "assistant", "text": "Done"}]
    assert parsed["usage"]["input_tokens"] is None
    assert parsed["usage"]["cost_usd"] is None
    assert parsed["usage"]["coverage"] == "unknown"


def _agy_stream(result):
    return [
        {"event": "init", "conversation_id": "c", "init": {"model": "google/carbon"}},
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "Done",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 7,
                    "thinking_tokens": 5,
                    "cache_read_tokens": 90,
                    "total_tokens": 17,
                },
            },
        },
        {"event": "result", "result": {"conversation_id": "c", **result}},
    ]


def test_agy_stream_reports_completion_model_and_cached_input():
    parsed = telemetry.parse_events(
        "agy",
        _agy_stream(
            {
                "status": "SUCCESS",
                "response": "Done",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 7,
                    "thinking_tokens": 5,
                    "cache_read_tokens": 90,
                    "total_tokens": 17,
                },
            }
        ),
        "google/carbon",
    )
    assert parsed["completed"] is True
    assert parsed["error"] is None
    assert parsed["session_id"] == "c"
    assert parsed["reported_models"] == ["google/carbon"]
    assert parsed["messages"] == [{"role": "assistant", "text": "Done"}]
    assert parsed["usage"]["input_tokens"] == 100
    assert parsed["usage"]["cached_input_tokens"] == 90
    assert parsed["usage"]["uncached_input_tokens"] == 10
    assert parsed["usage"]["output_tokens"] == 7
    assert parsed["usage"]["reasoning_tokens"] == 5


def test_agy_denied_tool_with_no_response_is_not_a_completed_run():
    parsed = telemetry.parse_events(
        "agy",
        _agy_stream(
            {
                "status": "SUCCESS",
                "response": "",
                "denied_actions": [{"action": "read_file", "display_name": "ReadFile"}],
            }
        ),
        "google/carbon",
    )
    assert parsed["completed"] is False
    assert "read_file" in parsed["error"]


@pytest.fixture(
    params=[
        "The stream was interrupted. Please continue the task you were working on.",
        (
            "Your previous response was cut off because it exceeded the output token limit\n"
            "Please continue from where you left off, keeping your response shorter\n"
            "Retries remaining: 2"
        ),
    ],
    ids=["interrupted-stream", "output-token-limit"],
)
def agy_retry_result(request):
    return {
        "status": "ERROR",
        "response": "Done",
        "error": request.param,
        "finished_reason": "error",
    }


def test_agy_recovered_error_is_a_completed_run(agy_retry_result):
    parsed = telemetry.parse_events("agy", _agy_stream(agy_retry_result), "google/carbon")
    assert parsed["completed"] is True
    assert parsed["error"] is None
    assert any(agy_retry_result["error"] in warning for warning in parsed["warnings"])


@pytest.mark.parametrize("last_step_type", ["error_message", "agent_response"])
def test_agy_retry_without_a_new_response_stays_failed(agy_retry_result, last_step_type):
    events = _agy_stream(agy_retry_result)
    events.insert(
        -1,
        {
            "event": "step_update",
            "step_update": {"step_index": 2, "state": "DONE", "step_type": last_step_type},
        },
    )
    parsed = telemetry.parse_events("agy", events, "google/carbon")
    assert parsed["completed"] is False
    assert parsed["error"] == agy_retry_result["error"]


def test_agy_other_errors_stay_failed():
    parsed = telemetry.parse_events(
        "agy",
        _agy_stream({"status": "ERROR", "response": "Done", "error": "Quota exceeded."}),
        "google/carbon",
    )
    assert parsed["completed"] is False
    assert parsed["error"] == "Quota exceeded."


def test_generic_result_can_retain_partial_message_usage():
    parsed = telemetry.parse_events(
        "cursor-agent",
        [
            {
                "type": "assistant",
                "message": {
                    "id": "m",
                    "usage": {"input_tokens": 4, "output_tokens": 2},
                },
            },
            {"type": "result", "subtype": "success"},
        ],
        "m",
    )
    assert parsed["usage"]["total_tokens"] == 6
    assert parsed["usage"]["coverage"] == "partial_message_telemetry"


def test_custom_openai_style_usage_details():
    parsed = telemetry.parse_events(
        "custom",
        [
            {
                "type": "result",
                "model": "exact",
                "result": "answer",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 40},
                    "completion_tokens_details": {"reasoning_tokens": 20},
                },
                "cost_usd": 0.125,
            }
        ],
        "exact",
    )
    assert parsed["usage"]["total_tokens"] == 130
    assert parsed["usage"]["cached_input_tokens"] == 40
    assert parsed["usage"]["reasoning_tokens"] == 20
    assert parsed["usage"]["uncached_input_tokens"] == 60
    assert parsed["usage"]["cost_usd"] == 0.125


def test_malformed_events_and_invalid_numbers_remain_unknown():
    parsed = telemetry.parse_events(
        "claude",
        [
            None,
            "noise",
            [],
            7,
            {},
            {"type": []},
            {
                "type": "assistant",
                "message": {"content": [{"type": []}, None, {"type": "text", "text": 5}]},
            },
            {
                "type": "result",
                "usage": {
                    "input_tokens": True,
                    "output_tokens": -3,
                    "cache_read_input_tokens": "2",
                    "reasoning_tokens": math.nan,
                    "total_tokens": math.inf,
                },
                "modelUsage": {"bad": None},
                "total_cost_usd": math.nan,
            },
        ],
        "requested",
    )
    assert parsed["messages"] == []
    assert parsed["reported_models"] == []
    assert all(
        parsed["usage"][field] is None
        for field in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "reasoning_tokens",
            "total_tokens",
            "cost_usd",
        )
    )


def test_unknown_fields_are_not_silently_zeroed_during_aggregation():
    parsed = telemetry.parse_events(
        "claude",
        [
            {
                "type": "assistant",
                "message": {
                    "id": "a",
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            },
            {
                "type": "assistant",
                "message": {"id": "b", "usage": {"output_tokens": 3}},
            },
        ],
        "model",
    )
    assert parsed["usage"]["input_tokens"] is None
    assert parsed["usage"]["output_tokens"] == 5
    assert parsed["usage"]["total_tokens"] is None


def test_generic_cost_without_currency_is_not_interpreted_as_dollars():
    parsed = telemetry.parse_events(
        "custom",
        [{"type": "result", "subtype": "success", "usage": {"cost": 3}}],
        "model",
    )
    assert parsed["usage"]["cost_usd"] is None
    assert parsed["usage"]["cost_source"] == "unknown"


def test_incomplete_result_is_not_a_successful_terminal_event():
    parsed = telemetry.parse_events("custom", [{"type": "result", "usage": {}}], "model")
    assert parsed["completed"] is False
    failed = telemetry.parse_events(
        "claude",
        [{"type": "result", "subtype": "error_during_execution", "errors": []}],
        "model",
    )
    assert failed["completed"] is False
    assert failed["error"] == "error_during_execution"


def test_nested_and_retried_model_usage_stays_visible_to_policy_audit():
    parsed = telemetry.parse_events(
        "claude",
        [
            {
                "type": "result",
                "parent_tool_use_id": "task",
                "modelUsage": {"different-helper": {"costUSD": 0.2}},
            },
            {
                "type": "result",
                "is_error": True,
                "modelUsage": {"retry-model": {"costUSD": 0.3}},
            },
            {
                "type": "result",
                "subtype": "success",
                "total_cost_usd": 1.0,
                "modelUsage": {"requested": {"inputTokens": 2, "outputTokens": 3, "costUSD": 1.0}},
            },
        ],
        "requested",
    )
    assert parsed["completed"] is True
    assert parsed["reported_models"] == ["different-helper", "retry-model", "requested"]
    assert parsed["usage"]["cost_usd"] == 1.0
    assert parsed["usage"]["input_tokens"] == 2


_SESSION_ID = "01a04e23-e187-7e23-a83a-7906b6b03925"


_STARTED_AT = "2026-08-29T15:29:28Z"


def _write_session(
    base, workspace, *, day="2026/08/29", name=None, contexts=None, metadata_id=_SESSION_ID
):
    path = base / day / (name or f"rollout-2026-08-29T11-29-29-{_SESSION_ID}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [{"type": "session_meta", "payload": {"id": metadata_id}}]
    records.extend(
        {"type": "turn_context", "payload": payload}
        for payload in (
            contexts
            if contexts is not None
            else [{"model": "gpt-6.2-sol", "effort": "xhigh", "cwd": str(workspace)}]
        )
    )
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")
    return path


def test_local_codex_session_reports_exact_workspace_model_and_effort(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    source = _write_session(base, workspace)
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["source"] == "codex_local_session_turn_context"
    assert result["session_file"] == str(source)
    assert result["session_id"] == _SESSION_ID
    assert result["matched_workspace"] is True
    assert result["reported_models"] == ["gpt-6.2-sol"]
    assert result["reported_efforts"] == ["xhigh"]
    assert "separate subagent sessions" in result["limitations"][0]


@pytest.mark.parametrize("day", ["2026/08/28", "2026/08/29", "2026/08/30"])
def test_session_lookup_covers_timezone_adjacent_dates(tmp_path, day):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    _write_session(base, workspace, day=day)
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["reported_models"] == ["gpt-6.2-sol"]


def test_session_lookup_uses_timestamp_timezone_and_never_scans_other_dates(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    _write_session(base, workspace, day="2026/08/28")
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, "2026-08-29T00:30:00+14:00", workspace, sessions_base=base
    )
    assert result["matched_workspace"] is True
    unrelated = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, "2026-09-01T00:00:00Z", workspace, sessions_base=base
    )
    assert unrelated["source"] == "unavailable"
    assert unrelated["reported_models"] == []


@pytest.mark.parametrize(
    "cwd", ["/another/workspace", "relative/workspace", None, {"path": "/workspace"}]
)
def test_session_with_mismatched_or_invalid_cwd_cannot_claim_verification(tmp_path, cwd):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    _write_session(
        base, workspace, contexts=[{"cwd": cwd, "model": "gpt-6.2-sol", "effort": "xhigh"}]
    )
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["source"] == "unavailable"
    assert result["matched_workspace"] is False
    assert result["reported_models"] == []
    assert result["reported_efforts"] == []


def test_session_collects_all_matching_observations_and_ignores_other_workspaces(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    _write_session(
        base,
        workspace,
        contexts=[
            {"cwd": "/unrelated", "model": "unrelated-model", "effort": "low"},
            {"cwd": str(workspace), "model": "gpt-6.2-sol", "effort": "xhigh"},
            {"cwd": str(workspace), "model": "gpt-6.2-sol", "effort": "xhigh"},
            {"cwd": str(workspace), "model": "unexpected-model", "effort": "high"},
        ],
    )
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["reported_models"] == ["gpt-6.2-sol", "unexpected-model"]
    assert result["reported_efforts"] == ["xhigh", "high"]
    assert any("Ignored 1 turn_context" in limitation for limitation in result["limitations"])


@pytest.mark.parametrize(
    "session_id",
    [None, "", "../" + _SESSION_ID, _SESSION_ID + "/../../secret", "not-a-uuid", _SESSION_ID + "*"],
)
def test_invalid_session_uuid_is_rejected_before_filesystem_lookup(
    tmp_path, monkeypatch, session_id
):
    def forbidden_lookup(*args, **kwargs):
        pytest.fail("Invalid UUID must never be used in a filesystem lookup")

    monkeypatch.setattr(Path, "glob", forbidden_lookup)
    result = telemetry.collect_session_provenance(
        "codex", session_id, _STARTED_AT, tmp_path, sessions_base=tmp_path
    )
    assert result["source"] == "unavailable"
    assert result["reported_models"] == []
    assert any("canonical UUID" in limitation for limitation in result["limitations"])


def test_missing_or_unsupported_session_provenance_is_unavailable(tmp_path):
    for harness, started in [
        ("claude", _STARTED_AT),
        ("codex", "invalid"),
        ("codex", None),
        ("codex", _STARTED_AT),
    ]:
        result = telemetry.collect_session_provenance(
            harness, _SESSION_ID, started, tmp_path, sessions_base=tmp_path / "missing"
        )
        assert result["source"] == "unavailable"
        assert result["matched_workspace"] is False
        assert result["reported_models"] == []
        assert result["reported_efforts"] == []


def test_wrong_session_metadata_and_ambiguous_files_are_not_trusted(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    _write_session(base, workspace, metadata_id="01a04e23-e187-7e23-a83a-7906b6b03926")
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["source"] == "unavailable"
    assert result["reported_models"] == []
    assert any("metadata id" in limitation for limitation in result["limitations"])
    _write_session(base, workspace, name=f"rollout-duplicate-{_SESSION_ID}.jsonl")
    ambiguous = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert ambiguous["reported_models"] == []
    assert any("ambiguous" in limitation for limitation in ambiguous["limitations"])


def test_session_file_symlink_cannot_escape_bounded_sessions_base(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    outside = _write_session(tmp_path / "outside", workspace)
    link = base / "2026/08/29" / outside.name
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["source"] == "unavailable"
    assert result["reported_models"] == []


def test_malformed_session_records_and_missing_effort_are_explicit(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    path = _write_session(
        base, workspace, contexts=[{"cwd": str(workspace), "model": "gpt-6.2-sol"}]
    )
    with path.open("a") as stream:
        stream.write("not-json\n")
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["reported_models"] == ["gpt-6.2-sol"]
    assert result["reported_efforts"] == []
    assert any("malformed" in limitation for limitation in result["limitations"])
    assert any("both model and effort" in limitation for limitation in result["limitations"])


def test_claude_cache_write_ttls_and_service_tier_preserve_zero_and_unknown():
    usage = telemetry.parse_events(
        "claude",
        [
            {
                "type": "result",
                "subtype": "success",
                "usage": {
                    "input_tokens": 2,
                    "output_tokens": 3,
                    "cache_read_input_tokens": 7,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 0,
                        "ephemeral_1h_input_tokens": 11,
                    },
                    "service_tier": "standard",
                },
            }
        ],
        "model",
    )["usage"]
    assert usage["cache_creation_5m_input_tokens"] == 0
    assert usage["cache_creation_1h_input_tokens"] == 11
    assert usage["cache_creation_input_tokens"] == 11
    assert usage["input_tokens"] == 20
    assert usage["service_tier"] == "standard"
    unknown = telemetry.parse_events(
        "codex",
        [
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 10, "output_tokens": 3, "cache_write_input_tokens": 8},
            }
        ],
        "model",
    )["usage"]
    assert unknown["cache_creation_input_tokens"] == 8
    assert unknown["cache_creation_5m_input_tokens"] is None
    assert unknown["cache_creation_1h_input_tokens"] is None
    assert unknown["service_tier"] is None


def test_reconciled_final_iterations_replace_partial_assistant_counts():
    iteration = {
        "input_tokens": 2,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 20,
        "output_tokens": 11,
        "cache_creation": {"ephemeral_5m_input_tokens": 15, "ephemeral_1h_input_tokens": 5},
    }
    final_usage = {
        "input_tokens": 4,
        "cache_read_input_tokens": 200,
        "cache_creation_input_tokens": 40,
        "output_tokens": 22,
        "cache_creation": {"ephemeral_5m_input_tokens": 30, "ephemeral_1h_input_tokens": 10},
        "service_tier": "standard",
        "iterations": [iteration, iteration],
    }
    result = telemetry.parse_events(
        "claude",
        [
            {
                "type": "assistant",
                "message": {
                    "id": "a",
                    "model": "custom-model",
                    "usage": {**iteration, "output_tokens": 1},
                },
            },
            {
                "type": "result",
                "subtype": "success",
                "usage": final_usage,
                "modelUsage": {
                    "custom-model": {
                        "inputTokens": 4,
                        "outputTokens": 22,
                        "cacheReadInputTokens": 200,
                        "cacheCreationInputTokens": 40,
                    }
                },
            },
        ],
        "custom-model",
    )
    usage = result["usage"]
    assert usage["input_tokens"] == 244
    assert usage["output_tokens"] == 22
    assert usage["request_usage_reconciled"] is True
    assert usage["request_usage_coverage"] == "complete"
    assert len(usage["request_usage"]) == 2
    assert [request["output_tokens"] for request in usage["request_usage"]] == [11, 11]
    assert [request["context_tokens"] for request in usage["request_usage"]] == [122, 122]
    assert all(
        request["model"] == "custom-model"
        and request["model_source"] == "single_model_final_aggregate"
        for request in usage["request_usage"]
    )
    assert all(request["service_tier"] == "standard" for request in usage["request_usage"])
    assert usage["model_usage"]["custom-model"]["cache_creation_5m_input_tokens"] is None


def test_nonreconciled_iterations_never_claim_complete_request_pricing():
    usage = telemetry.parse_events(
        "claude",
        [
            {
                "type": "result",
                "subtype": "success",
                "usage": {
                    "input_tokens": 20,
                    "output_tokens": 10,
                    "iterations": [{"input_tokens": 20, "output_tokens": 1}],
                },
                "modelUsage": {"a": {}, "b": {}},
            }
        ],
        "a",
    )["usage"]
    assert usage["output_tokens"] == 10
    assert usage["request_usage_reconciled"] is False
    assert usage["request_usage_coverage"] == "partial"
    assert usage["request_usage"][0]["coverage"] == "partial"
    assert usage["request_usage"][0]["model"] is None
    assert usage["request_usage"][0]["model_source"] == "unreported"


def test_dedup_assistant_request_snapshots_are_partial_without_terminal_message():
    def message(output):
        return {
            "type": "assistant",
            "request_id": "req-id",
            "message": {
                "id": "a",
                "model": "custom-model",
                "stop_reason": None,
                "usage": {"input_tokens": 2, "output_tokens": output, "service_tier": "priority"},
            },
        }

    usage = telemetry.parse_events(
        "claude",
        [
            message(1),
            message(5),
            {
                "type": "result",
                "subtype": "success",
                "usage": {"input_tokens": 2, "output_tokens": 5},
            },
        ],
        "custom-model",
    )["usage"]
    assert len(usage["request_usage"]) == 1
    assert usage["request_usage"][0]["request_id"] == "req-id"
    assert usage["request_usage"][0]["output_tokens"] == 5
    assert usage["request_usage"][0]["service_tier"] == "priority"
    assert usage["request_usage_reconciled"] is True
    assert usage["request_usage_coverage"] == "partial"


def _append_token_snapshot(path, cumulative, last):
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": cumulative, "last_token_usage": last},
                    },
                }
            )
            + "\n"
        )


def test_session_partial_usage_uses_last_snapshot_and_dedups_requests(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    path = _write_session(base, workspace)
    first = {
        "input_tokens": 100,
        "cached_input_tokens": 20,
        "cache_write_input_tokens": 60,
        "output_tokens": 10,
        "reasoning_output_tokens": 4,
        "total_tokens": 110,
    }
    second = {key: 2 * value for key, value in first.items()}
    for cumulative in (first, first, second, second):
        _append_token_snapshot(path, cumulative, first)
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    usage = result["usage"]
    assert usage["coverage"] == "partial_session"
    assert usage["input_tokens"] == 200
    assert usage["cached_input_tokens"] == 40
    assert usage["cache_creation_input_tokens"] == 120
    assert usage["output_tokens"] == 20
    assert usage["reasoning_tokens"] == 8
    assert usage["total_tokens"] == 220
    assert usage["cost_usd"] is None
    assert usage["service_tier"] is None
    assert usage["request_usage_reconciled"] is True
    assert usage["request_usage_coverage"] == "complete"
    assert len(usage["request_usage"]) == 2
    assert all(
        request["context_tokens"] == 100 and request["model"] == "gpt-6.2-sol"
        for request in usage["request_usage"]
    )


def test_session_missing_request_history_is_partial_even_with_cumulative_totals(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    path = _write_session(base, workspace)
    _append_token_snapshot(
        path, {"input_tokens": 200, "output_tokens": 20}, {"input_tokens": 100, "output_tokens": 10}
    )
    usage = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )["usage"]
    assert usage["input_tokens"] == 200
    assert usage["request_usage_reconciled"] is False
    assert usage["request_usage_coverage"] == "partial"
    assert usage["request_usage"][0]["complete"] is False


def test_session_token_usage_needs_active_matching_workspace_context(tmp_path):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    path = _write_session(base, workspace)
    _append_token_snapshot(
        path, {"input_tokens": 100, "output_tokens": 10}, {"input_tokens": 100, "output_tokens": 10}
    )
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "turn_context",
                    "payload": {"cwd": "/other", "model": "other", "effort": "low"},
                }
            )
            + "\n"
        )
    _append_token_snapshot(
        path,
        {"input_tokens": 999, "output_tokens": 999},
        {"input_tokens": 899, "output_tokens": 989},
    )
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["reported_models"] == ["gpt-6.2-sol"]
    assert result["usage"]["input_tokens"] == 100
    assert result["usage"]["output_tokens"] == 10


def test_transcript_tail_is_bounded_without_truncating_model_or_usage_audit(monkeypatch):
    monkeypatch.setattr(usage, "MAX_TRANSCRIPT_CHARS", 64)
    monkeypatch.setattr(usage, "MAX_TRANSCRIPT_MESSAGES", 2)
    events = [
        {
            "type": "assistant",
            "message": {
                "id": "early",
                "model": "unexpected-model",
                "content": [{"type": "text", "text": "early text"}],
            },
        }
    ]
    events += [
        {
            "type": "assistant",
            "message": {
                "id": str(index),
                "model": "requested",
                "content": [{"type": "text", "text": "x" * 100}],
            },
        }
        for index in range(20)
    ]
    events.append(
        {
            "type": "result",
            "subtype": "success",
            "result": "final answer",
            "usage": {"input_tokens": 200, "output_tokens": 20},
        }
    )
    parsed = telemetry.parse_events("claude", iter(events), "requested")
    assert parsed["completed"] is True
    assert parsed["transcript_truncated"] is True
    assert len(parsed["messages"]) <= 2
    assert sum(len(message["text"]) for message in parsed["messages"]) <= 64
    assert parsed["messages"][-1]["text"] == "final answer"
    assert parsed["reported_models"] == ["unexpected-model", "requested"]
    assert parsed["usage"]["input_tokens"] == 200
    assert parsed["usage"]["coverage"] == "reported_snapshot"
    assert parsed["event_stream"]["complete"] is True


def test_opencode_events_are_read_in_a_single_pass():
    records = [
        {"type": "text", "part": {"id": "text", "text": "answer"}},
        {
            "type": "step_finish",
            "part": {
                "id": "step",
                "reason": "stop",
                "tokens": {
                    "input": 10,
                    "output": 2,
                    "reasoning": 1,
                    "cache": {"read": 0, "write": 0},
                },
            },
        },
    ]
    parsed = telemetry.parse_events("opencode", iter(records), "requested")
    assert parsed["completed"] is True
    assert parsed["trace_event_count"] == 2
    assert parsed["usage"]["total_tokens"] == 13
    assert [message["text"] for message in parsed["messages"]] == ["answer"]


def test_open_code_inflight_step_counters_are_not_complete_run_accounting():
    parsed = telemetry.parse_events(
        "opencode",
        iter(
            [
                {
                    "type": "step_finish",
                    "part": {
                        "id": "step",
                        "reason": "tool-calls",
                        "tokens": {
                            "input": 10,
                            "output": 2,
                            "reasoning": 1,
                            "cache": {"read": 0, "write": 0},
                        },
                    },
                },
            ]
        ),
        "requested",
    )
    assert parsed["completed"] is False
    assert parsed["usage"]["request_usage_reconciled"] is True
    assert parsed["usage"]["coverage"] == "partial"


def test_session_file_over_former_size_limit_keeps_late_model_and_usage(tmp_path, monkeypatch):
    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    path = _write_session(base, workspace)
    with path.open("a") as handle:
        handle.write(
            json.dumps(
                {"type": "event_msg", "payload": {"type": "tool_output", "text": "x" * 1000}}
            )
            + "\n"
        )
        handle.write(
            json.dumps(
                {
                    "type": "turn_context",
                    "payload": {
                        "cwd": str(workspace),
                        "model": "late-unexpected-model",
                        "effort": "low",
                    },
                }
            )
            + "\n"
        )
    _append_token_snapshot(
        path, {"input_tokens": 200, "output_tokens": 20}, {"input_tokens": 200, "output_tokens": 20}
    )
    target = path.resolve()
    original_stat = Path.stat

    def oversized_stat(candidate, *args, **kwargs):
        value = original_stat(candidate, *args, **kwargs)
        if candidate == target:
            fields = list(value)
            fields[6] = 64 * 1024 * 1024 + 1
            return os.stat_result(fields)
        return value

    monkeypatch.setattr(Path, "stat", oversized_stat)
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["reported_models"] == ["gpt-6.2-sol", "late-unexpected-model"]
    assert result["reported_efforts"] == ["xhigh", "low"]
    assert result["usage"]["input_tokens"] == 200
    assert result["event_stream"]["complete"] is True


def test_session_gap_invalidates_stale_context_but_later_context_recovers(tmp_path, monkeypatch):
    import hc.store as store_module

    base, workspace = tmp_path / "sessions", tmp_path / "workspace"
    path = _write_session(base, workspace)
    _append_token_snapshot(
        path, {"input_tokens": 100, "output_tokens": 10}, {"input_tokens": 100, "output_tokens": 10}
    )
    with path.open("a") as handle:
        handle.write(json.dumps({"type": "event_msg", "payload": {"text": "x" * 2000}}) + "\n")
    _append_token_snapshot(
        path,
        {"input_tokens": 9999, "output_tokens": 9999},
        {"input_tokens": 9999, "output_tokens": 9999},
    )
    with path.open("a") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "turn_context",
                    "payload": {"cwd": str(workspace), "model": "later", "effort": "high"},
                }
            )
            + "\n"
        )
    _append_token_snapshot(
        path, {"input_tokens": 300, "output_tokens": 30}, {"input_tokens": 200, "output_tokens": 20}
    )
    monkeypatch.setattr(store_module, "MAX_EVENT_RECORD_BYTES", 512)
    result = telemetry.collect_session_provenance(
        "codex", _SESSION_ID, _STARTED_AT, workspace, sessions_base=base
    )
    assert result["reported_models"] == ["gpt-6.2-sol", "later"]
    assert result["usage"]["input_tokens"] == 300
    assert len(result["usage"]["request_usage"]) == 2
    assert result["event_stream"]["complete"] is False
    assert result["usage"]["event_stream"]["complete"] is False


def _claude_synthetic_error_message(
    *,
    model="<synthetic>",
    text="API Error: Request rejected (429): input token limit 2,000,000/min",
    input_tokens=0,
    error_code=None,
    request_id=None,
):
    return {
        "type": "assistant",
        "error": error_code,
        **({"request_id": request_id} if request_id else {}),
        "message": {
            "id": "local-api-error",
            "model": model,
            "role": "assistant",
            "type": "message",
            "stop_reason": "stop_sequence",
            "stop_sequence": "",
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            "content": [{"type": "text", "text": text}],
        },
    }


_MODEL_NOT_FOUND_ERROR = (
    "There's an issue with the selected model (claude-opus-5-5). "
    "It may not exist or you may not have access to it. Run --model to pick a different model."
)


@pytest.mark.parametrize(
    "error,error_code",
    [
        (
            "API Error: Request rejected (429): this request exceeds 2,000,000 input tokens per minute",
            None,
        ),
        (_MODEL_NOT_FOUND_ERROR, "model_not_found"),
    ],
)
def test_claude_native_synthetic_error_preserves_full_usage_and_later_notifications(
    error, error_code
):
    model = "claude-opus-5-5"
    parsed = telemetry.parse_events(
        "claude",
        [
            {"type": "system", "subtype": "init", "model": model},
            _claude_synthetic_error_message(text=error, error_code=error_code),
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "result": error,
                "error": None,
                "errors": None,
                "terminal_reason": "api_error",
                "total_cost_usd": 22.74016750000001,
                "usage": {
                    "input_tokens": 454,
                    "cache_creation_input_tokens": 671625,
                    "cache_read_input_tokens": 22128873,
                    "output_tokens": 265472,
                    "output_tokens_details": {"thinking_tokens": 129376},
                },
                "modelUsage": {
                    model: {
                        "inputTokens": 7894,
                        "outputTokens": 289268,
                        "cacheReadInputTokens": 22443845,
                        "cacheCreationInputTokens": 679532,
                        "costUSD": 22.74016750000001,
                        "costBasis": "unknown",
                    }
                },
            },
            {"type": "system", "subtype": "background_tasks_changed"},
            {"type": "system", "subtype": "task_updated"},
            {"type": "system", "subtype": "task_notification"},
        ],
        model,
    )
    assert parsed["completed"] is False
    assert parsed["error"] == error
    assert parsed["terminal_reason"] == "api_error"
    assert parsed["reported_models"] == [model]
    assert parsed["synthetic_error_count"] == 1
    assert parsed["synthetic_terminal_error"] is True
    assert parsed["event_stream"]["complete"] is True
    assert parsed["messages"][-1]["text"] == error
    usage = parsed["usage"]
    assert usage["input_tokens"] == 22800952
    assert usage["output_tokens"] == 265472
    assert usage["reasoning_tokens"] == 129376
    assert usage["cost_usd"] == 22.74016750000001
    assert usage["model_usage"][model]["input_tokens"] == 23131271
    assert usage["model_usage"][model]["output_tokens"] == 289268
    assert "<synthetic>" not in usage["model_usage"]


def test_claude_api_errors_keep_the_request_id_needed_to_report_them():
    error = "API Error: 400 Output blocked by content filtering policy"
    session = "319f9818-7029-4a46-93bb-ff36e7c01a0b"
    events = [
        {"type": "system", "subtype": "init", "session_id": session},
        _claude_synthetic_error_message(text=error, request_id="req_011Ceyn3D1UHmwttpk3FMvav"),
    ]
    parsed = telemetry.parse_events("claude", events, "claude-haiku-5-5")
    assert parsed["api_errors"] == [
        {"message": error, "request_id": "req_011Ceyn3D1UHmwttpk3FMvav"}
    ]
    assert parsed["session_id"] == session
    assert telemetry.claude_api_errors(events) == parsed["api_errors"]


def test_claude_synthetic_error_is_not_a_billable_request_without_final_result():
    model = "requested"
    parsed = telemetry.parse_events(
        "claude",
        [
            {
                "type": "assistant",
                "message": {
                    "id": "real",
                    "model": model,
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 2,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                },
            },
            _claude_synthetic_error_message(),
        ],
        model,
    )
    assert parsed["error"].startswith("API Error: Request rejected (429)")
    assert parsed["completed"] is False
    assert parsed["reported_models"] == [model]
    assert parsed["usage"]["input_tokens"] == 10
    assert len(parsed["usage"]["request_usage"]) == 1
    assert parsed["usage"]["request_usage"][0]["model"] == model


@pytest.mark.parametrize(
    "harness,message",
    [
        ("custom", _claude_synthetic_error_message()),
        ("claude", _claude_synthetic_error_message(model="unexpected-model")),
        ("claude", _claude_synthetic_error_message(model="<Synthetic>")),
        ("claude", _claude_synthetic_error_message(input_tokens=1)),
        ("claude", _claude_synthetic_error_message(text="Ordinary assistant output")),
        ("claude", _claude_synthetic_error_message(text=_MODEL_NOT_FOUND_ERROR)),
        (
            "claude",
            _claude_synthetic_error_message(
                text=_MODEL_NOT_FOUND_ERROR, error_code="unrecognized_error"
            ),
        ),
        (
            "claude",
            _claude_synthetic_error_message(
                text=_MODEL_NOT_FOUND_ERROR, error_code="model_not_found", input_tokens=1
            ),
        ),
        (
            "claude",
            _claude_synthetic_error_message(
                text=_MODEL_NOT_FOUND_ERROR,
                error_code="model_not_found",
                model="unexpected-model",
            ),
        ),
    ],
)
def test_synthetic_error_classification_does_not_hide_other_model_evidence(harness, message):
    parsed = telemetry.parse_events(harness, [message], "requested")
    assert parsed["reported_models"] == [message["message"]["model"]]
    assert parsed["synthetic_error_count"] == 0
    assert parsed["synthetic_terminal_error"] is False


def test_synthetic_error_exemption_does_not_filter_authoritative_model_usage_keys():
    parsed = telemetry.parse_events(
        "claude",
        [
            _claude_synthetic_error_message(),
            {
                "type": "result",
                "is_error": True,
                "result": "API Error: rejected",
                "modelUsage": {
                    "unexpected-model": {"inputTokens": 10},
                    "<synthetic>": {"inputTokens": 1},
                },
            },
        ],
        "requested",
    )
    assert parsed["reported_models"] == ["unexpected-model", "<synthetic>"]
    assert parsed["error"] == "API Error: rejected"


def test_grok_stream_json_normalizes_exclusive_input_and_execution_metrics():
    events = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": "6df624b9-08ed-4e92-bf1e-44ff7447e654",
            "model": "grok-4.7",
        },
        {"type": "thinking", "subtype": "delta", "text": "private thought"},
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
        },
        {
            "type": "result",
            "subtype": "success",
            "duration_ms": 3672,
            "duration_api_ms": 3500,
            "is_error": False,
            "result": "Done.",
            "session_id": "6df624b9-08ed-4e92-bf1e-44ff7447e654",
            "usage": {
                "inputTokens": 11252,
                "outputTokens": 208,
                "cacheReadTokens": 24576,
                "cacheWriteTokens": 0,
                "reasoningTokens": 108,
            },
        },
    ]
    parsed = telemetry.parse_events("grok", events, "grok-4.7")
    assert parsed["completed"] is True
    assert parsed["error"] is None
    assert parsed["reported_models"] == ["grok-4.7"]
    assert parsed["session_id"] == "6df624b9-08ed-4e92-bf1e-44ff7447e654"
    usage = parsed["usage"]
    assert usage["uncached_input_tokens"] == 11252
    assert usage["cached_input_tokens"] == 24576
    assert usage["cache_creation_input_tokens"] == 0
    assert usage["input_tokens"] == 35828
    assert usage["output_tokens"] == 208
    assert usage["reasoning_tokens"] == 108
    assert usage["total_tokens"] == 36036
    assert parsed["execution_metrics"]["source"] == "grok_result"
    assert parsed["execution_metrics"]["harness_duration_ms"] == 3672
    assert parsed["execution_metrics"]["api_duration_ms"] == 3500
