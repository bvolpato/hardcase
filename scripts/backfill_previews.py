#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Find finished runs without saved images and capture their existing output."""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import PurePosixPath
from urllib.parse import quote

try:
    from scripts.watch_campaign import TERMINAL, APIError, Client, Watcher, emit
except ModuleNotFoundError:
    from watch_campaign import TERMINAL, APIError, Client, Watcher, emit

IMAGE_PATH = re.compile(r"\.(png|jpe?g|webp|gif|avif|svg|bmp|ico)$", re.IGNORECASE)


def has_image(run: dict) -> bool:
    for item in [*(run.get("artifacts") or []), *(run.get("evidence") or [])]:
        mime = str(item.get("mime") or item.get("mime_type") or "").lower()
        if mime and mime != "application/octet-stream":
            if mime.startswith("image/"):
                return True
        elif IMAGE_PATH.search(item.get("path") or item.get("name") or ""):
            return True
    return False


def backfill(client, *, apply=False, start_apps=False, profiles=(), run_ids=()):
    watcher = Watcher(client, interval=1, start_apps=start_apps, profiles=profiles)
    counts = Counter()
    selected_ids = frozenset(run_ids)
    for row in watcher.selected(watcher.listing()):
        if selected_ids and row["id"] not in selected_ids:
            continue
        if row.get("status") not in TERMINAL:
            continue
        run_id = row["id"]
        run = watcher.detail(run_id)
        if run.get("status") not in TERMINAL:
            continue
        presentation = run.get("presentation") or {}
        kind = presentation.get("kind")
        snapshot = run.get("case_snapshot") or {}
        scope = snapshot.get("data_scope")
        internal = scope == "internal" or "internal-data" in (snapshot.get("tags") or [])
        files = [
            PurePosixPath(item["path"])
            for item in run.get("artifacts") or []
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        ]
        built_candidate = (
            kind == "web"
            and scope in {"none", "public"}
            and not internal
            and any(
                path.parent.name == "dist" and path.name.lower() == "index.html" for path in files
            )
        )
        html_candidate = kind not in {"web", "terminal"} and any(
            path.suffix.lower() in {".html", ".htm"} for path in files
        )
        if kind == "page" or html_candidate or built_candidate:
            emit(
                "preview_candidate",
                run_id=run_id,
                case_id=row.get("case_id"),
                kind=kind,
                apply=apply,
            )
            if not apply:
                counts["candidate"] += 1
                continue
            try:
                result = client.post(f"/api/runs/{quote(run_id, safe='')}/preview")
                outcome = result.get("outcome")
                if outcome not in {"captured", "existing", "not_applicable", "unavailable"}:
                    outcome = "capture_failed"
                counts["capture_failed" if outcome == "unavailable" else outcome] += 1
                checks = (result.get("run", {}).get("validation") or {}).get("browser_checks") or []
                emit(
                    "preview_result",
                    run_id=run_id,
                    outcome=outcome,
                    check=checks[-1] if checks else None,
                )
            except APIError as error:
                counts["api_error"] += 1
                emit("preview_api_error", run_id=run_id, error=str(error), automatic_replay=False)
                continue
            if not built_candidate or outcome != "not_applicable":
                continue
        if internal:
            counts["internal_review"] += 1
            emit("preview_skipped", run_id=run_id, reason="Internal-data app needs launch review")
            continue
        if has_image(run):
            continue
        if not presentation.get("can_capture") and not (
            kind == "web" and presentation.get("can_start")
        ):
            counts["unavailable"] += 1
            emit("preview_skipped", run_id=run_id, reason=presentation.get("reason"))
            continue
        if kind == "web" and not presentation.get("can_capture") and not start_apps:
            counts["needs_app_start"] += 1
            emit(
                "preview_skipped", run_id=run_id, reason="Use --start-apps to launch this saved app"
            )
            continue
        emit("preview_candidate", run_id=run_id, case_id=row.get("case_id"), kind=kind, apply=apply)
        if not apply:
            counts["candidate"] += 1
            continue
        try:
            if kind == "web" and presentation.get("can_start") and start_apps:
                watcher.cleanup.add(run_id)
                app = client.post(f"/api/runs/{quote(run_id, safe='')}/app/start")
                if app.get("status") != "running":
                    counts["start_failed"] += 1
                    emit("preview_start_failed", run_id=run_id, error=app.get("error"))
                    continue
            result = client.post(
                f"/api/runs/{quote(run_id, safe='')}/capture", body={"video_seconds": 0}
            )
            captured = has_image(result)
            counts["captured" if captured else "capture_failed"] += 1
            checks = (result.get("validation") or {}).get("browser_checks") or []
            emit(
                "preview_result",
                run_id=run_id,
                has_image=captured,
                check=checks[-1] if checks else None,
            )
        except APIError as error:
            counts["api_error"] += 1
            emit("preview_api_error", run_id=run_id, error=str(error), automatic_replay=False)
        finally:
            watcher.stop_owned_apps()
    emit("preview_complete", apply=apply, outcomes=dict(counts))
    return int(any(counts[key] for key in ("start_failed", "capture_failed", "api_error")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8420")
    parser.add_argument("--profile", action="append", default=[])
    parser.add_argument("--run-id", action="append", default=[])
    parser.add_argument(
        "--apply", action="store_true", help="Capture screenshots; otherwise list candidates"
    )
    parser.add_argument(
        "--start-apps", action="store_true", help="Start saved web apps and stop them after capture"
    )
    args = parser.parse_args()
    try:
        return backfill(
            Client(args.url),
            apply=args.apply,
            start_apps=args.start_apps,
            profiles=args.profile,
            run_ids=args.run_id,
        )
    except (APIError, ValueError) as error:
        print(f"Preview backfill failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
