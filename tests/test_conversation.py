import json
from copy import deepcopy

import pytest

from hc import conversation


@pytest.fixture
def run():
    return {"id": "run-1", "harness": "codex", "messages": []}


def events(root, *records):
    path = root / "events.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def codex_text(text, identity="message-1", **fields):
    return {
        "type": "item.completed",
        "item": {"id": identity, "type": "agent_message", "text": text},
        **fields,
    }


def claude_message(role, content, identity="message-1"):
    return {"type": role, "message": {"id": identity, "role": role, "content": content}}


def stream(kind, **fields):
    return {"type": "stream_event", "event": {"type": kind, **fields}}


def tools(result):
    return [entry for entry in result["entries"] if entry["role"] == "tool"]


def test_codex_assistant_schema_timestamp_and_repeatable_identity(tmp_path, run):
    events(tmp_path, codex_text("Delivered report", timestamp="2026-08-30T20:00:00Z"))
    result = conversation.build_conversation(tmp_path, run)
    assert result["version"] == 1
    assert result["events_read"] == 1
    assert result["hidden_events"] == 0
    assert result["source"]
    assert result["truncated"] is False
    assert result["warnings"] == []
    (entry,) = result["entries"]
    assert entry["role"] == "assistant"
    assert entry["text"] == "Delivered report"
    assert entry["timestamp"] == "2026-08-30T20:00:00Z"
    assert entry["tool_name"] is entry["tool_status"] is None
    assert entry["tool_input"] == entry["tool_output"] == ""
    assert isinstance(entry["raw"], str)
    assert entry["truncated"] is False
    assert entry["id"]
    assert conversation.build_conversation(tmp_path, run) == result


def test_codex_command_lifecycle_coalesces_preserving_id(tmp_path, run):
    item = {"id": "command-1", "type": "command_execution", "command": "rg pattern source"}
    events(tmp_path, {"type": "item.started", "item": {**item, "status": "in_progress"}})
    first = tools(conversation.build_conversation(tmp_path, run))[0]
    assert first["tool_status"] == "running"
    events(
        tmp_path,
        {"type": "item.started", "item": {**item, "status": "in_progress"}},
        {"type": "item.updated", "item": {**item, "aggregated_output": "partial"}},
        {
            "type": "item.completed",
            "item": {
                **item,
                "aggregated_output": "matching line",
                "exit_code": 0,
                "status": "completed",
            },
        },
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert entry["id"] == first["id"]
    assert entry["tool_status"] == "completed"
    assert "rg pattern source" in entry["tool_input"]
    assert entry["tool_output"] == "matching line"


def test_codex_tool_failure_and_unknown_status_are_not_success(tmp_path, run):
    events(
        tmp_path,
        {
            "type": "item.completed",
            "item": {
                "id": "failed",
                "type": "command_execution",
                "command": "false",
                "exit_code": 1,
                "aggregated_output": "command failed",
            },
        },
        {
            "type": "item.updated",
            "item": {
                "id": "unknown",
                "type": "command_execution",
                "command": "status unavailable",
            },
        },
    )
    failed, unknown = tools(conversation.build_conversation(tmp_path, run))
    assert failed["tool_status"] == "failed"
    assert unknown["tool_status"] == "unknown"
    assert unknown["timestamp"] is None


def test_codex_mcp_call_preserves_tool_arguments_and_result(tmp_path, run):
    events(
        tmp_path,
        {
            "type": "item.completed",
            "item": {
                "id": "mcp-1",
                "type": "mcp_tool_call",
                "server": "catalog",
                "tool": "lookup",
                "arguments": {"name": "example"},
                "result": {"content": [{"type": "text", "text": "found"}]},
                "status": "completed",
            },
        },
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert "lookup" in entry["tool_name"]
    assert "example" in entry["tool_input"]
    assert "found" in entry["tool_output"]
    assert entry["tool_status"] == "completed"


def test_nested_mcp_error_overrides_completed_item_status(tmp_path, run):
    events(
        tmp_path,
        {
            "type": "item.completed",
            "item": {
                "id": "mcp-error",
                "type": "mcp_tool_call",
                "server": "catalog",
                "tool": "lookup",
                "status": "completed",
                "arguments": {"name": "missing"},
                "result": {"isError": True, "content": [{"type": "text", "text": "Lookup failed"}]},
            },
        },
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert entry["tool_status"] == "failed"
    assert entry["tool_output"] == "Lookup failed"


def test_response_item_function_call_and_output_pair_by_call_id(tmp_path, run):
    call = {
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "call_id": "call-1",
            "name": "read_file",
            "arguments": '{"path":"report.txt"}',
        },
    }
    events(tmp_path, call)
    (first,) = tools(conversation.build_conversation(tmp_path, run))
    events(
        tmp_path,
        call,
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "Report content",
            },
        },
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert entry["id"] == first["id"]
    assert entry["tool_name"] == "read_file"
    assert json.loads(entry["tool_input"]) == {"path": "report.txt"}
    assert entry["tool_output"] == "Report content"
    assert entry["tool_status"] == "completed"


def test_json_string_tool_arguments_receive_the_same_privacy_filter_as_objects(tmp_path, run):
    hidden = {"type": "image", "data": "PRIVATE_BASE64"}
    events(
        tmp_path,
        *(
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": f"call-{index}",
                    "name": "inspect_asset",
                    "arguments": arguments,
                },
            }
            for index, arguments in enumerate((json.dumps(hidden), hidden))
        ),
    )
    result = conversation.build_conversation(tmp_path, run)
    assert "PRIVATE_BASE64" not in json.dumps(result)
    string_entry, object_entry = tools(result)
    assert string_entry["tool_input"] == object_entry["tool_input"]


