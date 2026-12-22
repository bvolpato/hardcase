"""Read-only accounting views over native counters and authenticated proxy logs.

The view replaces narrower parent counters with a demonstrably broader source;
it never adds parent usage to counters which already include the parent.
Neither a proxy request's model field nor a reported cost proves provider weights
or an invoice. Original harness counters remain available under ``harness_usage``.
"""

from __future__ import annotations

import json
import math
import os
import stat
from copy import deepcopy
from pathlib import Path

from .schema import ID_PATTERN, mapping
from .usage import TOKEN_FIELDS

MAX_GATEWAY_BYTES = 32 * 1024 * 1024
_REQUIRED = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_creation_input_tokens")


def _token(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if math.isfinite(value) and value >= 0 and int(value) == value:
            return int(value)
    except (OverflowError, ValueError):
        pass
    return None


def _identity(run: dict, key: str) -> object:
    return run.get(key) or mapping(run.get("profile")).get(key)


def _warn(view: dict, warnings: list[str]) -> None:
    if not warnings:
        return
    existing = view.get("warnings")
    view["warnings"] = list(
        dict.fromkeys(
            [
                *(existing if isinstance(existing, list) else []),
                *warnings,
            ]
        )
    )


def _json_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite gateway number")
    return number


def _read_gateway(run_dir: Path) -> bytes:
    """Open the fixed audit filename without following any untrusted symlink."""
    path = Path(run_dir).absolute()
    if ".." in path.parts:
        raise ValueError("Gateway audit path contains traversal")
    # macOS's system aliases are allowed; no run-controlled symlink is resolved.
    for alias in ("/tmp", "/var"):
        if path == Path(alias) or Path(alias) in path.parents:
            resolved_alias = Path(alias).resolve()
            if resolved_alias == Path("/private" + alias):
                path = resolved_alias / path.relative_to(alias)
            break
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, directory_flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, directory_flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        handle = os.open(
            "gateway-usage.jsonl",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=descriptor,
        )
    finally:
        os.close(descriptor)
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Gateway audit must be a regular file")
        if info.st_size > MAX_GATEWAY_BYTES:
            raise ValueError(f"Gateway audit exceeds {MAX_GATEWAY_BYTES} bytes")
        chunks = []
        remaining = info.st_size
        while remaining:
            chunk = os.read(handle, min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError("Gateway audit changed during reading")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(handle)


def _gateway_usage(row: dict) -> dict:
    raw = mapping(row.get("usage"))
    details = mapping(raw.get("prompt_tokens_details"))
    output_details = mapping(raw.get("completion_tokens_details"))
    inputs = _token(raw.get("prompt_tokens"))
    output = _token(raw.get("completion_tokens"))
    cached = _token(details.get("cached_tokens"))
    writes = _token(raw.get("cache_creation_input_tokens", raw.get("cache_write_input_tokens")))
    uncached = None
    if all(value is not None for value in (inputs, cached, writes)) and cached + writes <= inputs:
        uncached = inputs - cached - writes
    status = row.get("status")
    complete = (
        isinstance(status, int)
        and not isinstance(status, bool)
        and 200 <= status < 300
        and row.get("complete") is True
        and inputs is not None
        and output is not None
        and not row.get("error_code")
    )
    return {
        **dict.fromkeys(TOKEN_FIELDS),
        "input_tokens": inputs,
        "output_tokens": output,  # OpenAI completion_tokens already includes reasoning.
        "cached_input_tokens": cached,
        "cache_creation_input_tokens": writes,
        "uncached_input_tokens": uncached,
        "reasoning_tokens": _token(output_details.get("reasoning_tokens")),
        "total_tokens": inputs + output if inputs is not None and output is not None else None,
        "model": row["model"],
        "model_source": "gateway_enforced_request",
        "request_id": row["request_id"],
        "source": "authenticated_proxy",
        "context_tokens": inputs,
        "effort": row.get("effort"),
        "status": status,
        "complete": complete,
        "coverage": "complete" if complete else "partial",
        "service_tier": raw.get("service_tier"),
        "raw_usage": deepcopy(row.get("usage")),
    }


def _sum_tokens(records: list[dict]) -> dict:
    result = dict.fromkeys(TOKEN_FIELDS)
    for key in TOKEN_FIELDS:
        values = [_token(record.get(key)) for record in records]
        if values and all(value is not None for value in values):
            result[key] = sum(values)
    return result


def weighted_cache_hit_pct(records: list[dict]) -> float | None:
    """Token-weighted cache reads, over records with both counters reported."""
    inputs = cached = 0
    for record in records:
        usage = mapping(record.get("usage")) if "usage" in record else record
        total, read = _token(usage.get("input_tokens")), _token(usage.get("cached_input_tokens"))
        if total is not None and read is not None and read <= total:
            inputs += total
            cached += read
    return cached / inputs * 100 if inputs else None


def _pre_inference_credential_failure(row: dict) -> bool:
    # GatewayProxy refreshes credentials before incrementing attempts or sending
    # upstream. A later refresh failure (for example after a 401) is NOT exempt.
    return (
        type(row.get("attempts")) is int
        and row["attempts"] == 0
        and type(row.get("status")) is int
        and row["status"] == 502
        and row.get("complete") is False
        and row.get("error_code") == "gateway_credential_refresh_failed"
        and "usage" in row
        and row["usage"] is None
    )


def _account_gateway(view: dict, original: dict, run_dir: Path) -> None:
    warnings = []
    run_id = view.get("id") or Path(run_dir).name
    model = _identity(view, "model")
    if not isinstance(run_id, str) or not ID_PATTERN.fullmatch(run_id):
        _warn(view, ["Gateway accounting skipped: invalid run ID"])
        return
    if not isinstance(model, str) or not model:
        _warn(view, ["Gateway accounting skipped: requested model is missing"])
        return
    try:
        content = _read_gateway(run_dir)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        _warn(view, [f"Gateway accounting skipped: {error}"])
        return
    rows = {}
    conflicting_ids = set()
    for line in content.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line, parse_constant=_json_number, parse_float=_json_number)
        except (ValueError, UnicodeError, RecursionError):
            warnings.append("Gateway audit contains an unreadable row; accounting is partial")
            continue
        if not isinstance(row, dict) or row.get("type") != "gateway.request":
            warnings.append("Gateway audit contains an unexpected row; accounting is partial")
            continue
        if row.get("run_id") != run_id or row.get("model") != model:
            warnings.append("Gateway audit run/model does not match this run; row excluded")
            continue
        request_id = row.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            warnings.append("Gateway audit request ID is missing; row excluded")
            continue
        if request_id in rows and rows[request_id] != row:
            warnings.append("Gateway audit has conflicting duplicate request IDs; latest row used")
            conflicting_ids.add(request_id)
        rows[request_id] = row
    if not rows:
        _warn(view, warnings)
        return
    pre_inference = {
        identity: row
        for identity, row in rows.items()
        if identity not in conflicting_ids and _pre_inference_credential_failure(row)
    }
    requests = [
        _gateway_usage(row) for identity, row in rows.items() if identity not in pre_inference
    ]
    if not requests or any(not request["complete"] for request in requests):
        warnings.append("Gateway requests include errors, incomplete calls, or missing token usage")
    efforts = sorted({str(row["effort"]) for row in rows.values() if row.get("effort") is not None})
    if any(row.get("effort") != _identity(view, "effort") for row in rows.values()):
        warnings.append("Gateway request effort differs from the requested run effort")
    complete = view.get("status") == "completed" and not warnings
    coverage = "complete" if complete else "partial"
    usage = {
        **deepcopy(original),
        **_sum_tokens(requests),
        "cost_usd": original.get("cost_usd"),
        "cost_source": original.get("cost_source", "unknown"),
        "cost_basis": original.get("cost_basis", "unknown"),
        "coverage": coverage,
        "accounting_source": "gateway_audit",
        "source": "gateway_audit",
        "harness_usage": deepcopy(original),
        "request_usage": requests,
        "request_usage_reconciled": bool(requests)
        and all(request["complete"] for request in requests),
        "request_usage_coverage": "complete"
        if requests and all(request["complete"] for request in requests)
        else "partial",
        "model_usage": {model: _sum_tokens(requests)},
        "cache_hit_pct": weighted_cache_hit_pct(requests),
        "accounting_warnings": list(dict.fromkeys(warnings)),
    }
    view["usage"] = usage
    provenance = deepcopy(mapping(view.get("provenance")))
    provenance["gateway_audit"] = {
        "request_count": len(rows),
        "usage_requests": sum(bool(mapping(row.get("usage"))) for row in rows.values()),
        "inference_request_count": len(requests),
        "pre_inference_failures": [
            {
                key: row[key]
                for key in (
                    "request_id",
                    "timestamp",
                    "model",
                    "effort",
                    "status",
                    "attempts",
                    "complete",
                    "error_code",
                    "usage",
                )
                if key in row
            }
            for row in pre_inference.values()
        ],
        "models": sorted({row["model"] for row in rows.values()}),
        "efforts": efforts,
        "coverage": coverage,
        "source": "authenticated_proxy",
        "model_identity_basis": "enforced_request_body_not_provider_weights",
    }
    view["provenance"] = provenance
    _warn(view, warnings)
    if pre_inference:
        # This retained failure history is informational, not missing inference
        # usage. Do not demote complete model counters for an unsent request.
        _warn(
            view,
            [
                f"Gateway audit retains {len(pre_inference)} credential-refresh failure(s) before any upstream attempt; excluded from inference usage totals."
            ],
        )


def _account_claude(view: dict, original: dict) -> None:
    if view.get("status") != "completed":
        return
    models = mapping(original.get("model_usage"))
    if not models:
        return
    if len(models) != 1:
        _warn(
            view,
            [
                "Claude helper accounting is ambiguous across multiple models; parent counters retained"
            ],
        )
        return
    name, counters = next(iter(models.items()))
    if name != _identity(view, "model") or not isinstance(counters, dict):
        _warn(
            view, ["Claude modelUsage does not match the requested model; parent counters retained"]
        )
        return
    if any(
        _token(counters.get(key)) is None or _token(original.get(key)) is None for key in _REQUIRED
    ):
        _warn(view, ["Claude modelUsage counters are incomplete; parent counters retained"])
        return
    if any(counters[key] < original[key] for key in _REQUIRED):
        _warn(
            view, ["Claude modelUsage does not contain all parent usage; parent counters retained"]
        )
        return
    if (
        counters["cached_input_tokens"] + counters["cache_creation_input_tokens"]
        > counters["input_tokens"]
    ):
        _warn(
            view,
            ["Claude modelUsage cache counters exceed inclusive input; parent counters retained"],
        )
        return
    usage = deepcopy(original)
    usage.update({key: _token(counters.get(key)) for key in TOKEN_FIELDS})
    usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    usage["uncached_input_tokens"] = (
        usage["input_tokens"] - usage["cached_input_tokens"] - usage["cache_creation_input_tokens"]
    )
    if usage["cache_creation_input_tokens"] == original["cache_creation_input_tokens"]:
        for key in ("cache_creation_5m_input_tokens", "cache_creation_1h_input_tokens"):
            if usage[key] is None:
                usage[key] = _token(original.get(key))
    usage.update(
        accounting_source="all_reported_model_usage",
        source="all_reported_model_usage",
        harness_usage=deepcopy(original),
        coverage="reported_snapshot",
        model_usage=deepcopy(models),
        cache_hit_pct=weighted_cache_hit_pct([usage]),
    )
    # Parent-only iterations cannot establish request tiers for helper overhead.
    if any(usage[key] != original[key] for key in _REQUIRED):
        usage.update(
            request_usage=[], request_usage_reconciled=False, request_usage_coverage="unknown"
        )
    view["usage"] = usage


def account_run(run: dict, run_dir: Path) -> dict:
    """Return a deep-copied accounting view without modifying records or files."""
    view = deepcopy(run)
    current = mapping(run.get("usage"))
    original = (
        mapping(current.get("harness_usage")) if current.get("accounting_source") else current
    )
    harness = _identity(run, "harness")
    if harness in {"opencode", "agy"}:
        _account_gateway(view, original, Path(run_dir))
    elif harness == "claude":
        _account_claude(view, original)
    event_stream = mapping(current.get("event_stream"))
    if event_stream.get("complete") is False:
        # Keep the current stream marker even when enrichment reuses an older
        # harness snapshot. Parent-only CLI coverage alone is not a stream gap.
        usage = mapping(view.get("usage"))
        usage.update(event_stream=deepcopy(event_stream), coverage="partial")
        warning = (
            "Skipped or incomplete event records prevent complete usage and model accounting; "
            "broader reported counters are retained as partial evidence."
        )
        existing = usage.get("accounting_warnings")
        usage["accounting_warnings"] = list(
            dict.fromkeys(
                [
                    *(existing if isinstance(existing, list) else []),
                    warning,
                ]
            )
        )
        view["usage"] = usage
        _warn(view, [warning])
    return view
