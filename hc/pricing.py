"""Explicit, editable token-cost estimates. Reported costs remain separate.

Normalized input tokens include cache reads and writes. Tier thresholds apply
per request, never to the sum of a run's input tokens. The catalog is an offline
snapshot, not a claim that a provider's current invoice uses these prices.

Point estimates use ``cost_usd``. A completed, fully counted run whose only
unknown price dimension is cache-write TTL instead has ``cost_usd=None`` and
``estimated_usd_min/max``, ``coverage='bounded'``, and a ``range_reason``. The
range prices observed 5m/1h subsets exactly and only ranges unallocated writes.
Partial telemetry never receives a full-run upper bound. Rollup min/max fields
include points and bounded runs, but describe a costable observed subtotal, not
an eventual total when partial or unknown runs remain. Raw reported USD is
independent of all estimates.
"""

from __future__ import annotations

import math
from copy import deepcopy
from datetime import UTC, datetime

_RATES = (
    "input_per_million",
    "output_per_million",
    "cache_read_per_million",
    "cache_write_per_million",
    "cache_write_1h_per_million",
)
_METADATA = ("priced_as", "provider_id", "source", "source_url", "checked_at", "notes")
_MULTIPLIERS = ("long_context_input_multiplier", "long_context_output_multiplier")
_COMPONENTS = ("uncached_input", "cache_read", "cache_write", "output")


def _number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def validate_pricing(record: dict) -> dict:
    """Validate a full replacement record; null cache rates mean unknown."""
    if not isinstance(record, dict):
        raise ValueError("Pricing must be an object")
    allowed = {*_RATES, *_METADATA, *_MULTIPLIERS, "long_context_threshold"}
    if unknown := record.keys() - allowed:
        raise ValueError(f"Unknown pricing fields: {', '.join(sorted(unknown))}")
    result = deepcopy(record)
    for field in _RATES:
        value = record.get(field)
        if value is None and field not in _RATES[:2]:
            continue
        if not _number(value):
            raise ValueError(f"{field} must be a finite nonnegative number")
        result[field] = float(value)
    for field in _METADATA:
        value = record.get(field)
        if value is not None and (not isinstance(value, str) or len(value) > 4096):
            raise ValueError(f"{field} must be a string of at most 4096 characters")
    threshold = record.get("long_context_threshold")
    if threshold is not None and (
        not _number(threshold) or threshold <= 0 or int(threshold) != threshold
    ):
        raise ValueError("long_context_threshold must be a positive integer")
    for field in _MULTIPLIERS:
        if field in record and (not _number(record[field]) or record[field] <= 0):
            raise ValueError(f"{field} must be a finite positive number")
    result.setdefault("source", "manual")
    return result


def _exact_alias(clause: object, model: str) -> bool:
    """Accept only catalog-declared equality aliases, not prefix/fuzzy matches."""
    if getattr(clause, "equals", None) == model:
        return True
    return any(_exact_alias(part, model) for part in getattr(clause, "or_", ()))


