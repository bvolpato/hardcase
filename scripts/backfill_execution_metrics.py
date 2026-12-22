#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML>=6,<7"]
# ///
"""Backfill native timing/turn counters for terminal Claude runs, without reruns.

Dry-run by default. --apply changes only telemetry.execution_metrics, under a
fresh per-run write lock. Raw events, usage, cost, status, and artifacts are not
rewritten. No model, network, app, or service calls are made.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {"completed", "failed", "timed_out", "cancelled", "canceled", "interrupted"}


def run_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,150}", value):
        raise argparse.ArgumentTypeError("Run ID must be a confined 1-151 character identifier")
    return value


def backfill_run(store, identifier: str, *, apply: bool = False) -> dict:
    from hc.store import EVENT_STREAM_GAP
    from hc.telemetry import claude_execution_metrics

    def eligible(record):
        return record.get("harness") == "claude" and record.get("status") in TERMINAL

    initial = store.run(identifier)
    summary = {"run_id": identifier, "status": initial.get("status")}
    if not eligible(initial):
        return {**summary, "action": "skipped", "reason": "not_terminal_claude"}
    metrics = None
    complete = True
    # Store's iterator snapshots file length and bounds each record. No full log
    # or transcript is materialized, and nested result counters are ignored.
    for event in store.iter_events(identifier):
        if event.get("type") == EVENT_STREAM_GAP:
            complete = False
        observed = claude_execution_metrics(event)
        if observed is not None:
            metrics = observed
    if not complete:
        return {**summary, "action": "skipped", "reason": "incomplete_event_stream"}
    if metrics is None:
        return {**summary, "action": "skipped", "reason": "no_native_top_level_result"}

    def merged(current):
        telemetry = current.get("telemetry")
        if telemetry is None:
            telemetry = {}
        if not isinstance(telemetry, dict):
            raise ValueError("Existing telemetry is not a mapping; refusing to replace it")
        if telemetry.get("execution_metrics") == metrics:
            return None
        return {**current, "telemetry": {**telemetry, "execution_metrics": metrics}}

    if not apply:
        action = "would_update" if merged(initial) is not None else "unchanged"
        return {**summary, "action": action, "execution_metrics": metrics}
    with store.lock, store._run_write_lock(identifier):
        current = store.run(identifier)
        if not eligible(current) or current.get("model") != initial.get("model"):
            return {
                **summary,
                "status": current.get("status"),
                "action": "skipped",
                "reason": "run_changed_during_scan",
            }
        summary["status"] = current.get("status")
        updated = merged(current)
        if updated is None:
            return {**summary, "action": "unchanged", "execution_metrics": metrics}
        store._persist_run(updated)
        if store.run(identifier) != updated:
            raise RuntimeError("Execution metrics write did not match read-back")
    return {**summary, "action": "updated", "execution_metrics": metrics}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-id", action="append", type=run_id, help="Limit to this run (repeatable)"
    )
    parser.add_argument(
        "--apply", action="store_true", help="Persist only native execution metrics"
    )
    args = parser.parse_args()
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from hc.store import Store

    store = Store(ROOT)
    if args.run_id:
        identifiers = list(dict.fromkeys(args.run_id))
    elif store.runs_dir.is_dir():
        identifiers = sorted(
            path.name
            for path in store.runs_dir.iterdir()
            if path.is_dir() and (path / "run.json").is_file()
        )
    else:
        identifiers = []
    counts = collections.Counter()
    for identifier in identifiers:
        result = backfill_run(store, identifier, apply=args.apply)
        counts[result["action"]] += 1
        print(json.dumps(result, allow_nan=False), flush=True)
    print(json.dumps({"apply": args.apply, "outcomes": dict(sorted(counts.items()))}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
