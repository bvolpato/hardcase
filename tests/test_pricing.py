from copy import deepcopy

import pytest

from hc.accounting import account_run
from hc.pricing import estimate_run, lookup_catalog, summarize_estimates, validate_pricing
from hc.telemetry import parse_events

SOL = {
    "priced_as": "gpt-5.6-sol",
    "provider_id": "openai",
    "input_per_million": 4,
    "output_per_million": 20,
    "cache_read_per_million": 0.4,
    "cache_write_per_million": 5,
    "long_context_threshold": 272_000,
    "long_context_input_multiplier": 2,
    "long_context_output_multiplier": 1.5,
}
FABLE = {
    "priced_as": "claude-fable-5",
    "provider_id": "anthropic",
    "input_per_million": 10,
    "output_per_million": 50,
    "cache_read_per_million": 1,
    "cache_write_per_million": 12.5,
    "cache_write_1h_per_million": 20,
}
PRICING = {"gpt-6.2-sol": SOL, "claude-opus-5-5": FABLE}


# Archived final CLI shapes: parent counters omit helper/internal request usage.
CLAUDE_FINALS = [
    (
        "lamp",
        (186, 8792045, 193214, 90977),
        (4818, 8956011, 193561, 101848),
        8.25805175,
        16.5161035,
        16.518706,
    ),
    (
        "customers",
        (474, 21275909, 498304, 198849),
        (7172, 21595676, 504728, 222091),
        19.540523,
        39.081046,
        39.129226,
    ),
    (
        "pup",
        (658, 34545152, 866966, 226076),
        (33723, 59541112, 2077890, 500694),
        55.4433335,
        110.886667,
        119.968597,
    ),
]


def claude_final(shape=CLAUDE_FINALS[0]):
    case, parent, full, reported, _, _ = shape
    parsed = parse_events(
        "claude",
        [
            {
                "type": "result",
                "subtype": "success",
                "total_cost_usd": reported,
                "usage": {
                    "input_tokens": parent[0],
                    "cache_read_input_tokens": parent[1],
                    "cache_creation_input_tokens": parent[2],
                    "output_tokens": parent[3],
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": parent[2],
                        "ephemeral_1h_input_tokens": 0,
                    },
                    "service_tier": "standard",
                },
                "modelUsage": {
                    "claude-opus-5-5": {
                        "inputTokens": full[0],
                        "cacheReadInputTokens": full[1],
                        "cacheCreationInputTokens": full[2],
                        "outputTokens": full[3],
                        "costUSD": reported,
                        "costBasis": "unknown",
                    }
                },
            }
        ],
        "claude-opus-5-5",
    )
    return run(
        parsed["usage"],
        model="claude-opus-5-5",
        harness="claude",
        status="completed",
        case_id=case,
    )


@pytest.mark.parametrize("shape", CLAUDE_FINALS, ids=[row[0] for row in CLAUDE_FINALS])
def test_completed_helper_usage_has_bounded_cost_for_only_unallocated_ttl(tmp_path, shape):
    record = account_run(claude_final(shape), tmp_path)
    before = deepcopy(record)
    result = estimate_run(record, PRICING)
    assert result["cost_usd"] is None
    assert result["estimated_usd_min"] == pytest.approx(shape[4])
    assert result["estimated_usd_max"] == pytest.approx(shape[5])
    assert result["coverage"] == "bounded"
    assert result["complete"] is False
    assert result["reported_cost_usd"] == shape[3]
    assert "unallocated" in result["range_reason"]
    assert result["range_scope"] == "full_reported_token_usage"
    assert record == before


@pytest.mark.parametrize("evidence", ["single_model_usage", "audit", "reported_models"])
def test_model_identity_mismatch_never_returns_requested_rate_point_or_band(tmp_path, evidence):
    record = claude_final()
    if evidence == "single_model_usage":
        record["usage"]["model_usage"] = {
            "different-observed-model": next(iter(record["usage"]["model_usage"].values()))
        }
    elif evidence == "audit":
        record["provenance"] = {"model_audit": "mismatch"}
    else:
        record["provenance"] = {"reported_models": ["different-observed-model"]}
    view = account_run(record, tmp_path)
    prices = {**PRICING, "different-observed-model": {**FABLE, "input_per_million": 1}}
    result = estimate_run(view, prices)
    assert result["cost_usd"] is None
    assert result["estimated_usd_min"] is None
    assert result["estimated_usd_max"] is None
    assert result["complete"] is False
    assert "model identity" in " ".join(result["warnings"]).lower()


