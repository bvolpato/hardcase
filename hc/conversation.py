"""Read-only, bounded projection of native event logs into public conversation text.

This is a view, not an accounting parser. It never changes native records and
deliberately does not copy whole event objects into the optional ``raw`` field.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path

from .schema import mapping

MAX_LOG_BYTES = 4 * 1024 * 1024
MAX_EVENT_BYTES = 512 * 1024
MAX_EVENTS = 5000
MAX_ENTRIES = 200
MAX_TOTAL_CHARS = 200_000
MAX_FIELD_CHARS = 24_000
MAX_WARNINGS = 20
_TEXT_TYPES = {"text", "input_text", "output_text", "text_delta"}
_HIDDEN = {
    "analysis",
    "thinking",
    "redacted_thinking",
    "reasoning",
    "reasoning_text",
    "reasoning_summary",
    "reasoning_content",
    "thinking_delta",
    "signature",
    "signatures",
    "signature_delta",
    "encrypted_content",
    "encrypted_reasoning",
}
_NATIVE_TYPES = {
    "item.started",
    "item.updated",
    "item.completed",
    "thread.started",
    "turn.started",
    "turn.completed",
    "turn.failed",
    "event_msg",
    "response_item",
    "session_meta",
    "turn_context",
    "assistant",
    "user",
    "message",
    "agent_message",
    "user_message",
    "stream_event",
    "system",
    "result",
    "error",
    "text",
    "thinking",
    "tool_call",
    "tool_use",
    "tool_progress",
    "step_start",
    "step_finish",
    "message.part.updated",
    "message.updated",
    "message.part.delta",
    "task_started",
    "task_notification",
    "task_updated",
    "heartbeat",
    "ping",
    "usage",
    "usage_update",
    "token_count",
    "function_call",
    "function_call_output",
    "custom_tool_call",
    "custom_tool_call_output",
}


def _text(value) -> str:
    """Extract explicit public text, never stringify unknown content blocks."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(part for item in value if (part := _text(item)))
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in _TEXT_TYPES or kind is None:
            return value.get("text") if isinstance(value.get("text"), str) else ""
        if kind == "refusal" and isinstance(value.get("refusal"), str):
            return value["refusal"]
    return ""


def _public_value(value, depth=0):
    """Tool arguments may be JSON, but reasoning and binary blocks stay private."""
    if depth > 20:
        return None
    if isinstance(value, dict):
        if value.get("type") in _HIDDEN | {"image", "audio", "input_audio"}:
            return None
        return {
            key: _public_value(item, depth + 1)
            for key, item in value.items()
            if isinstance(key, str) and key.lower() not in _HIDDEN | {"base64"}
        }
    if isinstance(value, list):
        return [_public_value(item, depth + 1) for item in value]
    return value


def _value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        # Function-call arguments are sometimes JSON strings. Apply the same
        # binary/private-field filtering as their object form, not event parsing.
        try:
            decoded = json.loads(value) if value.lstrip().startswith(("{", "[")) else None
        except (ValueError, RecursionError):
            decoded = None
        if not isinstance(decoded, (dict, list)):
            return value
        public = _public_value(decoded)
        if public == decoded:
            return value
    else:
        public = _public_value(value)
    return json.dumps(public, ensure_ascii=False, indent=2) if public is not None else ""


def _saved_text(value) -> str:
    """Recognize serialized content blocks, not arbitrary application JSON."""
    if not isinstance(value, str) or not value.lstrip().startswith(("[", "{")):
        return _text(value)
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        return value
    known = (
        _TEXT_TYPES
        | _HIDDEN
        | {
            "image",
            "audio",
            "input_audio",
            "document",
            "tool_use",
            "tool_result",
            "refusal",
        }
    )
    if isinstance(decoded, dict) and decoded.get("type") == "message":
        if isinstance(decoded.get("channel"), str) and decoded["channel"] in _HIDDEN:
            return ""
        # Once the message envelope is recognized, unknown future blocks must
        # not turn its private blocks back into a raw serialized fallback.
        return _text(decoded.get("content"))
    if (
        isinstance(decoded, dict)
        and isinstance(decoded.get("type"), str)
        and decoded["type"] in known
    ):
        return _text(decoded)
    if (
        isinstance(decoded, list)
        and decoded
        and all(isinstance(block, dict) and isinstance(block.get("type"), str) for block in decoded)
        and any(block["type"] in known for block in decoded)
    ):
        return _text(decoded)
    # Literal JSON answers are public assistant text, not protocol envelopes.
    return value