def test_json_string_tool_output_filters_binary_blocks_but_preserves_ordinary_json(tmp_path, run):
    literal_json = '{"answer":42}'
    events(
        tmp_path,
        *(
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": f"call-{index}",
                    "output": output,
                },
            }
            for index, output in enumerate(
                (
                    json.dumps([{"type": "image", "data": "PRIVATE_BASE64"}]),
                    literal_json,
                )
            )
        ),
    )
    result = conversation.build_conversation(tmp_path, run)
    assert "PRIVATE_BASE64" not in json.dumps(result)
    hidden, ordinary = tools(result)
    assert hidden["tool_output"] == ""
    assert ordinary["tool_output"] == literal_json


def test_codex_file_change_is_a_tool_entry_with_changed_path(tmp_path, run):
    events(
        tmp_path,
        {
            "type": "item.completed",
            "item": {
                "id": "patch-1",
                "type": "file_change",
                "status": "completed",
                "changes": [{"path": "src/report.py", "kind": "update"}],
            },
        },
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert "src/report.py" in entry["text"] + entry["tool_input"] + entry["tool_output"]
    assert entry["tool_status"] == "completed"


def test_claude_user_and_assistant_text_keep_conversation_order(tmp_path, run):
    run["harness"] = "claude-code"
    events(
        tmp_path,
        claude_message("user", [{"type": "text", "text": "Build a report"}], "user-1"),
        claude_message("assistant", [{"type": "text", "text": "Report ready"}]),
        {"type": "result", "subtype": "success", "result": "Report ready"},
    )
    result = conversation.build_conversation(tmp_path, run)
    assert [(entry["role"], entry["text"]) for entry in result["entries"]] == [
        ("user", "Build a report"),
        ("assistant", "Report ready"),
    ]


def test_claude_independent_envelopes_sharing_message_id_keep_text_and_tool(tmp_path, run):
    run["harness"] = "claude-code"
    blocks = [
        {"type": "thinking", "thinking": "PRIVATE_CHAIN", "signature": "PRIVATE_SIGNATURE"},
        {"type": "text", "text": "Reading the report"},
        {"type": "tool_use", "id": "call-1", "name": "Read", "input": {"file_path": "report.txt"}},
    ]
    envelopes = [
        {**claude_message("assistant", [block]), "uuid": f"envelope-{index}"}
        for index, block in enumerate(blocks)
    ]
    events(
        tmp_path,
        *envelopes,
        claude_message(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-1",
                    "content": "Report data",
                    "is_error": False,
                }
            ],
            "result-1",
        ),
    )
    result = conversation.build_conversation(tmp_path, run)
    assert [entry["text"] for entry in result["entries"] if entry["role"] == "assistant"] == [
        "Reading the report",
    ]
    (entry,) = tools(result)
    assert entry["tool_name"] == "Read"
    assert "report.txt" in entry["tool_input"]
    assert entry["tool_output"] == "Report data"
    assert entry["tool_status"] == "completed"
    assert "PRIVATE_" not in json.dumps(result)