def lookup_catalog(model: str, provider_id: str | None = None) -> dict:
    """Import an exact model from the installed Pydantic genai-prices snapshot.

    No network update, inferred alias, or cross-provider fallback is used.
    Unsupported pricing dimensions/tier shapes require an explicit manual rate.
    """
    from genai_prices import __version__, data_snapshot
    from genai_prices.types import TieredPrices

    if not isinstance(model, str) or not model.strip():
        raise ValueError("A catalog model ID is required")
    model = model.strip().lower()
    if provider_id is not None:
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("provider_id must be a nonempty catalog provider ID")
        provider_id = provider_id.strip().lower()
    providers = data_snapshot.get_snapshot().providers
    if provider_id is not None:
        providers = [provider for provider in providers if provider.id == provider_id]
        if not providers:
            raise ValueError(f"Unknown catalog provider {provider_id!r}")
    matches = [
        (provider, candidate)
        for provider in providers
        for candidate in provider.models
        if candidate.id == model or _exact_alias(candidate.match, model)
    ]
    if not matches:
        raise ValueError(
            f"No exact genai-prices catalog entry for {model!r}"
            + (f" at provider {provider_id!r}" if provider_id else "")
            + "; use the canonical catalog ID or supply manual rates for custom/unlisted models"
        )
    if len(matches) != 1:
        choices = ", ".join(sorted({provider.id for provider, _ in matches}))
        raise ValueError(f"Ambiguous catalog model {model!r}; specify provider_id ({choices})")
    provider, candidate = matches[0]
    now = datetime.now(UTC)
    prices = candidate.get_prices(now)
    catalog_fields = (
        "input_mtok",
        "output_mtok",
        "cache_read_mtok",
        "cache_write_mtok",
        "cache_write_1h_mtok",
    )
    result = {
        "priced_as": candidate.id,
        "provider_id": provider.id,
        "source": f"genai-prices {__version__} (installed snapshot)",
        "source_url": (provider.pricing_urls or ["https://github.com/pydantic/genai-prices"])[0],
        "checked_at": now.isoformat(),
        "notes": "Catalog imported at checked_at; provider prices were not verified live. "
        "Token-only estimate; tool and other non-token charges are excluded.",
    }
    thresholds = set()
    input_multipliers = set()
    for field, catalog_field in zip(_RATES, catalog_fields, strict=True):
        value = getattr(prices, catalog_field, None)
        if isinstance(value, TieredPrices):
            if len(value.tiers) != 1 or value.base <= 0:
                raise ValueError("Catalog pricing has unsupported tiers; supply manual rates")
            thresholds.add(value.tiers[0].start)
            multiplier = float(value.tiers[0].price / value.base)
            if field == "output_per_million":
                result["long_context_output_multiplier"] = multiplier
            else:
                input_multipliers.add(multiplier)
            value = value.base
        elif value is not None:
            if field == "output_per_million":
                result["long_context_output_multiplier"] = 1.0
            else:
                input_multipliers.add(1.0)
        result[field] = None if value is None else float(value)
    if thresholds:
        if len(thresholds) != 1 or len(input_multipliers) != 1:
            raise ValueError("Catalog pricing has incompatible token tiers; supply manual rates")
        result["long_context_threshold"] = thresholds.pop()
        result["long_context_input_multiplier"] = input_multipliers.pop()
    else:
        result.pop("long_context_output_multiplier", None)
    comments = [value for value in (provider.price_comments, candidate.price_comments) if value]
    if comments:
        result["notes"] += " " + " ".join(comments)
    return validate_pricing(result)


def _cache(usage: dict) -> tuple[int | float | None, int | float | None]:
    inputs, cached = usage.get("input_tokens"), usage.get("cached_input_tokens")
    if _number(inputs) and _number(cached) and cached <= inputs:
        return inputs, cached
    return None, None


def _write_ttl_range(usage: dict, record: dict, multiplier: float) -> dict | None:
    """Bound unknown TTLs, preserving known parent writes as a subset, not a total."""
    writes = usage["cache_creation_input_tokens"]
    five = hour = 0
    parent = usage.get("harness_usage")
    if usage.get("accounting_source") == "all_reported_model_usage" and isinstance(parent, dict):
        fields = (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_creation_input_tokens",
        )
        if any(
            not _number(parent.get(field))
            or not _number(usage.get(field))
            or parent[field] > usage[field]
            for field in fields
        ):
            return None
        for field in ("cache_creation_5m_input_tokens", "cache_creation_1h_input_tokens"):
            if parent.get(field) is not None and not _number(parent[field]):
                return None
        # Zero here means no tokens with an observed TTL, not zero cache writes.
        five = parent.get("cache_creation_5m_input_tokens") or 0
        hour = parent.get("cache_creation_1h_input_tokens") or 0
        if five + hour > parent["cache_creation_input_tokens"]:
            return None
    remaining = writes - five - hour
    if remaining < 0:
        return None
    rate, hour_rate = record["cache_write_per_million"], record["cache_write_1h_per_million"]
    known_cost = five * rate + hour * hour_rate
    return {
        "minimum": (known_cost + remaining * min(rate, hour_rate)) * multiplier / 1e6,
        "maximum": (known_cost + remaining * max(rate, hour_rate)) * multiplier / 1e6,
        "reason": f"Cache-write TTL split is unknown for {remaining:,} unallocated write tokens; "
        f"{five:,} known 5m and {hour:,} known 1h write tokens are priced exactly.",
    }


