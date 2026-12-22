import json
import os
from copy import deepcopy

import pytest

from hc.accounting import account_run, weighted_cache_hit_pct
from hc.pricing import estimate_run

MODEL = "baseten/zai-org/GLM-5.3"


def run(**kwargs):
    return {
        "id": "run-one",
        "model": MODEL,
        "harness": "opencode",
        "effort": "max",
        "status": "completed",
        "usage": {
            "input_tokens": 9322,
            "output_tokens": 407,
            "cached_input_tokens": 8992,
            "cache_creation_input_tokens": 0,
            "cost_usd": None,
            "harness_reported_cost_usd": 0.02,
        },
        **kwargs,
    }


def request(identity="req-one", **kwargs):
    return {
        "type": "gateway.request",
        "run_id": "run-one",
        "request_id": identity,
        "model": MODEL,
        "effort": "max",
        "status": 200,
        "complete": True,
        "usage": {
            "prompt_tokens": 9006,
            "completion_tokens": 151,
            "total_tokens": 9157,
            "prompt_tokens_details": {"cached_tokens": 128},
            "completion_tokens_details": {"reasoning_tokens": 90},
        },
        **kwargs,
    }


def write_audit(directory, rows):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gateway-usage.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def test_real_gateway_format_includes_helpers_without_readding_reasoning(tmp_path):
    # The four observed real preflight calls include calls absent from CLI stdout.
    rows = []
    for index, (inputs, output, cached, reasoning) in enumerate(
        (
            (9006, 151, 128, 90),
            (9322, 407, 8992, 379),
            (9761, 94, 9312, 43),
            (9937, 6, 9760, 0),
        )
    ):
        rows.append(
            request(
                str(index),
                usage={
                    "prompt_tokens": inputs,
                    "completion_tokens": output,
                    "prompt_tokens_details": {"cached_tokens": cached},
                    "completion_tokens_details": {"reasoning_tokens": reasoning},
                },
            )
        )
    directory = tmp_path / "run-one"
    path = write_audit(directory, rows)
    original = run()
    before = deepcopy(original)
    file_before = path.read_bytes()
    view = account_run(original, directory)
    usage = view["usage"]
    assert usage["input_tokens"] == 38026
    assert usage["output_tokens"] == 658
    assert usage["reasoning_tokens"] == 512
    assert usage["total_tokens"] == 38684
    assert usage["cached_input_tokens"] == 28192
    assert usage["cache_creation_input_tokens"] is None
    assert usage["uncached_input_tokens"] is None
    assert usage["cost_usd"] is None
    assert usage["cache_hit_pct"] == pytest.approx(74.13874717298691)
    assert usage["harness_usage"] == original["usage"]
    assert usage["harness_usage"] is not original["usage"]
    assert usage["harness_reported_cost_usd"] == 0.02
    assert usage["source"] == "gateway_audit"
    assert usage["coverage"] == "complete"
    assert usage["request_usage_reconciled"] is True
    assert all(row["model_source"] == "gateway_enforced_request" for row in usage["request_usage"])
    audit = view["provenance"]["gateway_audit"]
    assert audit["request_count"] == audit["usage_requests"] == 4
    assert audit["models"] == [MODEL]
    assert audit["efforts"] == ["max"]
    assert audit["model_identity_basis"] == "enforced_request_body_not_provider_weights"
    assert original == before
    assert path.read_bytes() == file_before
    assert account_run(view, directory) == view


def test_duplicate_requests_are_not_charged_twice(tmp_path):
    write_audit(tmp_path, [request(), request()])
    view = account_run(run(), tmp_path)
    assert view["usage"]["input_tokens"] == 9006
    assert view["provenance"]["gateway_audit"]["request_count"] == 1
    assert view["usage"]["coverage"] == "complete"