def test_claude_synthetic_context_summary_is_status_not_user_message(tmp_path, run):
    run["harness"] = "claude-code"
    events(
        tmp_path,
        {
            **claude_message("user", [{"type": "text", "text": "Prior context was compacted"}]),
            "isSynthetic": True,
        },
    )
    (entry,) = conversation.build_conversation(tmp_path, run)["entries"]
    assert entry["role"] == "status"
    assert "Prior context was compacted" in entry["text"]


def test_claude_tool_use_and_error_result_join_by_call_id(tmp_path, run):
    run["harness"] = "claude-code"
    start = claude_message(
        "assistant",
        [
            {
                "type": "tool_use",
                "id": "call-1",
                "name": "Read",
                "input": {"file_path": "missing.txt"},
            }
        ],
    )
    events(tmp_path, start)
    first = tools(conversation.build_conversation(tmp_path, run))[0]
    events(
        tmp_path,
        start,
        claude_message(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-1",
                    "content": "File not found",
                    "is_error": True,
                }
            ],
            "result-1",
        ),
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert entry["id"] == first["id"]
    assert entry["tool_name"] == "Read"
    assert "missing.txt" in entry["tool_input"]
    assert "File not found" in entry["tool_output"]
    assert entry["tool_status"] == "failed"


def test_claude_streamed_text_is_not_duplicated_by_final_message(tmp_path, run):
    run["harness"] = "claude-code"
    records = [
        stream("message_start", message={"id": "message-1", "role": "assistant", "content": []}),
        stream("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        stream("content_block_delta", index=0, delta={"type": "text_delta", "text": "Report "}),
        stream("content_block_delta", index=0, delta={"type": "text_delta", "text": "ready"}),
        stream("content_block_stop", index=0),
    ]
    events(tmp_path, *records)
    (first,) = conversation.build_conversation(tmp_path, run)["entries"]
    assert first["text"] == "Report ready"
    events(
        tmp_path, *records, claude_message("assistant", [{"type": "text", "text": "Report ready"}])
    )
    (final,) = conversation.build_conversation(tmp_path, run)["entries"]
    assert final["text"] == "Report ready"
    assert final["id"] == first["id"]


def test_claude_streamed_tool_json_accumulates_without_duplicate_call(tmp_path, run):
    run["harness"] = "claude-code"
    events(
        tmp_path,
        stream("message_start", message={"id": "message-1", "role": "assistant", "content": []}),
        stream(
            "content_block_start",
            index=0,
            content_block={
                "type": "tool_use",
                "id": "call-1",
                "name": "Read",
                "input": {},
            },
        ),
        stream(
            "content_block_delta",
            index=0,
            delta={"type": "input_json_delta", "partial_json": '{"file_'},
        ),
        stream(
            "content_block_delta",
            index=0,
            delta={"type": "input_json_delta", "partial_json": 'path":"report.txt"}'},
        ),
        stream("content_block_stop", index=0),
        claude_message(
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "call-1",
                    "name": "Read",
                    "input": {"file_path": "report.txt"},
                }
            ],
        ),
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert json.loads(entry["tool_input"]) == {"file_path": "report.txt"}
    assert entry["tool_name"] == "Read"
    assert entry["tool_status"] == "running"