def _price_usage(usage: dict, record: dict, *, per_request: bool = False) -> dict:
    components = dict.fromkeys(_COMPONENTS)
    warnings = []
    inputs = usage.get("input_tokens")
    output = usage.get("output_tokens")
    cached = usage.get("cached_input_tokens")
    writes = usage.get("cache_creation_input_tokens")
    write_range = None
    context_tier_known = True
    input_multiplier = output_multiplier = 1.0
    threshold = record.get("long_context_threshold")
    if threshold is not None and _number(inputs) and inputs > threshold:
        if per_request:
            input_multiplier = record.get("long_context_input_multiplier", 1)
            output_multiplier = record.get("long_context_output_multiplier", 1)
        else:
            context_tier_known = False
            warnings.append(
                "Per-request long-context tier is unverified; standard rates used. "
                "Cumulative run input does not establish a request's context tier."
            )
    if _number(output):
        components["output"] = output * record["output_per_million"] * output_multiplier / 1e6
    else:
        warnings.append("Output token count is missing or invalid")
    if not _number(inputs):
        warnings.append("Input token count is missing or invalid")
    else:
        if inputs == 0:
            cached = 0 if cached is None else cached
            writes = 0 if writes is None else writes
        if _number(cached) and cached == inputs and writes is None:
            writes = 0  # A known inclusive total leaves no possible cache writes.
        if not _number(cached) or not _number(writes):
            if not _number(cached):
                warnings.append("Cache-read token count is missing or invalid")
            if not _number(writes):
                warnings.append("Cache-write token count is missing or invalid")
            # A missing write count does not affect cost when every non-read
            # token has the same rate. Keep the telemetry unknown, not zero.
            if (
                writes is None
                and _number(cached)
                and cached <= inputs
                and (cached == 0 or _number(record.get("cache_read_per_million")))
                and record.get("cache_write_per_million") == record["input_per_million"]
                and record.get("cache_write_1h_per_million", record["input_per_million"])
                == record["input_per_million"]
            ):
                components["uncached_input"] = (
                    (inputs - cached) * record["input_per_million"] * input_multiplier / 1e6
                )
                components["cache_read"] = (
                    cached * (record.get("cache_read_per_million") or 0) * input_multiplier / 1e6
                )
                components["cache_write"] = 0.0
                warnings.append(
                    "Unreported cache writes included in base-rate input; write token count remains unknown"
                )
            elif (
                all(value is None or _number(value) for value in (cached, writes))
                and record.get("cache_read_per_million")
                == record["input_per_million"]
                == record.get("cache_write_per_million")
                and record.get("cache_write_1h_per_million", record["input_per_million"])
                == record["input_per_million"]
            ):
                components["uncached_input"] = (
                    inputs * record["input_per_million"] * input_multiplier / 1e6
                )
                components["cache_read"] = components["cache_write"] = 0.0
                warnings.append("Unknown cache partition priced at identical input rates")
        elif cached + writes > inputs:
            warnings.append("Cache reads plus cache writes exceed inclusive input tokens")
        else:
            uncached = inputs - cached - writes
            components["uncached_input"] = (
                uncached * record["input_per_million"] * input_multiplier / 1e6
            )
            rate = record.get("cache_read_per_million")
            if cached == 0:
                components["cache_read"] = 0.0
            elif rate is not None:
                components["cache_read"] = cached * rate * input_multiplier / 1e6
            else:
                warnings.append("Cache-read rate is unknown")
            rate = record.get("cache_write_per_million")
            hour_rate = record.get("cache_write_1h_per_million")
            hour = usage.get("cache_creation_1h_input_tokens")
            five = usage.get("cache_creation_5m_input_tokens")
            if writes == 0:
                components["cache_write"] = 0.0
            elif rate is None:
                warnings.append("Cache-write rate is unknown")
            elif hour_rate is None or hour_rate == rate:
                components["cache_write"] = writes * rate * input_multiplier / 1e6
            else:
                if hour is None and _number(five) and five <= writes:
                    hour = writes - five
                if (
                    _number(hour)
                    and hour <= writes
                    and (five is None or (_number(five) and five + hour == writes))
                ):
                    components["cache_write"] = (
                        ((writes - hour) * rate + hour * hour_rate) * input_multiplier / 1e6
                    )
                else:
                    warnings.append("Cache-write TTL split is missing or inconsistent")
                    if hour is None and five is None and context_tier_known:
                        write_range = _write_ttl_range(usage, record, input_multiplier)
    for component, value in components.items():
        if value is not None and not _number(value):
            components[component] = None
            warnings.append("Estimated cost exceeds the supported numeric range")
    complete = all(value is not None for value in components.values())
    cost = sum(components.values()) if complete else None
    if cost is not None and not _number(cost):
        cost = None
        warnings.append("Estimated cost exceeds the supported numeric range")
    result = {
        "cost_usd": cost,
        "components": components,
        "warnings": warnings,
        "estimated_usd_min": None,
        "estimated_usd_max": None,
        "range_reason": None,
    }
    other_components = [components[key] for key in _COMPONENTS if key != "cache_write"]
    if write_range and all(_number(value) for value in other_components):
        low = sum(other_components) + write_range["minimum"]
        high = sum(other_components) + write_range["maximum"]
        if _number(low) and _number(high):
            result.update(
                estimated_usd_min=low, estimated_usd_max=high, range_reason=write_range["reason"]
            )
    return result


