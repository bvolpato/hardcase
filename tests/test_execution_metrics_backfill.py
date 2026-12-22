import copy
import json
import sys

import pytest

from hc.store import Store
from hc.telemetry import claude_execution_metrics
from scripts import backfill_execution_metrics as backfill

EVENT = {
    "type": "result",
    "subtype": "success",
    "duration_ms": 9595285,
    "duration_api_ms": 7469640,
    "num_turns": 493,
}


def record(store, identifier="claude-done", **fields):
    run = {
        "id": identifier,
        "harness": "claude",
        "model": "requested",
        "status": "completed",
        "case_revision": "keep-revision",
        "usage": {"input_tokens": 123, "cost_usd": 7},
        "telemetry": {"warnings": ["retained warning"], "other": {"keep": True}},
        "validation": {"checks": [{"name": "existing QA", "status": "passed"}]},
        **fields,
    }
    store.save_run(run)
    (store.run_dir(identifier) / "events.jsonl").write_text(json.dumps(EVENT) + "\n")
    return run


def test_backfill_dry_run_then_apply_changes_only_metrics_and_is_idempotent(tmp_path):
    store = Store(tmp_path)
    before = record(store)
    path = store.run_dir(before["id"])
    raw = (path / "events.jsonl").read_bytes()
    original = (path / "run.json").read_bytes()
    assert backfill.backfill_run(store, before["id"])["action"] == "would_update"
    assert (path / "run.json").read_bytes() == original
    assert backfill.backfill_run(store, before["id"], apply=True)["action"] == "updated"
    expected = copy.deepcopy(before)
    expected["telemetry"]["execution_metrics"] = claude_execution_metrics(EVENT)
    assert store.run(before["id"]) == expected
    after = (path / "run.json").read_bytes()
    assert backfill.backfill_run(store, before["id"], apply=True)["action"] == "unchanged"
    assert (path / "run.json").read_bytes() == after
    assert (path / "events.jsonl").read_bytes() == raw


@pytest.mark.parametrize(
    "fields", [{"status": "running"}, {"status": "queued"}, {"harness": "codex"}]
)
def test_backfill_does_not_read_events_for_nonterminal_or_non_claude_runs(
    tmp_path, monkeypatch, fields
):
    store = Store(tmp_path)
    before = record(store, **fields)
    monkeypatch.setattr(store, "iter_events", lambda _: pytest.fail("Events must not be scanned"))
    assert backfill.backfill_run(store, before["id"], apply=True)["reason"] == "not_terminal_claude"
    assert store.run(before["id"]) == before


@pytest.mark.parametrize("change_status", [False, True])
def test_backfill_rereads_fresh_metadata_and_status_under_write_lock(
    tmp_path, monkeypatch, change_status
):
    store = Store(tmp_path)
    before = record(store)
    original = store.iter_events

    def scan(identifier):
        yield from original(identifier)
        store.update_run(
            identifier,
            status="running" if change_status else "failed",
            telemetry={**before["telemetry"], "concurrent_manual_qa": "preserve"},
        )

    monkeypatch.setattr(store, "iter_events", scan)
    result = backfill.backfill_run(store, before["id"], apply=True)
    current = store.run(before["id"])
    assert current["telemetry"]["concurrent_manual_qa"] == "preserve"
    assert result["status"] == current["status"]
    if change_status:
        assert result["reason"] == "run_changed_during_scan"
        assert "execution_metrics" not in current["telemetry"]
    else:
        assert result["action"] == "updated"
        assert current["status"] == "failed"
        assert current["telemetry"]["execution_metrics"] == claude_execution_metrics(EVENT)


@pytest.mark.parametrize("mode", ["nested", "gap"])
def test_backfill_does_not_guess_metrics_from_nested_or_incomplete_streams(tmp_path, mode):
    store = Store(tmp_path)
    before = record(store)
    path = store.run_dir(before["id"]) / "events.jsonl"
    content = (
        json.dumps({**EVENT, "parent_tool_use_id": "child"})
        if mode == "nested"
        else json.dumps(EVENT) + '\n{"incomplete":'
    )
    path.write_text(content)
    assert backfill.backfill_run(store, before["id"], apply=True)["action"] == "skipped"
    assert store.run(before["id"]) == before


def test_backfill_cli_run_id_scopes_application_and_defaults_to_dry_run(tmp_path, monkeypatch):
    store = Store(tmp_path)
    selected = record(store, "selected")
    other = record(store, "other")
    monkeypatch.setattr(backfill, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["backfill_execution_metrics.py", "--run-id", "selected"])
    assert backfill.main() == 0
    assert store.run("selected") == selected
    monkeypatch.setattr(
        sys, "argv", ["backfill_execution_metrics.py", "--run-id", "selected", "--apply"]
    )
    assert backfill.main() == 0
    assert store.run("selected")["telemetry"]["execution_metrics"] == claude_execution_metrics(
        EVENT
    )
    assert store.run("other") == other