def test_incomplete_streamed_tool_json_is_not_displayed_before_sanitization(tmp_path, run):
    run["harness"] = "claude-code"
    records = [
        stream("message_start", message={"id": "message-1", "role": "assistant", "content": []}),
        stream(
            "content_block_start",
            index=0,
            content_block={
                "type": "tool_use",
                "id": "call-1",
                "name": "InspectAsset",
                "input": {},
            },
        ),
        stream(
            "content_block_delta",
            index=0,
            delta={
                "type": "input_json_delta",
                "partial_json": '{"type":"image","data":"PRIVATE_BASE64',
            },
        ),
    ]
    events(tmp_path, *records)
    result = conversation.build_conversation(tmp_path, run)
    (entry,) = tools(result)
    assert entry["tool_name"] == "InspectAsset"
    assert entry["tool_status"] == "running"
    assert entry["tool_input"] == ""
    assert "PRIVATE_BASE64" not in json.dumps(result)
    events(
        tmp_path,
        *records,
        stream(
            "content_block_delta",
            index=0,
            delta={"type": "input_json_delta", "partial_json": '"}'},
        ),
    )
    completed = conversation.build_conversation(tmp_path, run)
    assert "PRIVATE_BASE64" not in json.dumps(completed)
    assert tools(completed)[0]["id"] == entry["id"]


def test_opencode_text_snapshots_replace_instead_of_append(tmp_path, run):
    run["harness"] = "opencode"
    part = {"id": "part-1", "messageID": "message-1", "sessionID": "session-1", "type": "text"}
    first_event = {"type": "text", "part": {**part, "text": "Report"}}
    events(tmp_path, first_event)
    first = conversation.build_conversation(tmp_path, run)["entries"][0]
    events(tmp_path, first_event, {"type": "text", "part": {**part, "text": "Report ready"}})
    (entry,) = conversation.build_conversation(tmp_path, run)["entries"]
    assert entry["id"] == first["id"]
    assert entry["text"] == "Report ready"


def test_opencode_tool_snapshots_merge_input_output_and_completion(tmp_path, run):
    run["harness"] = "opencode"
    part = {
        "id": "part-1",
        "messageID": "message-1",
        "sessionID": "session-1",
        "type": "tool",
        "tool": "bash",
        "callID": "call-1",
    }
    started = {
        "type": "tool_use",
        "part": {
            **part,
            "state": {
                "status": "running",
                "input": {"command": "printf example"},
            },
        },
    }
    events(tmp_path, started)
    first = tools(conversation.build_conversation(tmp_path, run))[0]
    events(
        tmp_path,
        started,
        {
            "type": "tool_use",
            "part": {
                **part,
                "state": {
                    "status": "completed",
                    "input": {"command": "printf example"},
                    "output": "example",
                    "metadata": {"exit": 0},
                },
            },
        },
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert entry["id"] == first["id"]
    assert entry["tool_status"] == "completed"
    assert "printf example" in entry["tool_input"]
    assert entry["tool_output"] == "example"


def test_opencode_error_state_is_not_reported_as_completed(tmp_path, run):
    run["harness"] = "opencode"
    events(
        tmp_path,
        {
            "type": "tool_use",
            "part": {
                "id": "part-1",
                "messageID": "message-1",
                "sessionID": "session-1",
                "type": "tool",
                "tool": "read",
                "callID": "call-1",
                "state": {
                    "status": "error",
                    "input": {"filePath": "missing.txt"},
                    "error": "Missing file",
                },
            },
        },
    )
    (entry,) = tools(conversation.build_conversation(tmp_path, run))
    assert entry["tool_status"] == "failed"
    assert "Missing file" in entry["tool_output"]


def test_hidden_reasoning_and_protocol_metadata_never_leak_into_raw(tmp_path, run):
    cases = {
        "codex": [
            {
                "type": "item.completed",
                "item": {"id": "reasoning-1", "type": "reasoning", "text": "PRIVATE_CHAIN"},
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "analysis-1",
                    "type": "agent_message",
                    "channel": "analysis",
                    "text": "PRIVATE_ANALYSIS",
                },
            },
            codex_text("Visible answer", usage={"details": "PRIVATE_USAGE"}),
        ],
        "claude-code": [
            {"type": "system", "subtype": "init", "config": "PRIVATE_CONFIG"},
            claude_message(
                "assistant",
                [
                    {
                        "type": "thinking",
                        "thinking": "PRIVATE_CHAIN",
                        "signature": "PRIVATE_SIGNATURE",
                    },
                    {"type": "text", "text": "Visible answer"},
                ],
            ),
        ],
        "opencode": [
            {
                "type": "reasoning",
                "part": {"id": "reasoning-1", "type": "reasoning", "text": "PRIVATE_CHAIN"},
            },
            {
                "type": "text",
                "part": {
                    "id": "text-1",
                    "type": "text",
                    "text": "Visible answer",
                    "metadata": {"analysis": "PRIVATE_ANALYSIS", "signature": "PRIVATE_SIGNATURE"},
                },
            },
        ],
    }
    for harness, records in cases.items():
        run["harness"] = harness
        events(tmp_path, *records)
        result = conversation.build_conversation(tmp_path, run)
        assert "PRIVATE_" not in json.dumps(result)
        assert [entry["text"] for entry in result["entries"]] == ["Visible answer"]
        assert result["hidden_events"] >= 1