def test_band_rollup_distinguishes_points_bounds_unknown_and_partial_subtotal(tmp_path):
    point = run(status="completed")
    partial = run(status="running")
    partial["usage"]["coverage"] = "partial_session"
    bounded = account_run(claude_final(), tmp_path)
    unknown = run({"input_tokens": None}, status="queued")
    result = summarize_estimates([point, partial, bounded, unknown], PRICING)
    points = 2 * estimate_run(point, PRICING)["cost_usd"]
    assert result["estimated_runs"] == 2
    assert result["bounded_runs"] == 1
    assert result["unknown_runs"] == 1
    assert result["partial_runs"] == 1
    assert result["costable_runs"] == 3
    assert result["estimated_usd"] == pytest.approx(points)
    assert result["estimated_usd_min"] == pytest.approx(points + CLAUDE_FINALS[0][4])
    assert result["estimated_usd_max"] == pytest.approx(points + CLAUDE_FINALS[0][5])
    assert result["band_scope"] == "costable_observed_subtotal"
    assert result["band_coverage"] == "partial"
    assert sum(row["bounded_runs"] for row in result["by_case"]) == 1
    assert sum(row["bounded_runs"] for row in result["by_model"]) == 1
    assert sum(row["bounded_runs"] for row in result["by_task_model"]) == 1


@pytest.mark.parametrize(
    "field",
    [
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_creation_input_tokens",
    ],
)
def test_missing_billable_category_never_gets_a_manufactured_band(tmp_path, field):
    record = account_run(claude_final(), tmp_path)
    record["usage"][field] = None
    result = estimate_run(record, PRICING)
    assert result["cost_usd"] is None
    assert result["estimated_usd_min"] is None
    assert result["estimated_usd_max"] is None
    assert result["coverage"] != "bounded"


def test_partial_or_unverified_context_cannot_get_a_full_run_upper_bound(tmp_path):
    record = account_run(claude_final(), tmp_path)
    record["usage"]["coverage"] = "partial_session"
    result = estimate_run(record, PRICING)
    assert result["coverage"] == "partial"
    assert result["estimated_usd_max"] is None
    record["usage"]["coverage"] = "reported_snapshot"
    record["status"] = "running"
    assert estimate_run(record, PRICING)["estimated_usd_max"] is None
    record["status"] = "completed"
    tiered = {**FABLE, "long_context_threshold": 272000, "long_context_input_multiplier": 2}
    assert estimate_run(record, {record["model"]: tiered})["estimated_usd_max"] is None


def test_parent_known_ttls_are_exact_and_only_remaining_writes_use_minmax(tmp_path):
    record = account_run(claude_final(), tmp_path)
    parent = record["usage"]["harness_usage"]
    parent["cache_creation_5m_input_tokens"] -= 100
    parent["cache_creation_1h_input_tokens"] = 100
    result = estimate_run(record, PRICING)
    known_hour_premium = 100 * (20 - 12.5) / 1e6
    assert result["estimated_usd_min"] == pytest.approx(CLAUDE_FINALS[0][4] + known_hour_premium)
    assert result["estimated_usd_max"] == pytest.approx(CLAUDE_FINALS[0][5] + known_hour_premium)
    assert "100 known 1h" in result["range_reason"]
    parent["cache_creation_1h_input_tokens"] = parent["cache_creation_input_tokens"] + 1
    invalid = estimate_run(record, PRICING)
    assert invalid["estimated_usd_min"] is None
    assert invalid["estimated_usd_max"] is None


def test_band_rollup_complete_and_all_unknown_have_distinct_coverage(tmp_path):
    bounded = account_run(claude_final(), tmp_path)
    result = summarize_estimates([bounded], PRICING)
    assert result["bounded_runs"] == result["costable_runs"] == 1
    assert result["estimated_runs"] == result["unknown_runs"] == 0
    assert result["band_coverage"] == "complete"
    unknown = summarize_estimates([run({"input_tokens": None})], PRICING)
    assert unknown["estimated_usd_min"] is None
    assert unknown["estimated_usd_max"] is None
    assert unknown["band_coverage"] == "unknown"