def test_conflicting_duplicate_uses_latest_snapshot_and_marks_partial(tmp_path):
    first = request(complete=False)
    write_audit(tmp_path, [first, request()])
    view = account_run(run(), tmp_path)
    assert view["usage"]["input_tokens"] == 9006
    assert view["usage"]["coverage"] == "partial"
    assert "conflicting duplicate" in " ".join(view["warnings"])


@pytest.mark.parametrize("status", ["running", "queued", "timed_out", "failed", "cancelled"])
def test_noncompleted_runs_have_partial_audit_coverage(tmp_path, status):
    write_audit(tmp_path, [request()])
    view = account_run(run(status=status), tmp_path)
    assert view["usage"]["input_tokens"] == 9006
    assert view["usage"]["coverage"] == "partial"
    assert view["provenance"]["gateway_audit"]["coverage"] == "partial"


def test_missing_request_usage_does_not_become_zero(tmp_path):
    write_audit(tmp_path, [request(), request("error", status=500, complete=False, usage=None)])
    view = account_run(run(), tmp_path)
    assert view["usage"]["input_tokens"] is None
    assert view["usage"]["output_tokens"] is None
    assert view["usage"]["cached_input_tokens"] is None
    assert view["usage"]["coverage"] == "partial"
    assert view["provenance"]["gateway_audit"]["usage_requests"] == 1
    assert view["provenance"]["gateway_audit"]["request_count"] == 2
    assert view["usage"]["request_usage_reconciled"] is False


def credential_failure(**changes):
    return request(
        "auth-failed",
        **{
            "status": 502,
            "attempts": 0,
            "complete": False,
            "error_code": "gateway_credential_refresh_failed",
            "usage": None,
            **changes,
        },
    )


def test_pre_inference_credential_failure_keeps_successful_usage_and_failure_audit(tmp_path):
    failure = credential_failure()
    path = write_audit(tmp_path, [failure, request()])
    raw = path.read_bytes()
    original = run()
    before = deepcopy(original)
    view = account_run(original, tmp_path)
    usage = view["usage"]
    assert usage["input_tokens"] == 9006
    assert usage["output_tokens"] == 151
    assert usage["cached_input_tokens"] == 128
    assert usage["reasoning_tokens"] == 90
    assert usage["total_tokens"] == 9157
    assert usage["cache_creation_input_tokens"] is None
    assert usage["uncached_input_tokens"] is None
    assert usage["coverage"] == "complete"
    assert usage["request_usage_reconciled"] is True
    assert [row["request_id"] for row in usage["request_usage"]] == ["req-one"]
    audit = view["provenance"]["gateway_audit"]
    assert audit["request_count"] == 2
    assert audit["usage_requests"] == audit["inference_request_count"] == 1
    assert audit["pre_inference_failures"] == [
        {
            "request_id": "auth-failed",
            "model": MODEL,
            "effort": "max",
            "status": 502,
            "attempts": 0,
            "complete": False,
            "error_code": "gateway_credential_refresh_failed",
            "usage": None,
        }
    ]
    assert "before any upstream attempt" in " ".join(view["warnings"])
    assert original == before and path.read_bytes() == raw
    assert account_run(view, tmp_path) == view
    json.dumps(view, allow_nan=False)


@pytest.mark.parametrize(
    "changes",
    [
        {"attempts": 1},
        {"attempts": False},
        {"attempts": 0.0},
        {"attempts": "0"},
        {"attempts": None},
        {"status": 500},
        {"status": 502.0},
        {"complete": True},
        {"complete": 0},
        {"error_code": "upstream_connection_failed"},
        {"usage": {}},
    ],
)
def test_attempted_or_ambiguous_credential_failures_keep_unknown_usage(tmp_path, changes):
    write_audit(tmp_path, [credential_failure(**changes), request()])
    view = account_run(run(), tmp_path)
    assert view["usage"]["input_tokens"] is None
    assert view["usage"]["output_tokens"] is None
    assert view["usage"]["coverage"] == "partial"
    assert view["provenance"]["gateway_audit"]["pre_inference_failures"] == []


