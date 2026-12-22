"""Token-usage and event-stream primitives shared by the harness telemetry parsers.

Token counts are not invoices. Missing telemetry is None, never a synthetic zero.
Normalized input_tokens includes cache reads/writes; cached_input_tokens is the
cache-read subset. The original per-model counters are retained under ``raw``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

from .schema import mapping

MAX_TRANSCRIPT_CHARS = 200_000
MAX_TRANSCRIPT_MESSAGES = 200


class BoundedMessages(dict):
    """Keep a transcript tail without dropping model/usage event processing."""

    def __init__(self):
        super().__init__()
        self.characters = 0
        self.truncated = False

    def __setitem__(self, key, value):
        old = self.pop(key, None)
        if old is not None:
            self.characters -= len(old["text"])
        text = value["text"]
        if len(text) > MAX_TRANSCRIPT_CHARS:
            text = text[-MAX_TRANSCRIPT_CHARS:]
            value = {**value, "text": text}
            self.truncated = True
        super().__setitem__(key, value)
        self.characters += len(text)
        while self and (
            self.characters > MAX_TRANSCRIPT_CHARS or len(self) > MAX_TRANSCRIPT_MESSAGES
        ):
            removed = self.pop(next(iter(self)))
            self.characters -= len(removed["text"])
            self.truncated = True


class ParsedEventStream:
    """Count a single pass and preserve reader loss separately from CLI events.

    len() after iteration is the consumed count, not an eager size hint; the stream
    is never materialized.
    """

    def __init__(self, events: Iterable[dict]):
        self.events = iter(events)
        self.count = 0
        self.gap_count = 0
        self.gaps = []
        self.exhausted = False

    def __iter__(self):
        return self

    def __len__(self):
        return self.count

    def __next__(self):
        while True:
            try:
                event = next(self.events)
            except StopIteration:
                self.exhausted = True
                raise
            if isinstance(event, dict) and event.get("type") == "hardcase.event_stream_gap":
                self.gap_count += 1
                if len(self.gaps) < 16:
                    self.gaps.append(
                        {key: event.get(key) for key in ("source", "reason", "bytes_skipped")}
                    )
                continue
            self.count += 1
            return event

    def metadata(self) -> dict:
        return {
            "complete": self.exhausted and not self.gap_count,
            "events_read": self.count,
            "gap_count": self.gap_count,
            "gaps": self.gaps,
        }


def with_stream_status(result: dict, stream: ParsedEventStream) -> dict:
    metadata = stream.metadata()
    result["event_stream"] = metadata
    result["usage"]["event_stream"] = metadata
    if not metadata["complete"]:
        if result["usage"].get("coverage") != "unknown":
            result["usage"]["coverage"] = "partial"
        result.setdefault("warnings", []).append(
            f"Event stream has {stream.gap_count} skipped or unreadable record(s); token accounting and model audit are incomplete. Later terminal events are still recognized."
        )
    elif not result.get("completed") and result["usage"].get("coverage") not in {
        "unknown",
        "partial",
        "partial_session",
        "partial_message_telemetry",
    }:
        result["usage"]["coverage"] = "partial"
    if result.get("transcript_truncated"):
        result.setdefault("warnings", []).append(
            "Transcript presentation is truncated; raw logs and model/token event processing are unchanged."
        )
    return result


TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "reasoning_tokens",
    "total_tokens",
    "cache_creation_input_tokens",
    "cache_creation_5m_input_tokens",
    "cache_creation_1h_input_tokens",
    "uncached_input_tokens",
)


def number(value: Any, *, integer: bool = True) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if integer:
        return int(value) if value == int(value) else None
    try:
        return float(value)
    except OverflowError:
        return None


def first_number(data: dict, *keys: str, integer: bool = True) -> int | float | None:
    for key in keys:
        if key in data:
            result = number(data[key], integer=integer)
            if result is not None:
                return result
    return None


def empty_usage() -> dict:
    return {
        **dict.fromkeys(TOKEN_FIELDS),
        "cost_usd": None,
        "cost_source": "unknown",
        "cost_basis": "unknown",
        "model_usage": {},
        "service_tier": None,
        "request_usage": [],
    }


def normalize_usage(data: dict, *, anthropic: bool = False) -> dict:
    result = empty_usage()
    input_tokens = first_number(
        data, "input_tokens", "inputTokens", "prompt_tokens", "promptTokenCount"
    )
    cached = first_number(
        data,
        "cached_input_tokens",
        "cache_read_input_tokens",
        "cacheReadInputTokens",
        "cacheReadTokens",
        "cachedContentTokenCount",
    )
    if cached is None:
        cached = first_number(
            mapping(data.get("input_tokens_details", data.get("prompt_tokens_details"))),
            "cached_tokens",
        )
    created = first_number(
        data,
        "cache_creation_input_tokens",
        "cache_write_input_tokens",
        "cacheCreationInputTokens",
        "cacheWriteTokens",
    )
    cache_creation = mapping(data.get("cache_creation"))
    created_5m = first_number(cache_creation, "ephemeral_5m_input_tokens")
    created_1h = first_number(cache_creation, "ephemeral_1h_input_tokens")
    if created_5m is None:
        created_5m = first_number(data, "cache_creation_5m_input_tokens")
    if created_1h is None:
        created_1h = first_number(data, "cache_creation_1h_input_tokens")
    if created is None and created_5m is not None and created_1h is not None:
        created = created_5m + created_1h
    if anthropic:
        result["uncached_input_tokens"] = input_tokens
        if input_tokens is not None:
            input_tokens += (cached or 0) + (created or 0)
    elif (
        input_tokens is not None and cached is not None and cached + (created or 0) <= input_tokens
    ):
        result["uncached_input_tokens"] = input_tokens - cached - (created or 0)
    output_tokens = first_number(
        data,
        "output_tokens",
        "outputTokens",
        "completion_tokens",
        "candidatesTokenCount",
    )
    reasoning = first_number(
        data,
        "reasoning_tokens",
        "reasoning_output_tokens",
        "reasoningTokens",
        "thoughtsTokenCount",
    )
    if reasoning is None:
        reasoning = first_number(
            mapping(data.get("output_tokens_details", data.get("completion_tokens_details"))),
            "reasoning_tokens",
            "thinking_tokens",
        )
    total = first_number(data, "total_tokens", "totalTokens", "totalTokenCount")
    if total is None and input_tokens is not None and output_tokens is not None:
        total = input_tokens + output_tokens
    cost = first_number(data, "total_cost_usd", "cost_usd", "costUSD", integer=False)
    result.update(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached,
        cache_creation_input_tokens=created,
        cache_creation_5m_input_tokens=created_5m,
        cache_creation_1h_input_tokens=created_1h,
        reasoning_tokens=reasoning,
        total_tokens=total,
        cost_usd=cost,
        cost_source="reported" if cost is not None else "unknown",
    )
    basis = data.get("costBasis", data.get("cost_basis"))
    if isinstance(basis, str) and basis:
        result["cost_basis"] = basis
    service_tier = data.get("service_tier", data.get("serviceTier"))
    if isinstance(service_tier, str) and service_tier:
        result["service_tier"] = service_tier
    return result


def sum_usage(records: list[dict]) -> dict:
    result = empty_usage()
    if not records:
        return result
    for key in (*TOKEN_FIELDS, "cost_usd"):
        values = [record.get(key) for record in records]
        result[key] = sum(values) if all(value is not None for value in values) else None
    if result["cost_usd"] is not None:
        result["cost_source"] = "reported"
        bases = {record.get("cost_basis", "unknown") for record in records}
        result["cost_basis"] = next(iter(bases)) if len(bases) == 1 else "mixed"
    tiers = {record.get("service_tier") for record in records}
    if None not in tiers:
        result["service_tier"] = next(iter(tiers)) if len(tiers) == 1 else "mixed"
    return result


def request_record(
    usage: dict,
    *,
    model: str | None,
    source: str,
    request_id: str,
    complete: bool = False,
    model_source: str = "message",
    service_tier: str | None = None,
) -> dict:
    return {
        **{key: usage.get(key) for key in TOKEN_FIELDS},
        "model": model if isinstance(model, str) and model else None,
        "model_source": model_source,
        "request_id": request_id,
        "source": source,
        "service_tier": usage.get("service_tier") or service_tier,
        "context_tokens": usage.get("input_tokens"),
        "coverage": "complete" if complete else "partial",
        "complete": complete,
    }


def requests_reconcile(requests: list[dict], total: dict) -> bool:
    if not requests or any(total.get(key) is None for key in ("input_tokens", "output_tokens")):
        return False
    # Reasoning is part of output, not an additional priced token category.
    for key in (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_creation_input_tokens",
        "cache_creation_5m_input_tokens",
        "cache_creation_1h_input_tokens",
    ):
        if total.get(key) is not None and (
            any(request.get(key) is None for request in requests)
            or sum(request[key] for request in requests) != total[key]
        ):
            return False
    return True


def attach_requests(usage: dict, requests: list[dict]) -> None:
    reconciled = requests_reconcile(requests, usage)
    if not reconciled:
        for request in requests:
            request.update(coverage="partial", complete=False)
    usage["request_usage"] = requests
    usage["request_usage_reconciled"] = reconciled
    usage["request_usage_coverage"] = (
        "complete"
        if reconciled and all(request["complete"] for request in requests)
        else "partial"
        if requests
        else "unknown"
    )