def test_unknown_cache_writes_are_priceable_when_writes_share_base_rate():
    rates = {
        "input_per_million": 1.4,
        "output_per_million": 4.4,
        "cache_read_per_million": 0.14,
        "cache_write_per_million": 1.4,
    }
    record = run(
        {
            "input_tokens": 1000,
            "output_tokens": 100,
            "cached_input_tokens": 800,
            "cache_creation_input_tokens": None,
        },
        model="glm",
    )
    result = estimate_run(record, {"glm": rates})
    assert result["cost_usd"] == pytest.approx(0.000832)
    assert record["usage"]["cache_creation_input_tokens"] is None
    assert "base-rate input" in " ".join(result["warnings"])
    rates["cache_write_1h_per_million"] = 2.8
    assert estimate_run(record, {"glm": rates})["cost_usd"] is None


def run(usage=None, **kwargs):
    return {
        "model": "gpt-6.2-sol",
        "harness": "codex",
        "effort": "xhigh",
        "case_id": "one",
        "usage": usage
        if usage is not None
        else {
            "input_tokens": 100,
            "output_tokens": 10,
            "cached_input_tokens": 80,
            "cache_creation_input_tokens": 5,
        },
        **kwargs,
    }


def test_real_codex_usage_prices_cache_writes_once_and_keeps_raw_cost():
    # Normalized counters from the real completed Bubble run.
    record = run(
        {
            "input_tokens": 183441,
            "output_tokens": 9730,
            "cached_input_tokens": 136884,
            "cache_creation_input_tokens": 46542,
            "cost_usd": None,
        }
    )
    before = deepcopy(record)
    result = estimate_run(record, PRICING)
    assert result["cost_usd"] == pytest.approx(0.4821236)
    assert result["components"] == pytest.approx(
        {
            "uncached_input": 0.00006,
            "cache_read": 0.0547536,
            "cache_write": 0.23271,
            "output": 0.1946,
        }
    )
    assert result["cache_hit_pct"] == pytest.approx(100 * 136884 / 183441)
    assert result["reported_cost_usd"] is None
    assert record == before
    assert result["pricing_snapshot"] is not SOL


def test_real_claude_shape_includes_reads_writes_and_separates_reported_dollars():
    # Anthropic input excludes cache; normalization makes the inclusive total.
    parsed = parse_events(
        "claude",
        [
            {
                "type": "result",
                "subtype": "success",
                "total_cost_usd": 0.6526715,
                "usage": {
                    "input_tokens": 20,
                    "output_tokens": 9363,
                    "cache_read_input_tokens": 291933,
                    "cache_creation_input_tokens": 41772,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 41772,
                        "ephemeral_1h_input_tokens": 0,
                    },
                    "service_tier": "standard",
                },
            }
        ],
        "claude-opus-5-5",
    )
    result = estimate_run(run(parsed["usage"], model="claude-opus-5-5"), PRICING)
    assert parsed["usage"]["input_tokens"] == 333725
    assert result["cost_usd"] == pytest.approx(1.282433)
    assert result["components"]["uncached_input"] == pytest.approx(0.0002)
    assert result["reported_cost_usd"] == 0.6526715


def test_cache_write_ttl_split_charges_one_hour_and_five_minutes_separately():
    usage = {
        "input_tokens": 1000,
        "output_tokens": 0,
        "cached_input_tokens": 400,
        "cache_creation_input_tokens": 500,
        "cache_creation_1h_input_tokens": 200,
        "cache_creation_5m_input_tokens": 300,
    }
    result = estimate_run(run(usage, model="claude-opus-5-5"), PRICING)
    assert result["components"]["cache_write"] == pytest.approx(0.00775)
    assert result["cost_usd"] == pytest.approx(0.00915)
    usage.pop("cache_creation_1h_input_tokens")
    assert estimate_run(run(usage, model="claude-opus-5-5"), PRICING)[
        "cost_usd"
    ] == pytest.approx(result["cost_usd"])
    usage.pop("cache_creation_5m_input_tokens")
    unknown = estimate_run(run(usage, model="claude-opus-5-5"), PRICING)
    assert unknown["cost_usd"] is None
    assert "TTL split" in " ".join(unknown["warnings"])


@pytest.mark.parametrize("field", ["cached_input_tokens", "cache_creation_input_tokens"])
def test_missing_cache_counts_do_not_become_zero(field):
    record = run()
    record["usage"].pop(field)
    result = estimate_run(record, PRICING)
    assert result["cost_usd"] is None
    assert result["coverage"] == "partial"
    assert "missing or invalid" in " ".join(result["warnings"])