def test_missing_or_unrecognized_logs_fall_back_without_invented_timestamps(tmp_path, run):
    run["messages"] = [
        {"role": "user", "text": "Build report"},
        {"role": "analysis", "text": "PRIVATE_ANALYSIS"},
        {"role": "assistant", "text": "Done"},
    ]
    for log in (None, "", "invalid json\n", '{"type":"unknown_format","value":42}\n'):
        if log is not None:
            (tmp_path / "events.jsonl").write_text(log)
        result = conversation.build_conversation(tmp_path, run)
        assert [(entry["role"], entry["text"]) for entry in result["entries"]] == [
            ("user", "Build report"),
            ("assistant", "Done"),
        ]
        assert all(entry["timestamp"] is None for entry in result["entries"])
        assert result["source"] == "run.messages"
        assert "PRIVATE_ANALYSIS" not in json.dumps(result)


def test_usable_native_events_take_priority_over_saved_messages(tmp_path, run):
    run["messages"] = [{"role": "assistant", "text": "stale saved message"}]
    events(tmp_path, codex_text("Native answer"))
    result = conversation.build_conversation(tmp_path, run)
    assert [entry["text"] for entry in result["entries"]] == ["Native answer"]
    assert "stale saved message" not in json.dumps(result)


def test_saved_json_content_blocks_do_not_expose_serialized_thinking(tmp_path, run):
    literal_json = '{"answer":42}'
    run["messages"] = [
        {
            "role": "assistant",
            "text": json.dumps(
                [
                    {"type": "thinking", "thinking": "PRIVATE_CHAIN"},
                    {"type": "text", "text": "Public final"},
                ]
            ),
        },
        {"role": "assistant", "text": literal_json},
    ]
    result = conversation.build_conversation(tmp_path, run)
    assert [entry["text"] for entry in result["entries"]] == ["Public final", literal_json]
    assert "PRIVATE_CHAIN" not in json.dumps(result)