def renamed_pricing(pricing: dict, renames: dict[str, str]) -> dict:
    """Price each old name at its new name's rates. An old name keeps its rates until then."""
    return {**pricing, **{old: pricing[new] for old, new in renames.items() if new in pricing}}


def _model(run: dict) -> str:
    return run.get("model") or (run.get("profile") or {}).get("model") or "unknown"


def _complete_requests(usage: dict) -> list[dict] | None:
    requests = usage.get("request_usage")
    if not isinstance(requests, list) or not requests or not usage.get("request_usage_reconciled"):
        return None
    if usage.get("request_usage_coverage") != "complete":
        return None
    if any(not isinstance(request, dict) or not request.get("complete") for request in requests):
        return None
    for field in (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_creation_input_tokens",
        "cache_creation_5m_input_tokens",
        "cache_creation_1h_input_tokens",
    ):
        if (
            field.startswith("cache_creation_")
            and field != "cache_creation_input_tokens"
            and usage.get(field) is None
        ):
            continue
        values = [request.get(field) for request in requests]
        if not _number(usage.get(field)) or not all(_number(value) for value in values):
            return None
        if sum(values) != usage[field]:
            return None
    return requests


def prepare_pricing(pricing: dict) -> dict[str, tuple[dict | None, str | None]]:
    """Validate each configured model once for batch run estimation."""
    prepared: dict[str, tuple[dict | None, str | None]] = {}
    for model, raw_record in pricing.items():
        try:
            prepared[model] = (validate_pricing(raw_record), None)
        except ValueError as error:
            prepared[model] = (None, str(error))
    return prepared