def test_missing_usage_field_or_conflicting_attempt_history_cannot_prove_no_inference(tmp_path):
    failure = credential_failure()
    del failure["usage"]
    write_audit(tmp_path, [failure, request()])
    view = account_run(run(), tmp_path)
    assert view["usage"]["output_tokens"] is None
    assert view["provenance"]["gateway_audit"]["pre_inference_failures"] == []
    write_audit(tmp_path, [credential_failure(attempts=1), credential_failure(), request()])
    view = account_run(run(), tmp_path)
    assert view["usage"]["output_tokens"] is None
    assert view["usage"]["coverage"] == "partial"
    assert view["provenance"]["gateway_audit"]["pre_inference_failures"] == []


def test_only_pre_inference_failure_does_not_fabricate_model_token_counters(tmp_path):
    write_audit(tmp_path, [credential_failure()])
    view = account_run(run(status="failed"), tmp_path)
    assert view["usage"]["input_tokens"] is None
    assert view["usage"]["output_tokens"] is None
    assert view["usage"]["coverage"] == "partial"
    assert view["usage"]["request_usage_reconciled"] is False
    assert view["provenance"]["gateway_audit"]["inference_request_count"] == 0
    assert len(view["provenance"]["gateway_audit"]["pre_inference_failures"]) == 1


def test_missing_cache_and_reasoning_counts_remain_unknown(tmp_path):
    write_audit(tmp_path, [request(usage={"prompt_tokens": 100, "completion_tokens": 20})])
    usage = account_run(run(), tmp_path)["usage"]
    assert usage["input_tokens"] == 100
    assert usage["output_tokens"] == 20
    assert usage["cached_input_tokens"] is None
    assert usage["cache_creation_input_tokens"] is None
    assert usage["reasoning_tokens"] is None
    assert usage["cache_hit_pct"] is None


@pytest.mark.parametrize("different", [{"model": "wrong-model"}, {"run_id": "another-run"}])
def test_wrong_model_or_run_cannot_be_charged_to_this_run(tmp_path, different):
    write_audit(tmp_path, [request(**different)])
    original = run()
    view = account_run(original, tmp_path)
    assert view["usage"] == original["usage"]
    assert "does not match" in " ".join(view["warnings"])


def test_effort_mismatch_is_visible_and_partial(tmp_path):
    write_audit(tmp_path, [request(effort="low")])
    view = account_run(run(), tmp_path)
    assert view["usage"]["input_tokens"] == 9006
    assert view["provenance"]["gateway_audit"]["efforts"] == ["low"]
    assert view["usage"]["coverage"] == "partial"


@pytest.mark.parametrize("suffix", [b"{partial", b'{"type":"gateway.request","value":NaN}\n'])
def test_truncated_or_nonfinite_rows_do_not_break_the_accounting_view(tmp_path, suffix):
    path = write_audit(tmp_path, [request()])
    with path.open("ab") as handle:
        handle.write(suffix)
    view = account_run(run(), tmp_path)
    assert view["usage"]["input_tokens"] == 9006
    assert view["usage"]["coverage"] == "partial"
    json.dumps(view, allow_nan=False)


def test_missing_log_is_a_deep_copied_identity(tmp_path):
    original = run()
    view = account_run(original, tmp_path)
    assert view == original
    assert view is not original
    assert view["usage"] is not original["usage"]


def test_oversized_audit_is_bounded_and_preserves_native_counters(tmp_path, monkeypatch):
    write_audit(tmp_path, [request()])
    monkeypatch.setattr("hc.accounting.MAX_GATEWAY_BYTES", 10)
    original = run()
    view = account_run(original, tmp_path)
    assert view["usage"] == original["usage"]
    assert "exceeds 10 bytes" in " ".join(view["warnings"])


