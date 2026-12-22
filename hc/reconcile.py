"""Reconcile a store's runs with current content checks, their files, and campaign coverage.

Nothing here runs a model or an app. A dry run only reads. Applying rewrites the content checks of
finished runs under each run's write lock, keeps imported QA checks, and records what it replaced.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import psutil

from .artifacts import VALIDATOR_VERSION, validate_artifacts
from .portable import archive_file, is_restricted, policy_reason, read_bundle_runs, reference_paths
from .schema import ACTIVE_STATUSES, TERMINAL_STATUSES, utc_now_z

OUTCOMES = (
    "passed",
    "unverified",
    "invalid",
    "missing_output",
    "refused",
    "infrastructure",
    "cancelled",
    "failed",
    "timed_out",
    "active",
    "not_run",
)
# Outcomes that say nothing about the model, so another attempt is fair.
RETRYABLE = {"not_run", "infrastructure", "cancelled", "refused"}
RETRY_REASONS = {
    "infrastructure": "Reconciliation retry: the previous attempt ended on an infrastructure error.",
    "cancelled": "Reconciliation retry: the previous attempt was cancelled after it started.",
    "refused": "Reconciliation retry: the previous attempt refused the task and produced no files.",
}
HISTORY_LIMIT = 20
# Hardcase writes these into every workspace, so they are not a deliverable from the model.
HARDCASE_FILES = {"workspace/AGENTS.md", "workspace/CLAUDE.md"}
REFUSAL = re.compile(
    r"(can.t|cannot|won.t|unable to) (build|complete|run|comply|proceed|do that|help with)|"
    r"model constraint|unavailable in this session|not available (as a model override|to select)|"
    r"made no workspace changes|did not (generate|create|modify)",
    re.IGNORECASE,
)
INFRASTRUCTURE = re.compile(
    r"at capacity|rate limit|\b429\b|upstream_stream_failed|stream incomplete|no space left|"
    r"unexpected server error|overloaded|temporarily unavailable|\b50[234]\b|econnreset|"
    r"etimedout|fsevents|artifact archive failed",
    re.IGNORECASE,
)
# A worker records the process only after it starts, so younger runs are not judged yet.
PROCESS_GRACE_SECONDS = 120


class _ArtifactsChanged(Exception):
    pass


def _manual(check) -> bool:
    """Imported QA checks carry an ID; automated content checks never do."""
    return isinstance(check, dict) and ("id" in check or "imported_at" in check)


def _signature(checks) -> list:
    return [(item.get("name"), item.get("status"), item.get("detail")) for item in checks]


def _started(run: dict) -> bool:
    return run.get("status") != "cancelled" or bool(run.get("started_at"))


def _validation(run: dict) -> dict:
    value = run.get("validation")
    return value if isinstance(value, dict) else {}


def revalidate(store, run: dict, *, apply: bool = False) -> dict | None:
    """Recheck a finished run's archived files; return what changed, or None.

    The change carries the merged validation under ``validation`` so a dry run can report the
    coverage that applying would produce.
    """
    # A restart interrupts a run before its files are captured, so there is nothing to judge.
    if run.get("status") not in TERMINAL_STATUSES - {"interrupted"} or not _started(run):
        return None
    snapshot = run.get("case_snapshot")
    case = snapshot if isinstance(snapshot, dict) else store.case(run["case_id"])
    previous = _validation(run)
    automated = [item for item in previous.get("checks") or [] if not _manual(item)]
    result = validate_artifacts(store.run_dir(run["id"]), case, run.get("artifacts") or [])
    if (
        previous.get("validator_version") == result["validator_version"]
        and previous.get("status") == result["status"]
        and _signature(automated) == _signature(result["checks"])
    ):
        return None
    before = {(item.get("name"), item.get("status")) for item in automated}
    manual = [item for item in previous.get("checks") or [] if _manual(item)]
    change = {
        "run_id": run["id"],
        "case_id": run.get("case_id"),
        "profile_id": run.get("profile_id"),
        "from": previous.get("status"),
        "to": result["status"],
        "checks": [
            f"{item['name']}: {item['status']}"
            for item in result["checks"]
            if (item["name"], item["status"]) not in before
        ],
        "applied": False,
        "validation": {**previous, **result, "checks": result["checks"] + manual},
    }
    if not apply:
        return change

    def update(latest: dict) -> None:
        if latest.get("artifacts") != run.get("artifacts"):
            raise _ArtifactsChanged
        current = _validation(latest)
        history = list(latest.get("validation_history") or [])
        history.append(
            {
                "replaced_at": utc_now_z(),
                "source": "reconcile",
                "validator_version": current.get("validator_version"),
                "status": current.get("status"),
                "checks": [item for item in current.get("checks") or [] if not _manual(item)],
            }
        )
        latest["validation_history"] = history[-HISTORY_LIMIT:]
        # Keep QA imported while checking, and keys other writers own, such as browser checks.
        kept = [item for item in current.get("checks") or [] if _manual(item)]
        latest["validation"] = {**current, **result, "checks": result["checks"] + kept}
        change["validation"] = latest["validation"]

    try:
        store.modify_run(run["id"], update)
        change["applied"] = True
    except _ArtifactsChanged:
        change["skipped"] = "Artifacts changed while checking; reconcile again"
    return change


def integrity(store, run: dict) -> list[dict]:
    """Registered artifact and evidence files that no longer match their recorded capture."""
    problems = []
    directory = store.run_dir(run["id"])

    def problem(path, text):
        problems.append({"run_id": run["id"], "path": str(path), "problem": text})

    for group in ("artifacts", "evidence"):
        try:
            references = list(reference_paths(run, group))
        except ValueError as error:
            problem(group, str(error))
            continue
        for relative, entry in references:
            try:
                observed = archive_file(directory, relative)
            except FileNotFoundError:
                problem(relative, "missing")
                continue
            except (OSError, ValueError) as error:
                problem(relative, f"unreadable: {error}")
                continue
            if entry.get("sha256") and entry["sha256"] != observed["sha256"]:
                problem(relative, "bytes differ from the recorded SHA-256")
            elif type(entry.get("size")) is int and entry["size"] != observed["size"]:
                problem(relative, "size differs from the recorded capture")
    return problems


def _worker_alive(store) -> bool:
    """Report whether the process that wrote the store's worker lock still runs its queue.

    The lock owner is either a worker or a UI started without --external-worker. A UI that lost the
    lock runs no queue, so it must not count, and neither must a UI for another store.
    """
    try:
        pid = int((store.data / "worker.lock").read_text(encoding="utf-8").strip())
        command = psutil.Process(pid).cmdline()
    except (OSError, ValueError, psutil.Error):
        return False
    if not any(part.endswith("hardcase.py") for part in command):
        return False
    return "worker" in command or ("serve" in command and "--external-worker" not in command)


def _process_alive(owner) -> bool:
    if not isinstance(owner, dict) or not owner.get("pid") or not owner.get("create_time"):
        return True  # Nothing recorded to compare against.
    try:
        return abs(psutil.Process(owner["pid"]).create_time() - owner["create_time"]) < 0.01
    except (psutil.Error, OSError, TypeError, ValueError):
        return False


def _age_seconds(run: dict) -> float:
    try:
        started = datetime.fromisoformat(str(run.get("started_at")))
    except ValueError:
        return 0.0
    return (datetime.now(UTC) - started).total_seconds()


def stale(store, runs: list[dict], *, worker_alive: bool | None = None) -> list[dict]:
    """Queued or running records that nothing will finish."""
    alive = _worker_alive(store) if worker_alive is None else worker_alive
    findings = []
    for run in runs:
        if run.get("status") not in ACTIVE_STATUSES:
            continue
        if not alive:
            text = "No live worker owns this store, so this run cannot progress"
            if run["status"] == "running":
                text += "; the next worker start marks it interrupted"
        elif (
            run["status"] == "running"
            and _age_seconds(run) > PROCESS_GRACE_SECONDS
            and not _process_alive(run.get("process"))
        ):
            text = "Marked running, but its recorded harness process is gone"
        else:
            continue
        findings.append(
            {
                "run_id": run["id"],
                "case_id": run.get("case_id"),
                "profile_id": run.get("profile_id"),
                "status": run["status"],
                "problem": text,
            }
        )
    return findings


def _refused(store, run: dict) -> bool:
    paths = {item.get("path") for item in run.get("artifacts") or [] if isinstance(item, dict)}
    if paths - HARDCASE_FILES:
        return False
    try:
        with (store.run_dir(run["id"]) / "last-message.txt").open(errors="replace") as handle:
            return bool(REFUSAL.search(handle.read(64 * 1024)))
    except OSError:
        return False


def classify(store, attempts: list[dict]) -> dict:
    """Judge a case and profile by its latest started attempt, or its active one."""
    started = sorted(
        (run for run in attempts if _started(run)),
        key=lambda run: (run.get("created_at") or "", run["id"]),
    )
    cell = {"outcome": "not_run", "run_id": None, "attempts": len(started), "detail": ""}
    if started:
        active = [run for run in started if run["status"] in ACTIVE_STATUSES]
        run = (active or started)[-1]
        status, error = run["status"], (run.get("error") or "").strip()
        validation = _validation(run)
        if status in ACTIVE_STATUSES:
            outcome, detail = "active", status
        elif status == "completed":
            failing = next(
                (
                    item
                    for item in validation.get("checks") or []
                    if not _manual(item) and item.get("status") not in ("passed", "unverified")
                ),
                None,
            )
            detail = f"{failing.get('name')}: {failing.get('detail')}" if failing else ""
            outcome = {"passed": "passed", "unverified": "unverified", "partial": "invalid"}.get(
                validation.get("status"), "missing_output"
            )
            paths = {
                item.get("path") for item in run.get("artifacts") or [] if isinstance(item, dict)
            }
            # Glob cases capture Hardcase's own AGENTS.md and CLAUDE.md, which no check judges, so
            # a run that wrote nothing else could otherwise pass as unverified.
            if not paths - HARDCASE_FILES:
                outcome = "missing_output"
                detail = detail or "Nothing beyond Hardcase's workspace instructions was captured."
            if outcome == "missing_output" and _refused(store, run):
                outcome = "refused"
        elif status == "interrupted" or INFRASTRUCTURE.search(error):
            outcome, detail = "infrastructure", error
        elif status in ("cancelled", "timed_out"):
            outcome, detail = status, error
        else:
            outcome, detail = "failed", error
        cell.update(outcome=outcome, run_id=run["id"], detail=detail[:300])
    cell["retryable"] = cell["outcome"] in RETRYABLE
    return cell


def _restricted_case(store, case_id: str) -> bool:
    try:
        case = store.case(case_id)
    except (OSError, ValueError, KeyError):
        case = {}
    return is_restricted({**case, "id": case_id})


def coverage(store, runs: list[dict], *, profiles: list[str], cases: list[str]) -> dict:
    grouped: dict[tuple, list[dict]] = {}
    for run in runs:
        grouped.setdefault((run.get("profile_id"), run.get("case_id")), []).append(run)
    restricted = {case for case in cases if _restricted_case(store, case)}
    cells = []
    for profile in profiles:
        for case in cases:
            cell = {"profile_id": profile, "case_id": case}
            cell.update(classify(store, grouped.get((profile, case), [])))
            if cell["outcome"] in ("passed", "unverified", "invalid"):
                run = next(item for item in grouped[profile, case] if item["id"] == cell["run_id"])
                # A result people compare needs a picture of it: a browser, terminal, or image capture.
                cell["screenshot"] = any(
                    isinstance(item, dict) and item.get("kind") == "image"
                    for item in run.get("evidence") or []
                )
            # Production data leaves the machine through the model's provider, so a person
            # approves that route; reconciliation never queues these cases by itself.
            if case in restricted:
                cell.update(restricted=True, retryable=False)
            cells.append(cell)
    totals = {
        profile: dict(Counter(cell["outcome"] for cell in cells if cell["profile_id"] == profile))
        for profile in profiles
    }
    return {"profiles": profiles, "cases": cases, "cells": cells, "totals": totals}


def export_drift(store, runs: list[dict], bundle: Path) -> dict:
    """Compare finished local runs with a published bundle."""
    try:
        published = read_bundle_runs(bundle)
    except (OSError, ValueError) as error:
        return {"bundle": str(bundle), "error": str(error)}
    unexported, outdated = [], []
    for run in runs:
        if run.get("status") not in TERMINAL_STATUSES or not _started(run):
            continue
        record = published.get(run["id"])
        if record is None:
            if policy_reason(store, run) is None:
                unexported.append(run["id"])
            continue
        # Captures only add evidence, so a count shows screenshots taken after publication.
        local = [run.get("status"), _validation(run).get("status"), len(run.get("evidence") or [])]
        shared = [
            record.get("status"),
            _validation(record).get("status"),
            len(record.get("evidence") or []),
        ]
        if local != shared:
            outdated.append({"run_id": run["id"], "published": shared, "local": local})
    return {
        "bundle": str(bundle),
        "published": len(published),
        "unexported": unexported,
        "outdated": outdated,
        "bundle_only": sorted(set(published) - {run["id"] for run in runs}),
    }


def reconcile_store(
    store,
    *,
    profiles: list[str] | None = None,
    cases: list[str] | None = None,
    suite: str = "all",
    exclude_cases: list[str] | None = None,
    apply: bool = False,
    bundle: Path | None = None,
    worker_alive: bool | None = None,
) -> dict:
    runs = store.runs()
    changes, errors, current = [], [], []
    for run in runs:
        try:
            change = revalidate(store, run, apply=apply)
        except (OSError, ValueError, KeyError) as error:
            errors.append({"run_id": run["id"], "error": f"{type(error).__name__}: {error}"})
            change = None
        if change:
            changes.append(change)
            run = {**run, "validation": change.pop("validation")}
        current.append(run)
    used = {run.get("profile_id") for run in runs}
    selected_profiles = profiles or [item["id"] for item in store.profiles() if item["id"] in used]
    excluded = set(exclude_cases or ())
    selected_cases = cases or store.suites().get(suite) or [item["id"] for item in store.cases()]
    return {
        "generated_at": utc_now_z(),
        "validator_version": VALIDATOR_VERSION,
        "applied": apply,
        "runs": {
            "total": len(runs),
            "active": sum(run["status"] in ACTIVE_STATUSES for run in runs),
        },
        "validation": {
            "status_changes": [item for item in changes if item["from"] != item["to"]],
            "refreshed": sum(item["from"] == item["to"] for item in changes),
            "errors": errors,
        },
        "integrity": [
            item
            for run in runs
            if run.get("status") in TERMINAL_STATUSES
            for item in integrity(store, run)
        ],
        "stale": stale(store, runs, worker_alive=worker_alive),
        "coverage": coverage(
            store,
            current,
            profiles=selected_profiles,
            cases=[case for case in selected_cases if case not in excluded],
        ),
        "excluded_cases": sorted(excluded),
        "export": export_drift(store, current, bundle) if bundle is not None else None,
    }


def retry_plan(report: dict, *, max_attempts: int = 3) -> list[dict]:
    """Submissions for retryable gaps that still have attempts left."""
    plan = []
    for cell in report["coverage"]["cells"]:
        if not cell["retryable"] or cell["attempts"] >= max_attempts:
            continue
        submission = {"case_ids": [cell["case_id"]], "profile_ids": [cell["profile_id"]]}
        if cell["run_id"]:
            reason = RETRY_REASONS[cell["outcome"]]
            if cell["detail"]:
                reason += f" Last error: {cell['detail'][:300]}"
            submission.update(retry_of=cell["run_id"], retry_reason=reason)
        plan.append(submission)
    return plan


def format_report(report: dict) -> str:
    lines = []
    validation = report["validation"]
    changes = validation["status_changes"]
    verb = "Updated" if report["applied"] else "Would update"
    lines.append(
        f"Reconciled {report['runs']['total']} runs with content checks "
        f"v{report['validator_version']}."
    )
    lines.append(
        f"{verb} {len(changes) + validation['refreshed']} validation records: "
        f"{len(changes)} status changes and {validation['refreshed']} refreshed check lists."
    )
    for item in changes:
        lines.append(
            f"  {item['case_id']:<26} {item['profile_id']:<34} {item['run_id']}  "
            f"{item['from']} -> {item['to']}"
        )
    for item in validation["errors"]:
        lines.append(f"  could not check {item['run_id']}: {item['error']}")
    lines.append(f"Integrity problems: {len(report['integrity'])}")
    for item in report["integrity"]:
        lines.append(f"  {item['run_id']}  {item['path']}: {item['problem']}")
    lines.append(f"Stale active runs: {len(report['stale'])}")
    for item in report["stale"]:
        lines.append(f"  {item['run_id']}  {item['case_id']}  {item['problem']}")
    table = report["coverage"]
    columns = [name for name in OUTCOMES if any(t.get(name) for t in table["totals"].values())]
    lines.append(f"Coverage across {len(table['cases'])} cases:")
    lines.append("  " + f"{'profile':<34}" + "".join(f"{name:>16}" for name in columns))
    for profile in table["profiles"]:
        totals = table["totals"][profile]
        lines.append("  " + f"{profile:<34}" + "".join(f"{totals.get(n, 0):>16}" for n in columns))
    gaps = [cell for cell in table["cells"] if cell["outcome"] not in ("passed", "unverified")]
    lines.append(f"Gaps: {len(gaps)}")
    for cell in gaps:
        if cell.get("restricted") and cell["outcome"] in RETRYABLE:
            action = "by hand"
        else:
            action = "retryable" if cell["retryable"] else "kept"
        lines.append(
            f"  {cell['profile_id']:<34} {cell['case_id']:<26} {cell['outcome']:<15} {action:<10} "
            f"{cell['run_id'] or '-'}  {cell['detail'][:120]}"
        )
    shots = [cell for cell in table["cells"] if cell.get("screenshot") is False]
    lines.append(f"Results without a screenshot: {len(shots)}")
    for cell in shots:
        lines.append(f"  {cell['profile_id']:<34} {cell['case_id']:<26} {cell['run_id']}")
    if report["excluded_cases"]:
        lines.append("Excluded cases: " + ", ".join(report["excluded_cases"]))
    export = report.get("export")
    if export and "error" in export:
        lines.append(
            f"Published results at {export['bundle']} could not be read: {export['error']}"
        )
    elif export:
        lines.append(
            f"Published results at {export['bundle']}: {export['published']} runs, "
            f"{len(export['unexported'])} eligible local runs not published, "
            f"{len(export['outdated'])} published runs with a different local outcome."
        )
    if "retries" in report:
        lines.append(f"Queued retries: {', '.join(report['retries']) or 'none'}")
    return "\n".join(lines)