def test_saved_message_envelopes_and_mixed_blocks_extract_only_public_text(tmp_path, run):
    blocks = [
        {"type": "thinking", "thinking": "PRIVATE_CHAIN"},
        {"type": "unknown_future_block", "data": "PRIVATE_FUTURE"},
        {"type": "text", "text": "Public final"},
    ]
    for content in ({"type": "message", "role": "assistant", "content": blocks}, blocks):
        run["messages"] = [{"role": "assistant", "text": json.dumps(content)}]
        result = conversation.build_conversation(tmp_path, run)
        assert [entry["text"] for entry in result["entries"]] == ["Public final"]
        assert "PRIVATE_" not in json.dumps(result)


def test_hidden_or_usage_only_native_logs_never_restore_legacy_saved_analysis(tmp_path, run):
    run["messages"] = [{"role": "assistant", "text": "LEGACY_PRIVATE_ANALYSIS"}]
    for record in (
        {
            "type": "item.completed",
            "item": {
                "id": "reasoning-1",
                "type": "reasoning",
                "text": "PRIVATE_CHAIN",
            },
        },
        {"type": "turn.completed", "usage": {"input_tokens": 42, "output_tokens": 12}},
    ):
        events(tmp_path, record)
        result = conversation.build_conversation(tmp_path, run)
        assert result["entries"] == []
        assert result["source"] == "events.jsonl"
        assert "PRIVATE_" not in json.dumps(result)
        assert result["hidden_events"] == 1


def test_tail_limit_discards_partial_leading_record_and_keeps_recent_entry(
    tmp_path, run, monkeypatch
):
    events(tmp_path, codex_text("old " * 1000, "old"), codex_text("Recent answer", "recent"))
    monkeypatch.setattr(conversation, "MAX_LOG_BYTES", 512)
    result = conversation.build_conversation(tmp_path, run)
    assert [entry["text"] for entry in result["entries"]] == ["Recent answer"]
    assert result["truncated"] is True
    assert result["warnings"]


def test_malformed_and_oversized_records_do_not_hide_later_valid_event(tmp_path, run, monkeypatch):
    large = json.dumps(codex_text("x" * 1000, "large"))
    valid = json.dumps(codex_text("Recovered answer", "valid"))
    (tmp_path / "events.jsonl").write_text(f"not json\n{large}\n[1, 2]\n{valid}\n")
    monkeypatch.setattr(conversation, "MAX_EVENT_BYTES", 512)
    result = conversation.build_conversation(tmp_path, run)
    assert [entry["text"] for entry in result["entries"]] == ["Recovered answer"]
    assert result["truncated"] is True
    assert result["warnings"]


def test_entry_and_aggregate_content_limits_bound_the_conversation(tmp_path, run, monkeypatch):
    events(
        tmp_path, *(codex_text(f"answer {index} " + "x" * 100, f"m-{index}") for index in range(10))
    )
    monkeypatch.setattr(conversation, "MAX_ENTRIES", 3)
    monkeypatch.setattr(conversation, "MAX_TOTAL_CHARS", 400)
    result = conversation.build_conversation(tmp_path, run)
    assert 0 < len(result["entries"]) <= 3
    assert (
        sum(
            len(entry[key])
            for entry in result["entries"]
            for key in ("text", "tool_input", "tool_output", "raw")
        )
        <= 400
    )
    assert result["truncated"] is True
    assert any("answer 9" in entry["text"] for entry in result["entries"])


def test_offset_identity_is_stable_and_does_not_invent_timestamps(tmp_path, run):
    event = {"type": "item.completed", "item": {"type": "agent_message", "text": "Same text"}}
    events(tmp_path, event, event)
    first = conversation.build_conversation(tmp_path, run)
    second = conversation.build_conversation(tmp_path, run)
    assert len(first["entries"]) == 2
    assert len({entry["id"] for entry in first["entries"]}) == 2
    assert [entry["id"] for entry in first["entries"]] == [
        entry["id"] for entry in second["entries"]
    ]
    assert all(entry["timestamp"] is None for entry in first["entries"])