def test_zero_is_known_and_all_cache_read_leaves_no_possible_cache_writes():
    empty = estimate_run(run({"input_tokens": 0, "output_tokens": 0}), PRICING)
    assert empty["cost_usd"] == 0
    assert empty["cache_hit_pct"] is None
    cached = estimate_run(
        run(
            {
                "input_tokens": 100,
                "output_tokens": 0,
                "cached_input_tokens": 100,
            }
        ),
        PRICING,
    )
    assert cached["cost_usd"] == pytest.approx(0.00004)
    assert cached["cache_hit_pct"] == 100


def test_missing_rates_only_block_nonzero_corresponding_usage():
    pricing = {"gpt-6.2-sol": {**SOL, "cache_read_per_million": None}}
    assert estimate_run(run(), pricing)["cost_usd"] is None
    record = run()
    record["usage"]["cached_input_tokens"] = 0
    assert estimate_run(record, pricing)["cost_usd"] is not None


def test_invalid_cache_partition_is_not_clamped_or_double_billed():
    record = run()
    record["usage"]["cache_creation_input_tokens"] = 21
    estimate = estimate_run(record, PRICING)
    assert estimate["cost_usd"] is None
    assert "exceed" in " ".join(estimate["warnings"])


def test_identical_rates_make_unknown_cache_partition_irrelevant():
    pricing = {
        "same": {
            "input_per_million": 1,
            "output_per_million": 1,
            "cache_read_per_million": 1,
            "cache_write_per_million": 1,
        }
    }
    record = run({"input_tokens": 1000, "output_tokens": 10}, model="same")
    assert estimate_run(record, pricing)["cost_usd"] == pytest.approx(0.00101)
    record["usage"]["cached_input_tokens"] = -1
    assert estimate_run(record, pricing)["cost_usd"] is None


def test_cumulative_input_cannot_activate_long_context_multiplier():
    record = run(
        {
            "input_tokens": 2254022,
            "output_tokens": 26677,
            "cached_input_tokens": 2163027,
            "cache_creation_input_tokens": 90887,
        }
    )
    result = estimate_run(record, PRICING)
    expected = (108 * 4 + 2163027 * 0.4 + 90887 * 5 + 26677 * 20) / 1e6
    assert result["cost_usd"] == pytest.approx(expected)
    assert "Per-request long-context tier is unverified" in " ".join(result["warnings"])


def request(input_tokens, **kwargs):
    return {
        "input_tokens": input_tokens,
        "context_tokens": input_tokens,
        "output_tokens": 100,
        "cached_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "model": "gpt-6.2-sol",
        "complete": True,
        "coverage": "complete",
        "service_tier": "standard",
        **kwargs,
    }


def with_requests(requests):
    return run(
        {
            **{
                field: sum(item[field] for item in requests)
                for field in (
                    "input_tokens",
                    "output_tokens",
                    "cached_input_tokens",
                    "cache_creation_input_tokens",
                )
            },
            "request_usage": requests,
            "request_usage_reconciled": True,
            "request_usage_coverage": "complete",
        }
    )


def test_reconciled_requests_apply_threshold_to_each_request_not_run_sum():
    record = with_requests([request(200_000), request(200_000)])
    assert estimate_run(record, PRICING)["cost_usd"] == pytest.approx(1.604)
    record = with_requests([request(272_000), request(272_001)])
    result = estimate_run(record, PRICING)
    assert result["cost_usd"] == pytest.approx(
        (272000 * 4 + 100 * 20 + 272001 * 8 + 100 * 30) / 1e6
    )
    assert "request-level context tiers" in result["basis"]
    assert not result["warnings"]


def test_unreconciled_request_claim_is_rechecked():
    record = with_requests([request(300_000)])
    record["usage"]["input_tokens"] = 400_000
    result = estimate_run(record, PRICING)
    assert result["cost_usd"] == pytest.approx(1.602)
    assert "Per-request long-context tier is unverified" in " ".join(result["warnings"])


def test_partial_telemetry_does_not_claim_complete_run_cost():
    record = with_requests([request(100)])
    record["usage"]["coverage"] = "partial_session"
    result = estimate_run(record, PRICING)
    assert result["coverage"] == "partial"
    assert result["cost_usd"] == pytest.approx(0.0024)
    assert result["complete"] is False
    assert result["observed_cost_usd"] == pytest.approx(0.0024)
    summary = summarize_estimates([record], PRICING)
    assert summary["estimated_usd"] == pytest.approx(0.0024)
    assert summary["estimated_runs"] == summary["partial_runs"] == 1
    assert summary["unknown_runs"] == 0