def test_audit_file_and_directory_symlinks_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    write_audit(outside, [request()])
    directory = tmp_path / "run-one"
    directory.mkdir()
    (directory / "gateway-usage.jsonl").symlink_to(outside / "gateway-usage.jsonl")
    original = run()
    assert account_run(original, directory)["usage"] == original["usage"]
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(outside, target_is_directory=True)
    assert account_run(original, linked_parent)["usage"] == original["usage"]
    child = outside / "child"
    write_audit(child, [request()])
    assert account_run(original, linked_parent / "child")["usage"] == original["usage"]


def test_traversal_and_nonregular_files_are_rejected(tmp_path):
    directory = tmp_path / "run-one"
    directory.mkdir()
    outside = tmp_path / "outside"
    write_audit(outside, [request()])
    original = run()
    traversal = account_run(original, directory / ".." / "outside")
    assert traversal["usage"] == original["usage"]
    assert "traversal" in " ".join(traversal["warnings"])
    os.mkfifo(directory / "gateway-usage.jsonl")
    fifo = account_run(original, directory)
    assert fifo["usage"] == original["usage"]
    assert "regular file" in " ".join(fifo["warnings"])


def claude_run():
    parent = {
        "input_tokens": 333725,
        "output_tokens": 9363,
        "cached_input_tokens": 291933,
        "cache_creation_input_tokens": 41772,
        "cache_creation_5m_input_tokens": 41772,
        "cache_creation_1h_input_tokens": 0,
        "cost_usd": 0.6526715,
        "cost_source": "reported",
        "request_usage": [{"input_tokens": 333725}],
        "request_usage_reconciled": True,
        "request_usage_coverage": "complete",
        "model_usage": {
            "claude-opus-5-5": {
                "input_tokens": 335916,
                "output_tokens": 9383,
                "cached_input_tokens": 291933,
                "cache_creation_input_tokens": 41772,
                "cost_usd": 0.6526715,
            }
        },
    }
    return run(harness="claude", model="claude-opus-5-5", usage=parent)


def test_claude_real_modelusage_replaces_parent_without_double_counting(tmp_path):
    original = claude_run()
    before = deepcopy(original)
    view = account_run(original, tmp_path)
    usage = view["usage"]
    assert usage["input_tokens"] == 335916
    assert usage["output_tokens"] == 9383
    assert usage["uncached_input_tokens"] == 2211
    assert usage["cache_creation_5m_input_tokens"] == 41772
    assert usage["cache_creation_1h_input_tokens"] == 0
    assert usage["cost_usd"] == 0.6526715
    assert usage["accounting_source"] == "all_reported_model_usage"
    assert usage["harness_usage"] == original["usage"]
    assert usage["request_usage"] == []
    assert usage["request_usage_reconciled"] is False
    assert original == before
    assert account_run(view, tmp_path) == view
    estimated = estimate_run(
        view,
        {
            "claude-opus-5-5": {
                "input_per_million": 10,
                "output_per_million": 50,
                "cache_read_per_million": 1,
                "cache_write_per_million": 12.5,
                "cache_write_1h_per_million": 20,
            }
        },
    )
    assert estimated["cost_usd"] == pytest.approx(1.305343)
    assert estimated["reported_cost_usd"] == 0.6526715


def test_claude_extra_writes_cannot_reuse_parent_ttl_split(tmp_path):
    original = claude_run()
    original["usage"]["model_usage"]["claude-opus-5-5"]["cache_creation_input_tokens"] += 100
    usage = account_run(original, tmp_path)["usage"]
    assert usage["cache_creation_input_tokens"] == 41872
    assert usage["cache_creation_5m_input_tokens"] is None
    assert usage["cache_creation_1h_input_tokens"] is None