def estimate_run(
    run: dict,
    pricing: dict,
    *,
    _prepared: dict[str, tuple[dict | None, str | None]] | None = None,
) -> dict:
    """Estimate a run using explicit model records without changing raw usage."""
    usage = run.get("usage") or {}
    model = _model(run)
    inputs, cached = _cache(usage)
    result = {
        "cost_usd": None,
        "estimated_usd_min": None,
        "estimated_usd_max": None,
        "range_reason": None,
        "range_scope": None,
        "source": "estimated",
        "priced_as": None,
        "pricing_snapshot": None,
        "basis": "Inclusive normalized tokens; cache reads and writes are subtracted once",
        "components": dict.fromkeys(_COMPONENTS),
        "cache_hit_pct": cached / inputs * 100 if inputs else None,
        "warnings": [],
        "coverage": "unknown",
        "complete": False,
        "reported_cost_usd": usage.get("cost_usd"),
    }
    if _prepared is not None:
        entry = _prepared.get(model)
        if entry is None:
            result["warnings"].append(f"No explicit pricing configured for {model!r}")
            return result
        record, error = entry
        if error is not None or record is None:
            result["warnings"].append(f"Invalid pricing for {model!r}: {error}")
            return result
    else:
        raw_record = pricing.get(model)
        if raw_record is None:
            result["warnings"].append(f"No explicit pricing configured for {model!r}")
            return result
        try:
            record = validate_pricing(raw_record)
        except ValueError as error:
            result["warnings"].append(f"Invalid pricing for {model!r}: {error}")
            return result
    result["priced_as"] = record.get("priced_as") or model
    result["pricing_snapshot"] = record
    nested = usage.get("model_usage") or {}
    provenance = run.get("provenance") or {}
    reported_models = provenance.get("reported_models") or []
    if (
        provenance.get("model_audit") == "mismatch"
        or any(name != model for name in reported_models if isinstance(name, str))
        or (len(nested) == 1 and next(iter(nested)) != model)
    ):
        result["warnings"].append(
            "Reported model identity does not match the requested model; "
            "neither a requested-rate estimate nor a cost range is justified."
        )
        return result
    requests = _complete_requests(usage)
    if requests:
        entries = []
        snapshots = {}
        for request in requests:
            name = request.get("model") or model
            if name == model or name == record.get("priced_as"):
                request_record = record
            elif _prepared is not None:
                req_entry = _prepared.get(name)
                if req_entry is None or req_entry[0] is None:
                    result["warnings"].append(
                        f"No valid explicit pricing for request model {name!r}"
                    )
                    return result
                request_record = req_entry[0]
            else:
                try:
                    request_record = validate_pricing(pricing[name])
                except (KeyError, ValueError):
                    result["warnings"].append(
                        f"No valid explicit pricing for request model {name!r}"
                    )
                    return result
            entries.append(_price_usage(request, request_record, per_request=True))
            snapshots[name] = request_record
        for component in _COMPONENTS:
            values = [entry["components"][component] for entry in entries]
            if all(value is not None for value in values):
                result["components"][component] = sum(values)
        result["warnings"] = [warning for entry in entries for warning in entry["warnings"]]
        if all(entry["cost_usd"] is not None for entry in entries):
            result["cost_usd"] = sum(entry["cost_usd"] for entry in entries)
        if len(snapshots) > 1:
            result["pricing_snapshot"] = snapshots
            result["priced_as"] = ", ".join(
                item.get("priced_as") or name for name, item in snapshots.items()
            )
        result["basis"] += "; reconciled per-request counters with request-level context tiers"
    elif len(nested) > 1:
        # Never apply the primary model's price to an unpriced secondary model.
        entries = []
        for name, counters in nested.items():
            if not isinstance(counters, dict):
                result["warnings"].append("Per-model usage is invalid")
                return result
            entries.append(
                estimate_run(
                    {**run, "model": name, "usage": counters}, pricing, _prepared=_prepared
                )
            )
        for field in ("input_tokens", "output_tokens"):
            values = [counters.get(field) for counters in nested.values()]
            if (
                not _number(usage.get(field))
                or not all(_number(value) for value in values)
                or sum(values) != usage[field]
            ):
                result["warnings"].append("Per-model counters do not reconcile run totals")
                return result
        for component in _COMPONENTS:
            values = [entry["components"][component] for entry in entries]
            if all(value is not None for value in values):
                result["components"][component] = sum(values)
        result["warnings"] = [warning for entry in entries for warning in entry["warnings"]]
        result["pricing_snapshot"] = {
            name: entry["pricing_snapshot"] for name, entry in zip(nested, entries, strict=True)
        }
        result["priced_as"] = ", ".join(
            entry["priced_as"] or name for name, entry in zip(nested, entries, strict=True)
        )
        if all(entry["cost_usd"] is not None for entry in entries):
            result["cost_usd"] = sum(entry["cost_usd"] for entry in entries)
        result["basis"] += "; independently priced reconciled per-model counters"
    else:
        result.update(_price_usage(usage, record))
        if len(nested) == 1:
            counters = next(iter(nested.values()))
            if isinstance(counters, dict) and any(
                _number(usage.get(field))
                and _number(counters.get(field))
                and usage[field] != counters[field]
                for field in ("input_tokens", "output_tokens")
            ):
                result["warnings"].append(
                    "Per-model counters disagree with run totals; run-total counters were used. "
                    "Additional model overhead may not be included."
                )
                result["basis"] += "; run-total counters preferred over mismatching model counters"
    service_tiers = {request.get("service_tier") for request in requests or [usage]} - {
        None,
        "standard",
        "default",
    }
    if service_tiers:
        result["warnings"].append(
            "Standard rates used; reported service tier may have different pricing: "
            + ", ".join(sorted(str(tier) for tier in service_tiers))
        )
    elif not all(request.get("service_tier") for request in requests or [usage]):
        result["warnings"].append("Standard service-tier rates assumed; service tier is unreported")
    if usage.get("coverage") in ("partial_message_telemetry", "partial_session", "partial"):
        result["coverage"] = "partial"
        result["warnings"].append(
            "Observed-token estimate (partial): usage is not a verified entire run; "
            "unobserved or in-flight tokens may add cost."
        )
        result["observed_cost_usd"] = result["cost_usd"]
        result.update(estimated_usd_min=None, estimated_usd_max=None, range_reason=None)
    elif result["cost_usd"] is not None:
        result["coverage"] = "complete"
        result.update(estimated_usd_min=result["cost_usd"], estimated_usd_max=result["cost_usd"])
    elif (
        run.get("status") == "completed"
        and usage.get("coverage") in ("reported_snapshot", "complete")
        and result["estimated_usd_min"] is not None
        and result["estimated_usd_max"] is not None
    ):
        result["coverage"] = "bounded"
        result["range_scope"] = "full_reported_token_usage"
        result["warnings"].append(result["range_reason"])
    elif any(value is not None for value in result["components"].values()):
        result["coverage"] = "partial"
        result.update(estimated_usd_min=None, estimated_usd_max=None, range_reason=None)
    result["warnings"] = list(dict.fromkeys(result["warnings"]))
    result["complete"] = result["coverage"] == "complete"
    return result