def test_mismatching_single_model_counters_warn_and_do_not_replace_run_totals():
    record = run()
    expected = estimate_run(record, PRICING)["cost_usd"]
    record["usage"]["model_usage"] = {"gpt-6.2-sol": {**record["usage"], "input_tokens": 9000}}
    result = estimate_run(record, PRICING)
    assert result["cost_usd"] == expected
    assert "Additional model overhead" in " ".join(result["warnings"])


def test_multiple_models_need_explicit_prices_and_reconciled_counters():
    a, b = run()["usage"], run()["usage"]
    record = run(
        {
            "input_tokens": 200,
            "output_tokens": 20,
            "model_usage": {"gpt-6.2-sol": a, "secondary": b},
        }
    )
    unknown = estimate_run(record, PRICING)
    assert unknown["cost_usd"] is None
    assert "secondary" in " ".join(unknown["warnings"])
    prices = {**PRICING, "secondary": SOL}
    assert estimate_run(record, prices)["cost_usd"] == pytest.approx(
        2 * estimate_run(run(), PRICING)["cost_usd"]
    )
    record["usage"]["input_tokens"] = 201
    assert estimate_run(record, prices)["cost_usd"] is None


def test_summary_weights_cache_tokens_and_separates_unknown_and_reported_costs():
    first = run(
        {
            "input_tokens": 100,
            "output_tokens": 0,
            "cached_input_tokens": 100,
            "cache_creation_input_tokens": 0,
            "cost_usd": 8,
        }
    )
    second = run(
        {
            "input_tokens": 900,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cost_usd": 0,
        },
        case_id="two",
        effort="low",
    )
    unknown = run({"input_tokens": 100, "output_tokens": 10}, case_id="two")
    result = summarize_estimates([first, second, unknown], PRICING)
    assert result["cache_hit_pct"] == 10  # Not the mean of 100% and 0%.
    assert result["cache_covered_runs"] == 2
    assert result["estimated_usd"] == pytest.approx(0.00364)
    assert result["estimated_runs"] == 2
    assert result["unknown_runs"] == 1
    assert result["reported_usd"] == 8
    assert result["reported_runs"] == 2
    assert len(result["by_model"]) == 2
    assert len(result["by_case"]) == 2
    assert len(result["by_task_model"]) == 3


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), True, "4", None])
def test_validation_rejects_invalid_required_rates(value):
    with pytest.raises(ValueError, match="input_per_million"):
        validate_pricing({**SOL, "input_per_million": value})


def test_validation_preserves_zero_null_and_metadata_but_rejects_unknown_fields():
    assert (
        validate_pricing({**SOL, "cache_read_per_million": None})["cache_read_per_million"] is None
    )
    assert validate_pricing({**SOL, "input_per_million": 0})["input_per_million"] == 0
    with pytest.raises(ValueError, match="Unknown pricing fields"):
        validate_pricing({**SOL, "cache_read_per_millon": 0.1})
    with pytest.raises(ValueError, match="positive integer"):
        validate_pricing({**SOL, "long_context_threshold": 0})


def test_unrepresentable_cost_does_not_emit_infinity_into_api_json():
    pricing = {"gpt-6.2-sol": {**SOL, "output_per_million": 1e308}}
    record = run()
    record["usage"]["output_tokens"] = 1e308
    result = estimate_run(record, pricing)
    assert result["cost_usd"] is None
    assert result["components"]["output"] is None
    assert "numeric range" in " ".join(result["warnings"])


def test_catalog_uses_real_installed_pydantic_data_and_does_not_guess_aliases():
    fable = lookup_catalog("claude-fable-5", "anthropic")
    assert fable["input_per_million"] == 10
    assert fable["cache_write_1h_per_million"] == 20
    assert "genai-prices" in fable["source"]
    assert "not verified live" in fable["notes"]
    sol = lookup_catalog("gpt-5.6-sol", "openai")
    assert sol["long_context_threshold"] == 272000
    assert sol["long_context_input_multiplier"] == 2
    with pytest.raises(ValueError, match="No exact"):
        lookup_catalog("claude-unlisted-custom", "anthropic")
    with pytest.raises(ValueError, match="No exact"):
        lookup_catalog("gpt-5.6-sol-fictional-price-route", "openai")
    with pytest.raises(ValueError, match="Unknown catalog provider"):
        lookup_catalog("gpt-5.6-sol", "not-a-provider")