def _output(value) -> str:
    if isinstance(value, str):
        return _saved_text(value)
    if isinstance(value, list):
        return _text(value)
    if not isinstance(value, dict) or value.get("type") in _HIDDEN:
        return ""
    if "content" in value:
        return _text(value["content"])
    streams = [value.get(key) for key in ("stdout", "stderr")]
    if any(isinstance(item, str) for item in streams):
        return "\n".join(item for item in streams if isinstance(item, str) and item)
    for key in ("output", "text", "message", "error"):
        if isinstance(value.get(key), str):
            return value[key]
    structured = value.get("structured_content", value.get("structuredContent"))
    return _value(structured) if structured is not None else ""


def _timestamp(*values) -> str | None:
    for value in values:
        if isinstance(value, str) and value and len(value) <= 80:
            # Only native timestamp fields are passed here. Never use view time.
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                if math.isfinite(value):
                    seconds = value / 1000 if abs(value) >= 100_000_000_000 else value
                    return datetime.fromtimestamp(seconds, UTC).isoformat()
            except (OverflowError, OSError, ValueError):
                pass
    return None


def _identity(prefix, native, offset):
    value = str(native) if isinstance(native, (str, int)) and not isinstance(native, bool) else ""
    if len(value) > 256:
        value = hashlib.sha256(value.encode()).hexdigest()
    return f"{prefix}:{value or 'byte-' + str(offset)}"


def _status(value=None, *, completed=False, started=False, failed=False, exit_code=None):
    if (
        failed
        or value in {"failed", "error", "cancelled", "canceled", "interrupted", "denied"}
        or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
    ):
        return "failed"
    if value in {"completed", "complete", "success", "succeeded", "done"} or completed:
        return "completed"
    if value in {"running", "in_progress", "inProgress", "started"} or started:
        return "running"
    return "unknown"