def summarize_estimates(
    runs: list[dict],
    pricing: dict,
    renames: dict[str, str] | None = None,
    *,
    estimates: list[dict] | None = None,
    _prepared: dict[str, tuple[dict | None, str | None]] | None = None,
) -> dict:
    """Separate estimated/reported totals; cache hit rate is token-weighted."""

    def blank() -> dict:
        return {
            "estimated_usd": 0.0,
            "estimated_runs": 0,
            "estimated_usd_min": None,
            "estimated_usd_max": None,
            "bounded_runs": 0,
            "costable_runs": 0,
            "band_scope": "costable_observed_subtotal",
            "band_coverage": "unknown",
            "unknown_runs": 0,
            "partial_runs": 0,
            "reported_usd": 0.0,
            "reported_runs": 0,
            "total_runs": 0,
            "cache_hit_pct": None,
            "cache_covered_runs": 0,
            "cache_input_tokens": 0,
            "cached_input_tokens": 0,
        }

    prepared = (
        _prepared
        if _prepared is not None
        else (None if estimates is not None else prepare_pricing(pricing))
    )
    totals = blank()
    by_model, by_case, by_task_model = {}, {}, {}
    for index, run in enumerate(runs):
        profile = run.get("profile") or {}
        model = _model(run)
        model = (renames or {}).get(model, model)
        harness = run.get("harness") or profile.get("harness") or "unknown"
        effort = run.get("effort") or profile.get("effort") or "default"
        key = (model, harness, effort)
        case = run.get("case_id") or "unknown"
        identity = {"model": model, "harness": harness, "effort": effort}
        task = {"case_id": case, "case_title": run.get("case_title") or case}
        groups = (
            totals,
            by_model.setdefault(key, {**identity, **blank()}),
            by_case.setdefault(case, {**task, **blank()}),
            by_task_model.setdefault((case, *key), {**task, **identity, **blank()}),
        )
        estimated = (
            estimates[index]
            if estimates is not None
            else estimate_run(run, pricing, _prepared=prepared)
        )
        usage = run.get("usage") or {}
        inputs, cached = _cache(usage)
        for group in groups:
            group["total_runs"] += 1
            bounded = estimated["coverage"] == "bounded"
            point = estimated["cost_usd"]
            if point is None and not bounded:
                group["unknown_runs"] += 1
            elif point is not None:
                group["estimated_runs"] += 1
                group["estimated_usd"] += point
                if estimated["coverage"] == "partial":
                    group["partial_runs"] += 1
            else:
                group["bounded_runs"] += 1
            if point is not None or bounded:
                group["costable_runs"] += 1
                low = point if point is not None else estimated["estimated_usd_min"]
                high = point if point is not None else estimated["estimated_usd_max"]
                group["estimated_usd_min"] = (group["estimated_usd_min"] or 0) + low
                group["estimated_usd_max"] = (group["estimated_usd_max"] or 0) + high
            if _number(usage.get("cost_usd")):
                group["reported_usd"] += usage["cost_usd"]
                group["reported_runs"] += 1
            if inputs is not None:
                group["cache_covered_runs"] += 1
                group["cache_input_tokens"] += inputs
                group["cached_input_tokens"] += cached
    for group in (totals, *by_model.values(), *by_case.values(), *by_task_model.values()):
        if group["costable_runs"]:
            group["band_coverage"] = (
                "partial" if group["unknown_runs"] or group["partial_runs"] else "complete"
            )
        if group["cache_input_tokens"]:
            group["cache_hit_pct"] = (
                100 * group["cached_input_tokens"] / group["cache_input_tokens"]
            )
    return {
        **totals,
        "by_model": sorted(
            by_model.values(),
            key=lambda row: (-row["estimated_usd"], row["model"], row["harness"], row["effort"]),
        ),
        "by_case": sorted(
            by_case.values(), key=lambda row: (-row["estimated_usd"], row["case_id"])
        ),
        "by_task_model": sorted(
            by_task_model.values(),
            key=lambda row: (row["case_id"], row["model"], row["harness"], row["effort"]),
        ),
    }
