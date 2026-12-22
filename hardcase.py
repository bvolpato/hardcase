#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["fastapi>=0.115,<1", "uvicorn>=0.30,<1", "PyYAML>=6,<7", "psutil>=6,<8", "playwright>=1.50,<2", "httpx>=0.27,<1", "pyte>=0.8,<1", "genai-prices>=0.1.4,<1"]
# ///
"""Hardcase local catalog, runner, and evidence archive."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from hc.schema import ACTIVE_STATUSES
from scripts import watch_campaign

ROOT = Path(__file__).resolve().parent
DEFAULT_URL = "http://127.0.0.1:8420"


def request(base: str, path: str, payload=None, *, timeout: float = 60):
    headers = {}
    data = None
    if payload is not None:
        session = request(base, "/api/session")
        headers = {
            "Content-Type": "application/json",
            "X-Hardcase-Token": session["token"],
            "Origin": base,
        }
        data = json.dumps(payload).encode()
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def sanitized_export(store, bundle: Path, run_ids) -> tuple[dict, dict]:
    """Export, redact, reseal, and rescan a private bundle; raise before anything is published."""
    from hc.portable import export_results, reseal_results
    from hc.redaction import SecretScanError, known_secrets, redact_tree, scan_tree

    export_results(store, bundle, run_ids=run_ids)
    # This shell's own credential values are removed wherever they appear, whatever their shape.
    known = known_secrets()
    try:
        redactions = redact_tree(bundle, known=known)
        if not redactions.get("clean"):
            print(json.dumps(redactions, indent=2))
            raise ValueError("Secret sanitation blocked this export; no bundle was published")
        if redactions.get("omitted"):
            path = bundle / "manifest.json"
            draft = json.loads(path.read_text(encoding="utf-8"))
            for item in redactions["omitted"]:
                parts = item["path"].split("/")
                draft["exclusions"].append(
                    {"run_id": parts[3], "path": "/".join(parts[4:]), "reason": item["reason"]}
                )
            path.write_text(json.dumps(draft, indent=2) + "\n", encoding="utf-8")
        (bundle / "redactions.json").write_text(
            json.dumps(redactions, indent=2) + "\n", encoding="utf-8"
        )
        manifest = reseal_results(bundle)
        final_scan = scan_tree(bundle, known=known)
    except SecretScanError as error:
        print(json.dumps(error.report, indent=2))
        raise ValueError("Secret scanning failed; no bundle was published") from None
    if not final_scan.get("clean"):
        print(json.dumps(final_scan, indent=2))
        raise ValueError("Final secret scan blocked this export; no bundle was published")
    return manifest, redactions


def _print(result) -> None:
    print(json.dumps(result, indent=2))


def _export(args, store) -> int:
    """`export-results` writes a new bundle; `append-results` adds unpublished runs to results/."""
    from hc.portable import merge_results, pack_results

    appending = args.command == "append-results"
    if appending:
        from hc.reconcile import export_drift

        destination = (args.results or store.root / "results").resolve()
        drift = export_drift(store, store.runs(), destination)
        if "error" in drift:
            raise ValueError(f"Published results could not be read: {drift['error']}")
        outdated = [item["run_id"] for item in drift["outdated"]] if args.refresh else []
        run_ids = args.run_ids or drift["unexported"] + outdated
        if not run_ids:
            _print({"results": str(destination), "added_runs": []})
            return 0
    else:
        if args.destination.is_symlink() or args.destination.exists():
            raise ValueError("Export destination already exists; choose a new directory")
        destination = args.destination.resolve()
        if destination.is_relative_to(store.runs_dir.resolve()):
            raise ValueError("Export destination must be outside the original run archive")
        run_ids = args.run_ids
    merge = None
    # Sanitize a private copy before placing the bundle at its destination.
    with tempfile.TemporaryDirectory(prefix="hardcase-private-export-") as private:
        bundle = Path(private) / "results"
        manifest, redactions = sanitized_export(store, bundle, run_ids)
        if appending:
            pack_results(store, bundle, Path(private) / "packed")
            merge = merge_results(
                store, destination, Path(private) / "packed", replace=args.refresh
            )
        elif args.tree:
            shutil.copytree(bundle, destination, symlinks=True)
        else:
            pack_results(store, bundle, destination)
    _print(
        {
            "destination": str(destination),
            "runs": len(manifest["runs"]),
            "files": len(manifest["files"]),
            "exclusions": manifest.get("exclusions", []),
            "redacted_files": len(redactions.get("redactions", [])),
            "secret_scan_clean": True,
            **({"merge": merge} if merge else {}),
        }
    )
    return 0


def _pack(args, store) -> int:
    from hc.portable import pack_results_in_place

    _print(pack_results_in_place(store, args.source or store.root / "results"))
    return 0


def _scan(args, store) -> int:
    from hc.portable import ARCHIVE_VERSION, iter_run_trees
    from hc.redaction import SecretScanError, known_secrets, scan_tree

    source = (args.source or store.root / "results").resolve()
    known = known_secrets()
    try:
        if json.loads((source / "manifest.json").read_text()).get("version") == ARCHIVE_VERSION:
            # One run at a time: scanning a whole bundle in one pass ran out of memory.
            report = {"clean": True, "findings": [], "files_scanned": 0, "runs_scanned": 0}
            for _, tree in iter_run_trees(source):
                part = scan_tree(tree, known=known)
                report["clean"] = report["clean"] and part["clean"]
                report["findings"].extend(part["findings"])
                report["files_scanned"] += part["files_scanned"]
                report["runs_scanned"] += 1
        else:
            report = scan_tree(source, known=known)
    except SecretScanError as error:
        report = error.report
    _print(report)
    return 0 if report["clean"] else 1


def _unpack(args, store) -> int:
    from hc.portable import unpack_results

    _print(unpack_results(store, args.source, args.destination))
    return 0


def _hydrate(args, store) -> int:
    from hc.portable import hydrate_results

    _print(hydrate_results(store, args.source or store.root / "results"))
    return 0


def _organize(args, store) -> int:
    from hc.portable import organize_results

    _print(organize_results(store, args.source or store.root / "results", dry_run=args.dry_run))
    return 0


def _prune(args, store) -> int:
    from hc.cleanup import prune_runs

    _print(prune_runs(store, args.run_ids, dry_run=args.dry_run))
    return 0


def _maintain(args, store) -> int:
    from hc.maintenance import maintain

    _print(maintain(store, dry_run=args.dry_run, results=args.results))
    return 0


def _prepare(args, store) -> int:
    from hc.dependencies import DependencyError, run_dependency_script

    logs = store.data / "dependencies"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    results, scripts, failed = [], set(), False
    for case_id in args.cases or store.suites().get(args.suite, []):
        case = store.case(case_id)
        script = case.get("dependency_script")
        if not script or script in scripts:
            continue
        scripts.add(script)
        log = logs / f"{case_id}-{stamp}.log"
        try:
            record = run_dependency_script(store.root, case, log, lock_dir=store.data / "locks")
            results.append({"case_id": case_id, "status": "ready", **record, "log": str(log)})
        except (DependencyError, ValueError) as error:
            failed = True
            results.append(
                {"case_id": case_id, "status": "failed", "error": str(error), "log": str(log)}
            )
    _print({"prepared": results})
    return 1 if failed else 0


def _serve(args, store) -> int:
    from hc.browser import ensure_browser
    from hc.server import serve

    ensure_browser(store.data)
    serve(store, args.port, args.artifact_port, args.workers, args.external_worker)
    return 0


def _worker(args, store) -> int:
    from hc.browser import ensure_browser
    from hc.service_worker import run_worker

    ensure_browser(store.data)
    run_worker(store, args.workers)
    return 0


def _browser(args, store) -> int:
    from hc.browser import run_browser

    run_browser(store.data, args.port)
    return 0


def _doctor(args, store) -> int:
    from hc.harnesses import describe_harnesses

    _print(
        {
            "root": str(store.root),
            "data_dir": str(store.data),
            "cases_dirs": [str(path) for path in store.cases_dirs()],
            "cases": len(store.cases()),
            "profiles": store.profiles(),
            "suites": store.suites(),
            "harnesses": describe_harnesses(),
        }
    )
    return 0


def _status_line(row: dict) -> str:
    cost = row.get("usage", {}).get("cost_usd")
    estimate = row.get("estimate") or {}
    amount = estimate.get("cost_usd")
    cache_hit = estimate.get("cache_hit_pct")
    lower = estimate.get("estimated_usd_min")
    upper = estimate.get("estimated_usd_max")
    if amount is not None:
        estimates = f"est ${amount:.4f}"
    elif lower is not None and upper is not None:
        estimates = f"est ${lower:.4f} to ${upper:.4f} (cache duration unknown)"
    else:
        estimates = "estimate unknown"
    if estimate.get("coverage") == "partial" and amount is not None:
        estimates += " (partial)"
    if cache_hit is not None:
        estimates += f" | cache {cache_hit:.1f}%"
    reported = f"reported ${cost:.4f}" if cost is not None else "reported cost unknown"
    return (
        f"{row['id']}  {row['status']:12}  {row['case_id']:15}  {row['model']:25}  {reported}\n"
        f"  {estimates}"
    )


def _status(args, store) -> int:
    runs = request(args.url, "/api/runs")
    if args.json:
        _print(runs)
    else:
        for row in runs:
            print(_status_line(row))
    return 0


# Server routes of the commands that act on one run, and how long each may take.
# Starting or capturing a cleaned run can reinstall its dependencies first.
RUN_ACTIONS = {
    "capture": ("capture", 900),
    "start-app": ("app/start", 900),
    "stop-app": ("app/stop", 60),
    "cancel": ("cancel", 60),
    "reconcile": ("reconcile", 60),
}
# Each action prints only the fields its caller needs; the others print the whole record.
RUN_ACTION_FIELDS = {
    "capture": ("id", "status", "evidence", "validation"),
    "reconcile": ("id", "status", "usage", "estimate"),
}


def _run_action(args, store) -> int:
    path, timeout = RUN_ACTIONS[args.command]
    payload = {}
    if args.command == "capture" and args.video_seconds is not None:
        payload["video_seconds"] = args.video_seconds
    result = request(args.url, f"/api/runs/{args.run_id}/{path}", payload, timeout=timeout)
    fields = RUN_ACTION_FIELDS.get(args.command)
    _print({key: result.get(key) for key in fields} if fields else result)
    return 0


def _reconcile(args, store) -> int:
    if args.run_id is not None:
        return _run_action(args, store)
    from hc.reconcile import format_report, reconcile_store, retry_plan

    bundle = args.results if args.results is not None else store.root / "results"
    report = reconcile_store(
        store,
        profiles=args.profiles,
        cases=args.cases,
        suite=args.suite,
        exclude_cases=args.exclude_cases,
        apply=args.apply,
        bundle=bundle if bundle.exists() else None,
    )
    if args.retry:
        report["retries"] = [
            row["id"]
            for submission in retry_plan(report, max_attempts=args.max_attempts)
            for row in request(args.url, "/api/runs", submission)["runs"]
        ]
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    # Changed or missing archived bytes need a person; coverage gaps are ordinary campaign state.
    return 1 if report["integrity"] else 0


def _run(args, store) -> int:
    if args.defer_case and not args.capture:
        args.parser.error("--defer-case requires --capture")
    capture_client = watch_campaign.Client(args.url) if args.capture else None

    payload = {"case_ids": args.cases or store.suites().get(args.suite, [])}
    for field in ("timeout_seconds", "retry_of", "retry_reason"):
        if getattr(args, field) is not None:
            payload[field] = getattr(args, field)
    if args.tags:
        payload["tags"] = args.tags
    if args.exclude_tags:
        payload["exclude_tags"] = args.exclude_tags
    if args.profiles:
        payload["profile_ids"] = args.profiles
    elif args.harness and args.model:
        payload.update(harness=args.harness, model=args.model, effort=args.effort)
    else:
        args.parser.error("run requires --profile or both --harness and --model")
    result = request(args.url, "/api/runs", payload)
    ids = [row["id"] for row in result["runs"]]
    print(json.dumps({"run_ids": ids, "url": args.url + "/#/runs"}), flush=True)
    if capture_client is not None:
        watcher = watch_campaign.Watcher(
            capture_client,
            interval=5,
            start_apps=False,
            run_ids=ids,
            defer_cases={"03-dictate", "15-language-model-lab", *args.defer_case},
        )
        watch_status = watcher.run()
        if watch_status:
            return watch_status
        capture_failures = {"capture_failed", "mutation_response_unavailable"}
        return int(
            any(watcher.states.get(run_id) != "completed" for run_id in ids)
            or any(outcome in capture_failures for outcome in watcher.outcomes.values())
        )
    if not args.wait:
        return 0
    previous = None
    while True:
        runs = [request(args.url, "/api/runs/" + run_id) for run_id in ids]
        statuses = {row["id"]: row["status"] for row in runs}
        if statuses != previous:
            print(json.dumps(statuses), flush=True)
            previous = statuses
        if all(row["status"] not in ACTIVE_STATUSES for row in runs):
            return 0 if all(row["status"] == "completed" for row in runs) else 1
        time.sleep(5)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="Runtime state directory (default: HARDCASE_DATA_DIR or ~/.hardcase)",
    )
    parser.add_argument(
        "--cases-dir",
        action="append",
        dest="cases_dirs",
        type=Path,
        help="Extra drop-in prompt directory (repeatable; also reads HARDCASE_CASES_DIR and DATA_DIR/cases)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, handler, help: str) -> argparse.ArgumentParser:
        subparser = sub.add_parser(name, help=help)
        subparser.set_defaults(handler=handler, parser=subparser)
        return subparser

    serve = command("serve", _serve, "Start the local UI, runner and read-only artifact server")
    serve.add_argument("--port", type=int, default=8420)
    serve.add_argument("--artifact-port", type=int, default=8421)
    serve.add_argument("--workers", type=int, default=4)
    serve.add_argument(
        "--external-worker",
        action="store_true",
        help="Use a separately managed durable worker process",
    )
    worker = command("worker", _worker, "Run the durable queue independently of the web UI")
    worker.add_argument("--workers", type=int, default=4)
    browser = command(
        "browser", _browser, "Run the headless Chrome that agents and captures attach to"
    )
    browser.add_argument("--port", type=int, default=9334)
    command(
        "doctor",
        _doctor,
        "Inspect harness availability and catalog validity without calling models",
    )
    export = command(
        "export-results", _export, "Export finished non-internal runs with credential redaction"
    )
    export.add_argument("destination", type=Path)
    export.add_argument("--run-id", action="append", dest="run_ids")
    export.add_argument(
        "--tree", action="store_true", help="Write a reviewable tree instead of one zip per run"
    )
    append = command(
        "append-results",
        _export,
        "Export finished runs that are not published yet and add their zips to results/",
    )
    append.add_argument("--run-id", action="append", dest="run_ids")
    append.add_argument(
        "--results", type=Path, help="Packed bundle to extend (default: ROOT/results)"
    )
    append.add_argument(
        "--refresh",
        action="store_true",
        help="Also replace published runs whose local status or content checks changed",
    )
    hydrate = command(
        "hydrate-results",
        _hydrate,
        "Verify and restore a published result bundle without running models",
    )
    hydrate.add_argument("source", type=Path, nargs="?")
    organize = command(
        "organize-results",
        _organize,
        "Group an existing result bundle by case and model, with a backup",
    )
    organize.add_argument("source", type=Path, nargs="?")
    organize.add_argument(
        "--dry-run", action="store_true", help="Validate and show moves without writing"
    )
    pack = command(
        "pack-results",
        _pack,
        "Convert a tree bundle into one zip per run for Git LFS, keeping a backup",
    )
    pack.add_argument("source", type=Path, nargs="?")
    unpack = command(
        "unpack-results", _unpack, "Verify a packed bundle and write a reviewable tree copy"
    )
    unpack.add_argument("source", type=Path)
    unpack.add_argument("destination", type=Path)
    scan = command(
        "scan-results",
        _scan,
        "Scan a published bundle for secrets, including this shell's own credential values",
    )
    scan.add_argument("source", type=Path, nargs="?")
    prune = command(
        "prune-runs",
        _prune,
        "Remove scratch files, caches, and dependency installs from finished runs",
    )
    prune.add_argument("--run-id", action="append", dest="run_ids")
    prune.add_argument(
        "--dry-run", action="store_true", help="Report reclaimable space without deleting"
    )
    maintenance = command(
        "maintain", _maintain, "Trim the published cache and verified duplicate publication backups"
    )
    maintenance.add_argument("--dry-run", action="store_true")
    maintenance.add_argument(
        "--results", type=Path, help="Published bundle (default: ROOT/results)"
    )
    prepare = command(
        "prepare", _prepare, "Run case dependency scripts on this machine without calling models"
    )
    prepare.add_argument("--case", action="append", dest="cases")
    prepare.add_argument("--suite", default="all")
    run = command("run", _run, "Queue an exact model profile or custom selection")
    run.add_argument("--url", default=DEFAULT_URL)
    run.add_argument("--profile", action="append", dest="profiles")
    run.add_argument("--case", action="append", dest="cases")
    run.add_argument("--suite", default="all")
    run.add_argument(
        "--tag",
        action="append",
        dest="tags",
        help="Include cases matching any selected tag (repeatable)",
    )
    run.add_argument(
        "--exclude-tag",
        action="append",
        dest="exclude_tags",
        help="Exclude cases with this tag (repeatable)",
    )
    run.add_argument("--harness")
    run.add_argument("--model")
    run.add_argument("--effort", default="xhigh")
    run.add_argument("--wait", action="store_true")
    run.add_argument(
        "--capture",
        action="store_true",
        help="Wait for these runs and collect runtime evidence without starting web apps",
    )
    run.add_argument(
        "--defer-case",
        action="append",
        type=watch_campaign.case_id,
        default=[],
        metavar="CASE_ID",
        help="Skip runtime capture for this case when using --capture (repeatable)",
    )
    run.add_argument(
        "--timeout-seconds", type=int, help="Override the case budget for these runs (60-86400)"
    )
    run.add_argument("--retry-of", help="Record this submission as a retry of RUN_ID")
    run.add_argument("--retry-reason", help="Why the earlier attempt is being retried")
    status = command("status", _status, "List persisted runs")
    status.add_argument("--url", default=DEFAULT_URL)
    status.add_argument("--json", action="store_true")
    for action, help_text in (
        ("capture", "Save real browser or terminal evidence for a finished run"),
        ("start-app", "Start a finished run's generated app"),
        ("stop-app", "Stop only this run's managed app process"),
        ("cancel", "Cancel a queued or running evaluation"),
    ):
        run_action = command(action, _run_action, help_text)
        run_action.add_argument("run_id")
        run_action.add_argument("--url", default=DEFAULT_URL)
        if action == "capture":
            run_action.add_argument(
                "--video-seconds",
                type=float,
                help="Record 1-30 seconds of browser video; 0 forces stills only (default: case settings)",
            )
    reconcile = command(
        "reconcile",
        _reconcile,
        "Recheck finished runs, their files, case coverage, and published results without running a model",
    )
    reconcile.add_argument(
        "run_id",
        nargs="?",
        help="Reparse one finished run's telemetry and recheck its files through the server",
    )
    reconcile.add_argument("--url", default=DEFAULT_URL)
    reconcile.add_argument(
        "--apply", action="store_true", help="Write updated content checks (default: report only)"
    )
    reconcile.add_argument(
        "--retry",
        action="store_true",
        help="Queue retries through --url for unrun, cancelled, refused, or infrastructure-failed cases",
    )
    reconcile.add_argument("--max-attempts", type=int, default=3)
    reconcile.add_argument("--profile", action="append", dest="profiles")
    reconcile.add_argument("--case", action="append", dest="cases")
    reconcile.add_argument("--suite", default="all")
    reconcile.add_argument("--exclude-case", action="append", dest="exclude_cases")
    reconcile.add_argument(
        "--results", type=Path, help="Published bundle to compare (default: ROOT/results)"
    )
    reconcile.add_argument("--json", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    from hc.store import Store, default_cases_dirs, default_data_dir

    data_dir = args.data_dir if args.data_dir is not None else default_data_dir()
    cases_dirs = [*default_cases_dirs(), *(args.cases_dirs or [])]
    return args.handler(args, Store(args.root, data_dir=data_dir, cases_dirs=cases_dirs))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        raise SystemExit(main())
    except (ValueError, OSError, urllib.error.HTTPError) as exc:
        print(f"hardcase: {exc}", file=sys.stderr)
        raise SystemExit(1)