def test_event_count_and_partial_tail_limits_preserve_offset_ids(tmp_path, run, monkeypatch):
    records = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": f"Answer {index}"}}
        for index in range(8)
    ]
    events(tmp_path, *records)
    full = conversation.build_conversation(tmp_path, run)
    monkeypatch.setattr(conversation, "MAX_EVENTS", 3)
    counted = conversation.build_conversation(tmp_path, run)
    assert [entry["text"] for entry in counted["entries"]] == ["Answer 5", "Answer 6", "Answer 7"]
    assert counted["truncated"] is True
    assert counted["warnings"]
    tail_size = sum(len(json.dumps(record).encode()) + 1 for record in records[-2:]) + 7
    monkeypatch.setattr(conversation, "MAX_LOG_BYTES", tail_size)
    tailed = conversation.build_conversation(tmp_path, run)
    assert [entry["text"] for entry in tailed["entries"]] == ["Answer 6", "Answer 7"]
    expected_ids = [entry["id"] for entry in full["entries"][-2:]]
    assert [entry["id"] for entry in counted["entries"][-2:]] == expected_ids
    assert [entry["id"] for entry in tailed["entries"]] == expected_ids


def test_symlinked_log_run_and_parent_never_expose_outside_events(tmp_path, run):
    outside = tmp_path / "outside"
    outside.mkdir()
    events(outside, codex_text("OUTSIDE_PRIVATE_CONTENT"))
    for name in ("file", "run", "parent"):
        root = tmp_path / name
        if name == "file":
            root.mkdir()
            (root / "events.jsonl").symlink_to(outside / "events.jsonl")
        elif name == "run":
            root.symlink_to(outside, target_is_directory=True)
        else:
            nested = outside / "nested"
            nested.mkdir()
            events(nested, codex_text("OUTSIDE_PRIVATE_CONTENT"))
            root.symlink_to(outside, target_is_directory=True)
            root = root / "nested"
        result = conversation.build_conversation(root, run)
        assert "OUTSIDE_PRIVATE_CONTENT" not in json.dumps(result)
        assert result["entries"] == []
        assert result["warnings"]


def test_conversation_build_does_not_modify_records_or_files(tmp_path, run):
    events(tmp_path, codex_text("Read-only answer"))
    run["messages"] = [{"role": "assistant", "text": "Saved answer"}]
    before = deepcopy(run)
    paths = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.iterdir()}
    conversation.build_conversation(tmp_path, run)
    assert run == before
    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.iterdir()
    } == paths


def test_grok_tool_calls_project_cleanly_and_hide_thinking(tmp_path, run):
    run["harness"] = "grok"
    events(
        tmp_path,
        {"type": "thinking", "subtype": "delta", "text": "SECRET_REASONING"},
        {
            "type": "tool_call",
            "subtype": "started",
            "call_id": "call-1",
            "timestamp_ms": 1797955561803,
            "tool_call": {
                "function": {"name": "write", "arguments": '{"file_path":"a.txt","content":"hi"}'}
            },
        },
        {
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call-1",
            "timestamp_ms": 1797955561902,
            "tool_call": {
                "function": {
                    "name": "write",
                    "arguments": '{"file_path":"a.txt","content":"hi"}',
                    "result": {"success": {"output": "Created a.txt"}},
                }
            },
        },
        {
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "call-2",
            "timestamp_ms": 1797955562552,
            "tool_call": {
                "shellToolCall": {
                    "args": {"command": "ls", "description": "List workspace"},
                    "result": {"success": {"stdout": "a.txt\n"}},
                }
            },
        },
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "All done."}]},
        },
    )
    projected = conversation.build_conversation(tmp_path, run)
    assert "SECRET_REASONING" not in json.dumps(projected)
    assert projected["hidden_events"] >= 1
    assert [
        (entry["role"], entry["tool_name"], entry["tool_status"]) for entry in projected["entries"]
    ] == [
        ("tool", "write", "completed"),
        ("tool", "shell", "completed"),
        ("assistant", None, None),
    ]
    assert "a.txt" in projected["entries"][1]["tool_output"]