@pytest.mark.parametrize(
    "change", ["multiple_models", "lower_counts", "missing_counts", "wrong_model"]
)
def test_ambiguous_claude_modelusage_preserves_parent_counters(tmp_path, change):
    original = claude_run()
    models = original["usage"]["model_usage"]
    if change == "multiple_models":
        models["helper"] = deepcopy(models["claude-opus-5-5"])
    elif change == "lower_counts":
        models["claude-opus-5-5"]["output_tokens"] = 0
    elif change == "missing_counts":
        models["claude-opus-5-5"].pop("cached_input_tokens")
    else:
        models["different-model"] = models.pop("claude-opus-5-5")
    view = account_run(original, tmp_path)
    assert view["usage"] == original["usage"]
    assert "parent counters retained" in " ".join(view["warnings"])


def test_running_claude_keeps_parent_telemetry(tmp_path):
    original = claude_run()
    original["status"] = "running"
    assert account_run(original, tmp_path) == original


def test_cache_helper_weights_tokens_and_excludes_unknown_denominators():
    records = [
        {"input_tokens": 100, "cached_input_tokens": 100},
        {"input_tokens": 900, "cached_input_tokens": 0},
        {"input_tokens": 1000, "cached_input_tokens": None},
    ]
    assert weighted_cache_hit_pct(records) == 10
    assert weighted_cache_hit_pct([{"usage": records[0]}]) == 100
    assert weighted_cache_hit_pct([{"input_tokens": 0, "cached_input_tokens": 0}]) is None


@pytest.mark.parametrize("extra_writes", [0, 100])
def test_incomplete_event_stream_survives_claude_enrichment_and_blocks_full_cost(
    tmp_path, extra_writes
):
    original = claude_run()
    original["usage"]["coverage"] = "partial"
    original["usage"]["event_stream"] = {"complete": False, "skipped_records": 1}
    original["usage"]["model_usage"]["claude-opus-5-5"]["cache_creation_input_tokens"] += (
        extra_writes
    )
    before = deepcopy(original)
    view = account_run(original, tmp_path)
    assert view["usage"]["input_tokens"] == 335916
    assert view["usage"]["cache_creation_input_tokens"] == 41772 + extra_writes
    assert view["usage"]["coverage"] == "partial"
    assert view["usage"]["event_stream"] == original["usage"]["event_stream"]
    assert "event records" in " ".join(view["warnings"])
    estimated = estimate_run(
        view,
        {
            "claude-opus-5-5": {
                "input_per_million": 10,
                "output_per_million": 50,
                "cache_read_per_million": 1,
                "cache_write_per_million": 12.5,
                "cache_write_1h_per_million": 20,
            }
        },
    )
    assert estimated["coverage"] == "partial"
    assert estimated["complete"] is False
    assert estimated["estimated_usd_max"] is None
    if extra_writes == 0:
        assert estimated["cost_usd"] == pytest.approx(1.305343)
    assert original == before
    assert account_run(view, tmp_path) == view


def test_only_explicit_event_stream_gap_demotes_independent_gateway_accounting(tmp_path):
    write_audit(tmp_path, [request()])
    original = run()
    original["usage"]["coverage"] = "partial"
    original["usage"]["event_stream"] = {"complete": True, "skipped_records": 0}
    first = account_run(original, tmp_path)
    assert first["usage"]["coverage"] == "complete"
    # A newer stream marker must win over an older saved harness_usage snapshot.
    first["usage"]["event_stream"] = {"complete": False, "skipped_records": 2}
    before = deepcopy(first)
    view = account_run(first, tmp_path)
    assert view["usage"]["input_tokens"] == 9006
    assert view["usage"]["coverage"] == "partial"
    assert view["usage"]["event_stream"]["skipped_records"] == 2
    assert "event records" in " ".join(view["usage"]["accounting_warnings"])
    result = estimate_run(
        view,
        {
            MODEL: {
                "input_per_million": 1.4,
                "output_per_million": 4.4,
                "cache_read_per_million": 0.14,
                "cache_write_per_million": 1.4,
            }
        },
    )
    assert result["cost_usd"] is not None
    assert result["coverage"] == "partial"
    assert result["complete"] is False
    assert result["estimated_usd_max"] is None
    assert first == before
    assert account_run(view, tmp_path) == view