class _Projection:
    def __init__(self):
        self.entries = OrderedDict()
        self.warnings = []
        self.truncated = False
        self.events_read = 0
        self.hidden_events = 0
        self.native_recognized = False
        self.streams = {}
        self.stream_text = {}
        self.pending_tool_inputs = set()

    def warn(self, message, *, truncated=False):
        if message not in self.warnings and len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(message)
        self.truncated |= truncated

    def put(
        self,
        key,
        role,
        *,
        text=None,
        timestamp=None,
        tool_name=None,
        tool_input=None,
        tool_output=None,
        tool_status=None,
        truncated=False,
    ):
        entry = self.entries.setdefault(
            key,
            {
                "id": key,
                "role": role,
                "text": "",
                "timestamp": timestamp,
                "tool_name": None,
                "tool_input": "",
                "tool_output": "",
                "tool_status": None,
                "raw": "",
                "truncated": False,
            },
        )
        if entry["timestamp"] is None and timestamp is not None:
            entry["timestamp"] = timestamp
        for field, value in (
            ("text", text),
            ("tool_name", tool_name),
            ("tool_input", tool_input),
            ("tool_output", tool_output),
        ):
            if value is None:
                continue
            value = value if isinstance(value, str) else _value(value)
            limit = 256 if field == "tool_name" else MAX_FIELD_CHARS
            if len(value) > limit:
                truncated = True
                value = value[:limit]
            entry[field] = value
        if tool_status is not None and (tool_status != "unknown" or entry["tool_status"] is None):
            entry["tool_status"] = tool_status
        entry["truncated"] |= truncated
        if truncated:
            self.warn(
                "Some conversation content was truncated or omitted by text-view limits",
                truncated=True,
            )
        return entry

    def tool(
        self,
        native,
        offset,
        timestamp,
        *,
        name=None,
        input=None,
        output=None,
        status="unknown",
        text=None,
        truncated=False,
    ):
        return self.put(
            _identity("tool", native, offset),
            "tool",
            timestamp=timestamp,
            text=text,
            tool_name=name if isinstance(name, str) else None,
            tool_input=_value(input) if input is not None else None,
            tool_output=_output(output) if output is not None else None,
            tool_status=status,
            truncated=truncated,
        )

    def codex_item(self, event, offset, timestamp):
        item = mapping(event.get("item"))
        kind = item.get("type")
        key = _identity("codex", item.get("id"), offset)
        if kind == "agent_message":
            if item.get("channel", event.get("channel")) in _HIDDEN:
                return False
            text = _text(item.get("text", item.get("content")))
            if text:
                self.put(key, "assistant", text=text, timestamp=timestamp)
            return bool(text)
        if kind not in {"command_execution", "mcp_tool_call", "file_change", "todo_list"}:
            return False
        if kind == "todo_list":
            lines = [
                ("[x] " if row.get("completed") is True else "[ ] ") + row["text"]
                for row in item.get("items", [])
                if isinstance(row, dict) and isinstance(row.get("text"), str)
            ]
            if lines:
                self.put(key, "status", text="\n".join(lines), timestamp=timestamp)
            return bool(lines)
        status = _status(
            item.get("status"),
            completed=event.get("type") == "item.completed",
            started=event.get("type") == "item.started",
            failed=bool(item.get("error"))
            or item.get("is_error") is True
            or item.get("isError") is True
            or mapping(item.get("result")).get("isError") is True,
            exit_code=item.get("exit_code"),
        )
        if kind == "command_execution":
            name, input, output = kind, item.get("command"), item.get("aggregated_output")
        elif kind == "mcp_tool_call":
            name = (
                ".".join(str(item.get(field) or "") for field in ("server", "tool")).strip(".")
                or kind
            )
            input, output = item.get("arguments"), item.get("error") or item.get("result")
        else:
            name, input, output = kind, item.get("changes"), item.get("error")
        self.tool(
            item.get("id"), offset, timestamp, name=name, input=input, output=output, status=status
        )
        return True

    def response(self, item, offset, timestamp):
        kind = item.get("type")
        if kind == "message":
            role = item.get("role")
            if role not in {"user", "assistant"} or item.get("channel") in _HIDDEN:
                return False
            text = _text(item.get("content", item.get("text")))
            if text:
                self.put(
                    _identity("message", item.get("id"), offset),
                    role,
                    text=text,
                    timestamp=timestamp,
                )
            return bool(text)
        if kind in {"function_call", "custom_tool_call"}:
            self.tool(
                item.get("call_id") or item.get("id"),
                offset,
                timestamp,
                name=item.get("name"),
                input=item.get("arguments", item.get("input")),
                status=_status(item.get("status"), started=True),
            )
            return True
        if kind in {"function_call_output", "custom_tool_call_output"}:
            output = item.get("output")
            self.tool(
                item.get("call_id"),
                offset,
                timestamp,
                output=output,
                status=_status(
                    item.get("status"),
                    completed=True,
                    failed=item.get("is_error") is True,
                    exit_code=mapping(output).get("exit_code"),
                ),
            )
            return True
        return False

    def claude_message(self, event, offset, timestamp):
        message = mapping(event.get("message"))
        role = event.get("type", message.get("role"))
        if (
            role not in {"user", "assistant"}
            or message.get("channel", event.get("channel")) in _HIDDEN
        ):
            return False
        if event.get("isSynthetic") is True or message.get("model") == "<synthetic>":
            role = "status"
        content = message.get("content", event.get("content", event.get("text")))
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            return False
        visible = False
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind in _TEXT_TYPES:
                text = _text(block)
                if not text:
                    continue
                native = event.get("uuid") or message.get("id")
                key = _identity("claude", native, offset) + f":{index}"
                # A final whole text block replaces its own streamed prefix,
                # not other envelopes sharing the same Claude message ID.
                for stream_key in self.stream_text.get(message.get("id"), []):
                    previous = self.entries.get(stream_key)
                    if previous and text.startswith(previous["text"]):
                        key = stream_key
                        self.stream_text[message["id"]].remove(stream_key)
                        break
                self.put(key, role, text=text, timestamp=timestamp)
                visible = True
            elif kind == "tool_use":
                self.pending_tool_inputs.discard(_identity("tool", block.get("id"), offset))
                self.tool(
                    block.get("id"),
                    offset,
                    timestamp,
                    name=block.get("name"),
                    input=block.get("input"),
                    status="running",
                )
                visible = True
            elif kind == "tool_result":
                result = block.get("content")
                omitted = isinstance(result, list) and any(
                    isinstance(part, dict) and part.get("type") not in _TEXT_TYPES
                    for part in result
                )
                self.tool(
                    block.get("tool_use_id"),
                    offset,
                    timestamp,
                    output=result,
                    status=_status(completed=True, failed=block.get("is_error") is True),
                    truncated=omitted,
                )
                visible = True
        return visible

    def stream(self, outer, offset, timestamp):
        event = mapping(outer.get("event"))
        kind = event.get("type")
        scope = str(outer.get("parent_tool_use_id") or outer.get("session_id") or "main")
        if kind == "message_start":
            self.streams[scope] = {"id": mapping(event.get("message")).get("id"), "blocks": {}}
            return False
        state = self.streams.setdefault(scope, {"id": None, "blocks": {}})
        index = event.get("index", 0)
        if not isinstance(index, int):
            return False
        block = state["blocks"].get(index)
        if kind == "content_block_start":
            content = mapping(event.get("content_block"))
            block = {"type": content.get("type"), "input": ""}
            if block["type"] == "text":
                block["key"] = _identity("claude-stream", state["id"], offset) + f":{index}"
                self.stream_text.setdefault(state["id"], []).append(block["key"])
                self.put(block["key"], "assistant", text=_text(content), timestamp=timestamp)
            elif block["type"] == "tool_use":
                block["tool"] = content.get("id")
                self.tool(
                    block["tool"],
                    offset,
                    timestamp,
                    name=content.get("name"),
                    input=content.get("input"),
                    status="running",
                )
            state["blocks"][index] = block
            return block["type"] in {"text", "tool_use"}
        delta = mapping(event.get("delta"))
        if kind == "content_block_delta" and delta.get("type") == "text_delta":
            if block is None:
                block = {
                    "type": "text",
                    "key": _identity("claude-stream", state["id"], offset) + f":{index}",
                }
                state["blocks"][index] = block
                self.warn(
                    "Streamed text begins inside a partial block; its earlier text is unavailable",
                    truncated=True,
                )
            if block.get("type") != "text" or not isinstance(delta.get("text"), str):
                return False
            previous = self.entries.get(block["key"], {}).get("text", "")
            self.put(
                block["key"],
                "assistant",
                text=previous + delta["text"],
                timestamp=timestamp,
                truncated=state["id"] is None,
            )
            return True
        if kind == "content_block_delta" and delta.get("type") == "input_json_delta":
            if not block or block.get("type") != "tool_use":
                self.warn(
                    "A partial streamed tool input was skipped because its call identity is unavailable",
                    truncated=True,
                )
                return False
            fragment = delta.get("partial_json")
            if not isinstance(fragment, str):
                return False
            combined = block["input"] + fragment
            block["input"] = combined[:MAX_FIELD_CHARS]
            key = _identity("tool", block["tool"], offset)
            try:
                input = json.loads(block["input"])
            except (ValueError, RecursionError):
                self.pending_tool_inputs.add(key)
                input = ""
            else:
                self.pending_tool_inputs.discard(key)
            self.tool(
                block["tool"],
                offset,
                timestamp,
                input=input,
                truncated=len(combined) > MAX_FIELD_CHARS,
            )
            return True
        if kind == "content_block_stop" and block and block.get("type") == "tool_use":
            if block["input"]:
                try:
                    input = json.loads(block["input"])
                except (ValueError, RecursionError):
                    self.pending_tool_inputs.add(_identity("tool", block["tool"], offset))
                    input = ""
                else:
                    self.pending_tool_inputs.discard(_identity("tool", block["tool"], offset))
                self.tool(block["tool"], offset, timestamp, input=input)
            return True
        return False

    def opencode(self, event, offset, timestamp):
        properties = mapping(event.get("properties"))
        part = mapping(event.get("part", properties.get("part")))
        kind = (
            part.get("type") if event.get("type") == "message.part.updated" else event.get("type")
        )
        state = mapping(part.get("state"))
        native_time = mapping(part.get("time")) or mapping(state.get("time"))
        timestamp = _timestamp(timestamp, native_time.get("start"), native_time.get("end"))
        if kind == "text":
            text = _text(part.get("text"))
            if text:
                self.put(
                    _identity("opencode", part.get("id"), offset),
                    "assistant",
                    text=text,
                    timestamp=timestamp,
                )
            return bool(text)
        if kind not in {"tool_use", "tool"}:
            return False
        metadata = mapping(state.get("metadata"))
        self.tool(
            part.get("callID") or part.get("id"),
            offset,
            timestamp,
            name=part.get("tool"),
            input=state.get("input"),
            output=state.get("error") or state.get("output"),
            text=state.get("title"),
            status=_status(state.get("status"), exit_code=metadata.get("exit")),
            truncated=metadata.get("truncated") is True,
        )
        return True

    def agy(self, event, offset, timestamp):
        kind = event.get("event")
        if kind == "result":
            result = mapping(event.get("result"))
            text = _text(result.get("response"))
            if text.strip():
                last = next(reversed(self.entries.values()), None)
                if not (
                    last and last["role"] == "assistant" and last["text"].strip() == text.strip()
                ):
                    self.put(_identity("result", None, offset), "assistant", text=text)
            return bool(text.strip())
        step = mapping(event.get("step_update"))
        identity = f"{step.get('conversation_id')}-{step.get('step_index')}"
        if step.get("step_type") == "agent_response":
            key = _identity("agy", identity, offset)
            delta = step.get("text_delta")
            if not isinstance(delta, str) or not delta:
                return key in self.entries
            current = self.entries[key]["text"] if key in self.entries else ""
            self.put(key, "assistant", text=current + delta, timestamp=timestamp)
            return True
        if step.get("step_type") == "tool":
            info = mapping(step.get("tool_info"))
            error = mapping(info.get("error"))
            self.tool(
                identity,
                offset,
                timestamp,
                name=step.get("tool_name"),
                input=info.get("parameters"),
                output=error.get("message") or info.get("output"),
                status=_status(
                    failed=step.get("state") == "ERROR",
                    completed=step.get("state") == "DONE",
                    started=step.get("state") == "ACTIVE",
                ),
            )
            return True
        return False

    def grok_tool_call(self, event, offset, timestamp):
        call = mapping(event.get("tool_call"))
        subtype = event.get("subtype")
        call_id = event.get("call_id")
        if "function" in call:
            fn = mapping(call.get("function"))
            result = mapping(fn.get("result"))
            failed = "error" in result
            output = result.get("error") if failed else result.get("success")
            self.tool(
                call_id,
                offset,
                timestamp,
                name=fn.get("name"),
                input=fn.get("arguments"),
                output=output if subtype == "completed" else None,
                status=_status(
                    started=subtype == "started",
                    completed=subtype == "completed",
                    failed=failed,
                ),
            )
            return True
        if "shellToolCall" in call:
            shell = mapping(call.get("shellToolCall"))
            args = mapping(shell.get("args"))
            result = mapping(shell.get("result"))
            failed = "error" in result
            output = result.get("error") if failed else result.get("success")
            self.tool(
                call_id,
                offset,
                timestamp,
                name="shell",
                input=args.get("command") or args,
                output=output if subtype == "completed" else None,
                text=args.get("description") if isinstance(args.get("description"), str) else None,
                status=_status(
                    started=subtype == "started",
                    completed=subtype == "completed",
                    failed=failed,
                ),
            )
            return True
        return False

    def event(self, event, offset):
        timestamp = _timestamp(
            event.get("timestamp"), event.get("timestamp_ms"), event.get("created_at")
        )
        # Claude's stream_event wraps a mapping under the same key.
        if isinstance(event.get("event"), str):
            return self.agy(event, offset, timestamp)
        kind = event.get("type")
        if kind == "event_msg":
            event = mapping(event.get("payload"))
            kind = event.get("type")
        if kind == "thinking":
            return False
        if kind == "tool_call":
            return self.grok_tool_call(event, offset, timestamp)
        if kind in {"item.started", "item.updated", "item.completed"}:
            return self.codex_item(event, offset, timestamp)
        if kind == "response_item":
            return self.response(mapping(event.get("payload")), offset, timestamp)
        if kind in {
            "function_call",
            "function_call_output",
            "custom_tool_call",
            "custom_tool_call_output",
        }:
            return self.response(event, offset, timestamp)
        if kind in {"assistant", "user"}:
            return self.claude_message(event, offset, timestamp)
        if kind == "stream_event":
            return self.stream(event, offset, timestamp)
        if kind in {"text", "tool_use", "message.part.updated"}:
            return self.opencode(event, offset, timestamp)
        if kind in {"agent_message", "user_message", "message"} or (
            kind is None and event.get("role") in {"assistant", "user"}
        ):
            role = {"agent_message": "assistant", "user_message": "user"}.get(
                kind, event.get("role")
            )
            return self.response({**event, "type": "message", "role": role}, offset, timestamp)
        if kind == "result":
            text = _text(event.get("result", event.get("text")))
            if not text:
                return False
            role = "status" if event.get("is_error") is True else "assistant"
            last = next(reversed(self.entries.values()), None)
            if last and last["role"] == role and last["text"] == text:
                return True
            self.put(
                _identity("result", event.get("uuid"), offset), role, text=text, timestamp=timestamp
            )
            return True
        if kind in {"error", "turn.failed"}:
            error = event.get("error", event.get("message"))
            text = _output(error) or _output(mapping(error).get("data"))
            if text:
                self.put(
                    _identity("status", event.get("id"), offset),
                    "status",
                    text=text,
                    timestamp=timestamp,
                )
            return bool(text)
        return False

    def finish(self, source):
        for key in self.pending_tool_inputs:
            if key in self.entries:
                self.entries[key]["truncated"] = True
                self.warn(
                    "Incomplete streamed tool input is omitted until complete JSON is available",
                    truncated=True,
                )
        values = [
            entry for entry in self.entries.values() if entry["text"] or entry["role"] == "tool"
        ]
        if len(values) > MAX_ENTRIES:
            values = values[-MAX_ENTRIES:]
            self.warn(
                "Only the latest conversation entries are shown (entry limit)", truncated=True
            )
        selected = []
        remaining = MAX_TOTAL_CHARS
        for entry in reversed(values):
            size = sum(len(value) for value in entry.values() if isinstance(value, str))
            if size > remaining:
                self.warn(
                    "Only the latest conversation content is shown (character limit)",
                    truncated=True,
                )
                break
            selected.append(entry)
            remaining -= size
        return {
            "version": 1,
            "entries": list(reversed(selected)),
            "source": source,
            "truncated": self.truncated,
            "warnings": self.warnings,
            "events_read": self.events_read,
            "hidden_events": self.hidden_events,
        }


def _directory(path: Path) -> int:
    """Open the exact directory without following a symlink in any component."""
    path = path if path.is_absolute() else Path.cwd() / path
    if ".." in path.parts:
        raise ValueError("Run directory must not contain traversal")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _tail(run_dir: Path, projection: _Projection):
    root = descriptor = None
    try:
        root = _directory(run_dir)
        descriptor = os.open(
            "events.jsonl", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root
        )
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Event log is not a regular file")
        start = max(0, info.st_size - MAX_LOG_BYTES)
        os.lseek(descriptor, start, os.SEEK_SET)
        chunks, remaining = [], info.st_size - start
        while remaining:
            chunk = os.read(descriptor, min(remaining, 1024 * 1024))
            if not chunk:
                projection.warn("Event log was truncated during the tail read", truncated=True)
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if start:
            projection.warn(
                "Only a bounded tail of events.jsonl is shown; earlier events are omitted",
                truncated=True,
            )
            boundary = data.find(b"\n")
            if boundary < 0:
                projection.warn(
                    "The tail contains only a partial or oversized event", truncated=True
                )
                return [], True
            start += boundary + 1
            data = data[boundary + 1 :]
        records = []
        end = len(data)
        lines = 0
        # Reverse selection bounds parsing even for millions of tiny records.
        while end > 0 and lines < MAX_EVENTS:
            lines += 1
            if data[end - 1 : end] == b"\n":
                end -= 1
            if end <= 0:
                break
            begin = data.rfind(b"\n", 0, end) + 1
            if data[begin:end].strip():
                records.append((start + begin, data[begin:end]))
            end = begin
        if end > 0:
            projection.warn(
                "Only the latest native events are parsed (event count limit)", truncated=True
            )
        return list(reversed(records)), True
    except FileNotFoundError:
        return [], False
    except (OSError, ValueError) as error:
        projection.warn(f"Event log is unavailable or unsafe: {type(error).__name__}")
        return [], False
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if root is not None:
            os.close(root)


def build_conversation(run_dir: Path, run: dict) -> dict:
    """Project a snapshot of the bounded log tail; use saved messages only if empty.

    ``events_read`` counts decoded native object records. ``hidden_events``
    counts those that have no public message/tool contribution to this view.
    """
    projection = _Projection()
    records, exists = _tail(Path(run_dir), projection)
    for offset, data in records:
        if len(data) > MAX_EVENT_BYTES:
            projection.warn(
                "Oversized native event skipped by the per-event byte limit", truncated=True
            )
            continue
        try:
            event = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            projection.warn(
                "Invalid or partial JSON event skipped from the live tail", truncated=True
            )
            continue
        if not isinstance(event, dict):
            projection.warn("Non-object JSON event skipped")
            continue
        projection.events_read += 1
        kind = event.get("type")
        role = event.get("role")
        projection.native_recognized |= (
            isinstance(kind, str) and kind in _NATIVE_TYPES | _HIDDEN
        ) or (kind is None and isinstance(role, str) and role in {"user", "assistant"} | _HIDDEN)
        try:
            visible = projection.event(event, offset)
        except (TypeError, ValueError, KeyError, RecursionError):
            projection.warn(
                "Malformed native event skipped from the conversation projection", truncated=True
            )
            visible = False
        if not visible:
            projection.hidden_events += 1
    if any(entry["text"] or entry["role"] == "tool" for entry in projection.entries.values()):
        return projection.finish("events.jsonl")
    if projection.native_recognized:
        # Legacy accounting parsers sometimes discarded channel/type metadata.
        # Their plaintext must not resurrect reasoning deliberately hidden here.
        projection.warn("The native stream has no public conversation entries in this bounded view")
        return projection.finish("events.jsonl")
    messages = run.get("messages") or []
    if isinstance(messages, list):
        if len(messages) > MAX_ENTRIES:
            projection.warn(
                "Only the latest saved messages are shown (entry limit)", truncated=True
            )
        for index, message in enumerate(
            messages[-MAX_ENTRIES:], max(0, len(messages) - MAX_ENTRIES)
        ):
            if not isinstance(message, dict) or message.get("role") not in {
                "user",
                "assistant",
                "status",
            }:
                continue
            if message.get("channel") in _HIDDEN:
                continue
            content = message.get("text", message.get("content"))
            if (
                isinstance(content, str)
                and content.lstrip().startswith(("[", "{"))
                and len(content) > MAX_EVENT_BYTES
            ):
                projection.warn("Oversized serialized saved message skipped", truncated=True)
                continue
            text = _saved_text(content)
            if text:
                projection.put(
                    _identity("saved", message.get("id"), index),
                    message["role"],
                    text=text,
                    timestamp=_timestamp(message.get("timestamp")),
                )
    source = (
        "run.messages"
        if any(entry["text"] for entry in projection.entries.values())
        else "events.jsonl"
        if exists
        else "none"
    )
    return projection.finish(source)
