"""Loopback-only control API and a separate, read-only artifact origin."""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import secrets
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.gzip import GZipMiddleware

from .comparison_video import MAX_FIXED_SECONDS, MAX_VIDEO_MODELS, ComparisonVideos
from .harnesses import describe_harnesses
from .preview import backfill_static_preview
from .runner import Runner
from .runtime import Runtime
from .schema import ACTIVE_STATUSES, MAX_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS
from .store import cost_summary
from .telemetry import claude_api_errors
from .view_cache import ViewCache, file_version, record_version


class RunRequest(BaseModel):
    case_ids: list[str] | None = Field(default=None, max_length=100)
    tags: list[str] | None = Field(default=None, max_length=30)
    exclude_tags: list[str] | None = Field(default=None, max_length=30)
    profile_ids: list[str] | None = Field(default=None, max_length=20)
    harness: str | None = None
    model: str | None = Field(default=None, max_length=200)
    effort: str = Field(default="xhigh", max_length=20)
    timeout_seconds: int | None = Field(
        default=None, ge=MIN_TIMEOUT_SECONDS, le=MAX_TIMEOUT_SECONDS
    )
    retry_of: str | None = Field(default=None, max_length=160)
    retry_reason: str | None = Field(default=None, max_length=1000)


class CaseUpdate(BaseModel):
    markdown: str = Field(max_length=256_000)


class CaptureRequest(BaseModel):
    video_seconds: float | None = Field(default=None, ge=0, le=30, allow_inf_nan=False, strict=True)


class VideoSide(BaseModel):
    run_id: str | None = Field(default=None, max_length=160)
    path: str | None = Field(default=None, max_length=4096)
    price: str | None = Field(default=None, max_length=40)


class VideoSegment(BaseModel):
    case_id: str = Field(max_length=160)
    sides: list[VideoSide] = Field(min_length=2, max_length=MAX_VIDEO_MODELS)


class ComparisonVideoRequest(BaseModel):
    labels: list[str] = Field(min_length=2, max_length=MAX_VIDEO_MODELS)
    metric: Literal["cost", "tokens", "none"] | None = None
    segments: list[VideoSegment] = Field(min_length=1, max_length=100)
    start_apps: bool = False
    segment_seconds: int | None = Field(default=None, ge=1, le=MAX_FIXED_SECONDS, strict=True)
    show_runtime: bool = False
    include_audio: bool = False
    refresh_recordings: bool = False


def _json_default(value):
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def json_bytes(payload) -> bytes:
    """Serialize store records directly. FastAPI's encoder took seconds on large run listings."""
    return json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_json_default
    ).encode()


def json_response(payload) -> Response:
    return Response(json_bytes(payload), media_type="application/json")


def contained_file(base: Path, relative: str) -> Path:
    if not relative or "\x00" in relative or "\\" in relative:
        raise HTTPException(400, "Invalid artifact path")
    candidate = base / relative
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(base.resolve())
    except (ValueError, OSError):
        raise HTTPException(404, "Artifact not found")
    if not resolved.is_file():
        raise HTTPException(404, "Artifact not found")
    # Do not follow a symlink even when it happens to point inside the archive.
    if any(path.is_symlink() for path in [candidate, *candidate.parents] if path != base.parent):
        raise HTTPException(404, "Artifact not found")
    return resolved


def archived_file(store, run_id: str, group: str, path: str) -> Path:
    """Find one saved file of a run. A packed run's file comes straight out of its zip."""
    if store.is_published_only(run_id) and not store.published.unpacked(run_id):
        if not path or "\x00" in path or "\\" in path:
            raise HTTPException(400, "Invalid artifact path")
        target = store.published.member(run_id, f"{group}/{path}")
        if target is None:
            raise HTTPException(404, "Artifact not found")
        return target
    return contained_file(store.run_dir(run_id) / group, path)


def make_artifact_app(store, control_port: int = 8420) -> FastAPI:
    app = FastAPI(title="Hardcase artifacts", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)

    @app.middleware("http")
    async def readonly(request: Request, call_next):
        if request.headers.get("host", "").split(":", 1)[0] not in {
            "127.0.0.1",
            "localhost",
            "testserver",
        }:
            return JSONResponse({"detail": "Hardcase accepts loopback hosts only"}, status_code=403)
        if request.method not in {"GET", "HEAD"}:
            return JSONResponse({"detail": "Read-only artifact origin"}, status_code=405)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if response.status_code == 200:
            if request.url.path.startswith("/pdf-reader/assets/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif request.url.path.startswith(("/artifacts/", "/evidence/", "/comparison-videos/")):
                response.headers["Cache-Control"] = "private, max-age=300"
        origin = request.headers.get("origin")
        if origin in {f"http://127.0.0.1:{control_port}", f"http://localhost:{control_port}"}:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
        ancestors = "frame-ancestors http://127.0.0.1:* http://localhost:*"
        if request.url.path.startswith("/pdf-reader/"):
            # Only the bundled reader and its worker can load PDF codecs. They cannot contact the control API.
            policy = (
                "sandbox allow-scripts allow-same-origin allow-downloads; default-src 'none'; "
                "script-src 'self' 'wasm-unsafe-eval'; worker-src 'self'; connect-src 'self'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                "font-src 'self' data: blob:; form-action 'none'; base-uri 'none'"
            )
        else:
            # Saved HTML needs its own origin for modules and modal permission for printing.
            policy = (
                "sandbox allow-scripts allow-same-origin allow-forms allow-downloads allow-modals"
            )
        response.headers["Content-Security-Policy"] = f"{policy}; {ancestors}"
        return response

    def run_file(run_id: str, group: str, path: str) -> FileResponse:
        try:
            target = archived_file(store, run_id, group, path)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return FileResponse(
            target, media_type=mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        )

    @app.get("/artifacts/{run_id}/{path:path}")
    def artifact(run_id: str, path: str):
        return run_file(run_id, "artifacts", path)

    @app.get("/evidence/{run_id}/{path:path}")
    def evidence(run_id: str, path: str):
        return run_file(run_id, "evidence", path)

    @app.get("/comparison-videos/{job_id}/{name}")
    def comparison_video(job_id: str, name: str):
        target = contained_file(store.data / "comparison-videos", f"{job_id}/{name}")
        if target.suffix != ".mp4":
            raise HTTPException(404, "Video not found")
        return FileResponse(target, media_type="video/mp4")

    app.mount(
        "/pdf-reader",
        StaticFiles(directory=store.root / "static" / "pdf-reader", html=True, check_dir=False),
        name="pdf-reader",
    )
    return app


def make_app(
    store, runner=None, runtime=None, port=8420, artifact_port=8421, manage_runner=True
) -> FastAPI:
    token = secrets.token_urlsafe(32)
    artifact_origin = f"http://127.0.0.1:{artifact_port}"
    runner = runner or Runner(store)
    runtime = runtime or Runtime(store, artifact_origin=artifact_origin)

    def media_file(run_id: str, group: str, path: str) -> Path:
        try:
            return archived_file(store, run_id, group, path)
        except HTTPException as error:
            raise ValueError(f"{path}: {error.detail}") from error

    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    views = ViewCache()
    view_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hardcase-view")

    def packed(run) -> bool:
        """A published run whose files are still inside its results/ zip."""
        return store.is_published_only(run["id"]) and not store.published.unpacked(run["id"])

    def accounting_view(run, *, is_packed: bool | None = None, directory: Path | None = None):
        from .accounting import account_run

        if directory is None:
            if is_packed if is_packed is not None else packed(run):
                # Gateway accounting needs one small log, not the whole run.
                directory = store.published.files_dir(run["id"], "gateway-usage.jsonl")
            else:
                directory = store.run_dir(run["id"])
        version = (
            record_version(run),
            file_version(directory / "run.json"),
            file_version(directory / "gateway-usage.jsonl"),
        )
        return views.get(("accounting", run["id"]), version, lambda: account_run(run, directory))

    videos = ComparisonVideos(
        store, media_file, artifact_origin, runtime.opened, accounting_view=accounting_view
    )

    def output_view(run, case, *, directory: Path | None = None):
        from .outputs import resolve_output

        if directory is None and packed(run):
            # Listings must not unpack every published run. Opening the run resolves its output.
            return {
                "kind": "unavailable",
                "source": "published archive",
                "reason": "Published run. Open it to unpack its files and resolve the output.",
                "warnings": [],
                "artifact": None,
                "launch": None,
            }
        if directory is None:
            directory = store.run_dir(run["id"])
        version = (
            record_version(run),
            file_version(directory / "run.json"),
            case.get("revision"),
            file_version(directory / "workspace" / "hardcase-app.json"),
        )
        # Capture/start always inspect their files directly. A TTL also picks up independent
        # edits to archived dependencies that do not update the run record.
        return views.get(
            ("output", run["id"]), version, lambda: resolve_output(directory, run, case), ttl=30
        )

    @asynccontextmanager
    async def lifespan(app):
        owner = None
        if manage_runner:
            from .service_worker import worker_lock

            candidate = worker_lock(store)
            try:
                candidate.__enter__()
            except RuntimeError as error:
                if "already running" not in str(error):
                    raise
                logging.getLogger("hardcase.server").info(
                    "Using the existing worker; no run recovery or cancellation in this web process"
                )
            else:
                owner = candidate
        try:
            if owner is not None:
                runner.start()
            app.state.execution_mode = "in-process" if owner is not None else "external-worker"
            yield
        finally:
            try:
                if owner is not None:
                    runner.shutdown()
                runtime.shutdown()
                videos.shutdown()
            finally:
                view_workers.shutdown(wait=True, cancel_futures=True)
                if owner is not None:
                    owner.__exit__(None, None, None)

    app = FastAPI(title="Hardcase", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)
    app.state.runner, app.state.runtime = runner, runtime
    response_cache_lock = threading.Lock()
    response_cache: dict[str, tuple[tuple, bytes]] = {}
    listing_cache_lock = threading.Lock()
    listing_cache: OrderedDict[str, tuple[tuple, dict, dict, dict]] = OrderedDict()
    listing_cache_limit = 2048

    @app.exception_handler(ValueError)
    async def bad_value(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(FileNotFoundError)
    async def not_found(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(KeyError)
    async def missing_key(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.middleware("http")
    async def protect_control_plane(request: Request, call_next):
        host = request.headers.get("host", "").split(":", 1)[0]
        if host not in {"127.0.0.1", "localhost", "testserver"}:
            return JSONResponse({"detail": "Hardcase accepts loopback hosts only"}, status_code=403)
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin and origin not in allowed_origins:
                return JSONResponse(
                    {"detail": "Cross-origin control requests are forbidden"}, status_code=403
                )
            if request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse(
                    {"detail": "Cross-site control requests are forbidden"}, status_code=403
                )
            if request.method not in {"GET", "HEAD"}:
                supplied = request.headers.get("x-hardcase-token", "")
                if not secrets.compare_digest(supplied, token):
                    return JSONResponse(
                        {"detail": "Missing or invalid Hardcase session token"}, status_code=403
                    )
                try:
                    size = int(request.headers.get("content-length", "0"))
                except ValueError:
                    return JSONResponse({"detail": "Invalid content length"}, status_code=400)
                if size > 512_000:
                    return JSONResponse({"detail": "Request is too large"}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/static/assets/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-store"
        if request.url.path == "/":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: http://127.0.0.1:* http://localhost:*; frame-src http://127.0.0.1:* http://localhost:*; connect-src 'self' "
                + artifact_origin
                + "; media-src 'self' "
                + artifact_origin
                + "; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
            )
        return response

    @app.middleware("http")
    async def deny_control_framing(request: Request, call_next):
        # Registered outside the control guard so early 4xx responses and static
        # HTML aliases cannot be embedded by an origin-retaining artifact frame.
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def view_settings() -> tuple[dict, dict, dict]:
        """Load pricing and model renames once for a response."""
        from .pricing import prepare_pricing, renamed_pricing

        renames = store.model_renames()
        pricing = renamed_pricing(store.pricing(), renames)
        return pricing, renames, prepare_pricing(pricing)

    def renamed_run(run: dict, renames: dict) -> dict:
        """Show the public model name. This never changes the stored run record."""
        model = run.get("model")
        return {**run, "model": renames[model]} if model in renames else run

    def public_profiles(renames: dict | None = None) -> list[dict]:
        """Show public model names. Submissions read store.profile, so they keep the configured model."""
        renames = store.model_renames() if renames is None else renames
        return [
            {**profile, "model": renames.get(profile["model"], profile["model"])}
            for profile in store.profiles()
        ]

    def public_run(
        run: dict,
        detail: bool = False,
        *,
        accounted: bool = False,
        settings: tuple[dict, dict, dict] | None = None,
        case_map: dict[str, dict] | None = None,
        is_packed: bool | None = None,
        run_directory: Path | None = None,
    ) -> dict:
        """Build the API record. Listings pass one settings load; parsing it per run dominated latency."""
        from .pricing import estimate_run

        if not accounted:
            run = accounting_view(run)
        pricing, renames, prepared = view_settings() if settings is None else settings
        # The estimate compares the stored model with the models that the provider reported.
        estimate = estimate_run(run, pricing, _prepared=prepared)
        run = renamed_run(run, renames)
        record = dict(run)
        record["estimate"] = estimate
        for group, prefix in (("artifacts", "artifacts"), ("evidence", "evidence")):
            record[group] = []
            for artifact in run.get(group) or []:
                entry = dict(artifact)
                path = entry.get("path", entry.get("name", ""))
                if group == "evidence" and path.startswith("evidence/"):
                    path = path.removeprefix("evidence/")
                if path:
                    entry["url"] = (
                        artifact_origin + f"/{prefix}/{run['id']}/" + quote(path, safe="/")
                    )
                record[group].append(entry)
        validation = run.get("validation")
        if isinstance(validation, dict) and isinstance(validation.get("browser_checks"), list):
            paths = {
                item["path"] for item in record["artifacts"] if isinstance(item.get("path"), str)
            }
            checks = []
            for check in validation["browser_checks"]:
                if (
                    isinstance(check, dict)
                    and check.get("source") == "artifact"
                    and isinstance(check.get("artifact_path"), str)
                    and check.get("artifact_path") in paths
                ):
                    check = {
                        **check,
                        "url": artifact_origin
                        + f"/artifacts/{run['id']}/"
                        + quote(check["artifact_path"], safe="/"),
                    }
                checks.append(check)
            record["validation"] = {**validation, "browser_checks": checks}
        case = run.get("case_snapshot")
        if not isinstance(case, dict):
            if case_map is not None and run["case_id"] in case_map:
                case = case_map[run["case_id"]]
            else:
                try:
                    case = store.case(run["case_id"])
                except (OSError, ValueError, KeyError):
                    case = {"id": run["case_id"]}
        try:
            if detail:
                output = resolve_detail_output(run, case)
            elif is_packed:
                output = {
                    "kind": "unavailable",
                    "source": "published archive",
                    "reason": "Published run. Open it to unpack its files and resolve the output.",
                    "warnings": [],
                    "artifact": None,
                    "launch": None,
                }
            else:
                output = output_view(run, case, directory=run_directory)
        except (OSError, ValueError, KeyError, TypeError) as error:
            output = {
                "kind": "unavailable",
                "source": "discovery",
                "reason": "Output discovery could not inspect this run.",
                "warnings": [str(error)[-2000:]],
                "artifact": None,
                "launch": None,
            }
        selected = output.get("artifact") or {}
        target = (
            next(
                (
                    artifact
                    for artifact in record["artifacts"]
                    if artifact.get("path") == selected.get("path")
                    and artifact.get("id") == selected.get("id")
                ),
                None,
            )
            if selected
            else None
        )
        launch = output.get("launch")
        app_state = run.get("app") or {}
        active = run.get("status") in ACTIVE_STATUSES
        running = app_state.get("status") == "running"
        busy = app_state.get("status") in {"starting", "capturing"}
        terminal = output.get("kind") == "terminal"
        can_capture = not active and not busy and bool(running or target or (terminal and launch))
        record["presentation"] = {
            "kind": output["kind"],
            "source": output.get("source"),
            "reason": output.get("reason", ""),
            "warnings": output.get("warnings") or [],
            "target": target,
            "launch": launch,
            "can_start": output.get("kind") == "web"
            and not active
            and not busy
            and not running
            and bool(launch),
            "can_capture": can_capture,
            "can_record_video": can_capture
            and not terminal
            and bool(
                running or (target and target.get("mime", "").split(";", 1)[0] == "text/html")
            ),
        }
        if detail:
            from .conversation import build_conversation

            run_dir = store.run_dir(run["id"])
            prompt = run_dir / "prompt.txt"
            record["prompt"] = prompt.read_text() if prompt.exists() else ""
            record["log_tail"] = store.read_log(run["id"])
            record["workspace"] = str(run_dir / "workspace")
            record["download_url"] = f"/api/runs/{run['id']}/manifest"
            if (
                run.get("harness") == "claude"
                and "api_errors" not in run
                and str(run.get("error") or "").startswith("API Error")
            ):
                # Runs finished before request IDs were recorded keep them only in the event log.
                try:
                    record["api_errors"] = claude_api_errors(store.iter_events(run["id"]))
                except (OSError, ValueError):
                    record["api_errors"] = []
            try:
                conv_ver = (
                    id(build_conversation),
                    file_version(run_dir / "events.jsonl"),
                    file_version(run_dir / "run.json"),
                )
                if run.get("status") not in ACTIVE_STATUSES:
                    record["conversation"] = views.get(
                        ("conversation", run["id"]),
                        conv_ver,
                        lambda: build_conversation(run_dir, run),
                    )
                else:
                    record["conversation"] = build_conversation(run_dir, run)
            except (OSError, ValueError, TypeError, RuntimeError) as error:
                record["conversation"] = {
                    "version": 1,
                    "entries": [],
                    "source": "unavailable",
                    "truncated": True,
                    "warnings": [
                        f"Conversation could not be prepared; the raw log remains available: {str(error)[:1000]}"
                    ],
                    "events_read": 0,
                    "hidden_events": 0,
                }
        else:
            run_settings = record.get("settings") or {}
            for field in (
                "messages",
                "conversation",
                "case_snapshot",
                "profile",
                "process",
                "settings",
            ):
                record.pop(field, None)
            # Listings keep the budget so overrides display correctly; other settings stay detail-only.
            budget = {
                key: run_settings[key]
                for key in ("timeout_seconds", "budget_override")
                if key in run_settings
            }
            if budget:
                record["settings"] = budget
            # Per-request usage and session provenance can reach megabytes; only run detail shows them.
            for field, heavy in (
                ("usage", {"request_usage", "harness_usage"}),
                ("provenance", {"session_provenance"}),
            ):
                if isinstance(record.get(field), dict):
                    record[field] = {
                        key: value for key, value in record[field].items() if key not in heavy
                    }
        return record

    def resolve_detail_output(run, case):
        from .outputs import resolve_output

        return resolve_output(store.run_dir(run["id"]), run, case)

    @app.get("/api/session")
    def session():
        return {
            "token": token,
            "artifact_origin": artifact_origin,
            "capabilities": {
                "video_capture": True,
                "max_video_seconds": 30,
                "origin_retaining_artifact_previews": True,
                "output_resolution": True,
                "conversation_view": True,
            },
        }

    @app.get("/api/health")
    def health():
        return {
            "status": "ok",
            "root": str(store.root),
            "data_dir": str(store.data),
            "workers": runner.workers,
            "execution_mode": getattr(app.state, "execution_mode", "starting"),
        }

    @app.get("/api/harnesses")
    def harnesses():
        return [{**row, "available": row["installed"]} for row in describe_harnesses()]

    @app.get("/api/profiles")
    def profiles():
        return public_profiles()

    @app.get("/api/pricing")
    def pricing():
        return {"models": store.pricing()}

    @app.get("/api/pricing/lookup")
    def pricing_lookup(model: str, provider_id: str | None = None):
        from .pricing import lookup_catalog

        return lookup_catalog(model, provider_id)

    @app.put("/api/pricing/{model:path}")
    def update_pricing(model: str, body: dict):
        from .pricing import validate_pricing

        record = validate_pricing(body)
        store.save_pricing(model, record)
        return {"model": model, "pricing": record}

    @app.get("/api/suites")
    def suites():
        return store.suites()

    @app.get("/api/cases")
    def cases():
        return store.cases()

    @app.get("/api/cases/{case_id}")
    def case(case_id: str):
        return store.case(case_id)

    @app.put("/api/cases/{case_id}")
    def edit_case(case_id: str, body: CaseUpdate):
        return store.save_case(case_id, body.markdown)

    def _catalog_versions():
        """Fast stat-only fingerprint of cases, profiles, suites, and all local/published runs."""
        cases_dir = store.root / "cases"
        case_stats = []
        if cases_dir.is_dir():
            with os.scandir(cases_dir) as scanner:
                for entry in scanner:
                    if entry.name.endswith(".md"):
                        try:
                            info = entry.stat()
                            case_stats.append(
                                (
                                    entry.name,
                                    info.st_dev,
                                    info.st_ino,
                                    info.st_size,
                                    info.st_mtime_ns,
                                    info.st_ctime_ns,
                                )
                            )
                        except OSError:
                            continue
            case_stats.sort()
        profiles_ver = file_version(store.root / "profiles.yaml")
        suites_ver = file_version(store.root / "suites.yaml")
        manifest_ver = file_version(store.root / "results" / "manifest.json")
        _, local_entries = store.local_run_dirs()
        local_sig = tuple(
            (run_id, run_ver, gw_ver, app_ver)
            for run_id, (_, run_ver, gw_ver, app_ver) in sorted(local_entries.items())
        )
        pub_sig = tuple(store.published.archive_versions(exclude=set(local_entries)))
        has_unpacked = bool(local_entries) or any(item[2] is not None for item in pub_sig)
        output_bucket = int(time.monotonic() // 30) if has_unpacked else 0
        return (
            tuple(case_stats),
            profiles_ver,
            suites_ver,
            manifest_ver,
            local_sig,
            pub_sig,
            output_bucket,
            local_entries,
            pub_sig,
        )

    def _project_runs(
        local_entries: dict,
        pub_sig: tuple,
        profiles_ver,
        output_bucket: int,
        case_map: dict[str, dict],
        settings: tuple[dict, dict, dict],
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """Build or reuse cached listing, estimate, and cost-summary rows for every run."""
        from .accounting import account_run
        from .outputs import resolve_output
        from .pricing import estimate_run

        pricing, renames, prepared = settings
        pub_map = {run_id: (arch_ver, unpacked_ver) for run_id, arch_ver, unpacked_ver in pub_sig}
        case_revs = tuple(sorted((cid, item.get("revision")) for cid, item in case_map.items()))

        # Collect lightweight run metadata keys first so unchanged runs never even parse JSON.
        pending_ids: list[tuple[str, tuple, bool, Path | None]] = []
        cached_results: dict[str, tuple[dict, dict, dict]] = {}

        all_ids: list[tuple[str, tuple, bool, Path | None]] = []
        for run_id, (run_path, run_ver, gw_ver, app_ver) in local_entries.items():
            key = ("local", run_ver, gw_ver, app_ver, profiles_ver, case_revs, output_bucket)
            all_ids.append((run_id, key, False, run_path))
        for run_id, (arch_ver, unpacked_ver) in pub_map.items():
            is_packed = unpacked_ver is None
            if is_packed:
                key = ("packed", arch_ver, profiles_ver, case_revs)
                all_ids.append((run_id, key, True, None))
            else:
                unpacked_dir = store.published.unpacked(run_id)
                gw_ver = (
                    file_version(unpacked_dir / "gateway-usage.jsonl") if unpacked_dir else None
                )
                app_ver = (
                    file_version(unpacked_dir / "workspace" / "hardcase-app.json")
                    if unpacked_dir
                    else None
                )
                key = (
                    "unpacked",
                    unpacked_ver,
                    gw_ver,
                    app_ver,
                    profiles_ver,
                    case_revs,
                    output_bucket,
                )
                all_ids.append((run_id, key, False, unpacked_dir))

        with listing_cache_lock:
            for item in all_ids:
                run_id, base_key, is_packed, run_path = item
                hit = listing_cache.get(run_id)
                if hit is not None and hit[0] == base_key:
                    listing_cache.move_to_end(run_id)
                    cached_results[run_id] = (hit[1], hit[2], hit[3])
                else:
                    pending_ids.append(item)

        if pending_ids:

            def build_one(item: tuple[str, tuple, bool, Path | None]):
                run_id, base_key, is_packed, run_path = item
                if run_path is not None and run_id in local_entries:
                    raw_run = store._read_local_run(run_id, run_path)
                else:
                    try:
                        raw_run = store.published.record(run_id)
                    except (OSError, ValueError):
                        return None
                if is_packed:
                    acct_dir = store.published.files_dir(run_id, "gateway-usage.jsonl")
                else:
                    acct_dir = run_path if run_path is not None else store.run_dir(run_id)
                accounted = account_run(raw_run, acct_dir)
                estimate = estimate_run(accounted, pricing, _prepared=prepared)
                case = accounted.get("case_snapshot")
                if not isinstance(case, dict):
                    case = case_map.get(accounted["case_id"]) or {"id": accounted["case_id"]}
                # Include case revision in key if case came from current catalog
                if is_packed:
                    output = {
                        "kind": "unavailable",
                        "source": "published archive",
                        "reason": "Published run. Open it to unpack its files and resolve the output.",
                        "warnings": [],
                        "artifact": None,
                        "launch": None,
                    }
                else:
                    try:
                        output = resolve_output(acct_dir, accounted, case)
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        output = {
                            "kind": "unavailable",
                            "source": "discovery",
                            "reason": "Output discovery could not inspect this run.",
                            "warnings": [str(error)[-2000:]],
                            "artifact": None,
                            "launch": None,
                        }
                renamed = renamed_run(accounted, renames)
                record = dict(renamed)
                record["estimate"] = estimate
                for group, prefix in (("artifacts", "artifacts"), ("evidence", "evidence")):
                    record[group] = []
                    for artifact in renamed.get(group) or []:
                        entry = dict(artifact)
                        path = entry.get("path", entry.get("name", ""))
                        if group == "evidence" and path.startswith("evidence/"):
                            path = path.removeprefix("evidence/")
                        if path:
                            entry["url"] = (
                                artifact_origin + f"/{prefix}/{run_id}/" + quote(path, safe="/")
                            )
                        record[group].append(entry)
                validation = renamed.get("validation")
                if isinstance(validation, dict) and isinstance(
                    validation.get("browser_checks"), list
                ):
                    paths = {
                        entry["path"]
                        for entry in record["artifacts"]
                        if isinstance(entry.get("path"), str)
                    }
                    checks = []
                    for check in validation["browser_checks"]:
                        if (
                            isinstance(check, dict)
                            and check.get("source") == "artifact"
                            and isinstance(check.get("artifact_path"), str)
                            and check.get("artifact_path") in paths
                        ):
                            check = {
                                **check,
                                "url": artifact_origin
                                + f"/artifacts/{run_id}/"
                                + quote(check["artifact_path"], safe="/"),
                            }
                        checks.append(check)
                    record["validation"] = {**validation, "browser_checks": checks}
                selected = output.get("artifact") or {}
                target = (
                    next(
                        (
                            artifact
                            for artifact in record["artifacts"]
                            if artifact.get("path") == selected.get("path")
                            and artifact.get("id") == selected.get("id")
                        ),
                        None,
                    )
                    if selected
                    else None
                )
                launch = output.get("launch")
                app_state = renamed.get("app") or {}
                active = renamed.get("status") in ACTIVE_STATUSES
                running = app_state.get("status") == "running"
                busy = app_state.get("status") in {"starting", "capturing"}
                terminal = output.get("kind") == "terminal"
                can_capture = (
                    not active and not busy and bool(running or target or (terminal and launch))
                )
                record["presentation"] = {
                    "kind": output["kind"],
                    "source": output.get("source"),
                    "reason": output.get("reason", ""),
                    "warnings": output.get("warnings") or [],
                    "target": target,
                    "launch": launch,
                    "can_start": output.get("kind") == "web"
                    and not active
                    and not busy
                    and not running
                    and bool(launch),
                    "can_capture": can_capture,
                    "can_record_video": can_capture
                    and not terminal
                    and bool(
                        running
                        or (target and target.get("mime", "").split(";", 1)[0] == "text/html")
                    ),
                }
                run_settings = record.get("settings") or {}
                for field in (
                    "messages",
                    "conversation",
                    "case_snapshot",
                    "profile",
                    "process",
                    "settings",
                ):
                    record.pop(field, None)
                budget = {
                    key: run_settings[key]
                    for key in ("timeout_seconds", "budget_override")
                    if key in run_settings
                }
                if budget:
                    record["settings"] = budget
                for field, heavy in (
                    ("usage", {"request_usage", "harness_usage"}),
                    ("provenance", {"session_provenance"}),
                ):
                    if isinstance(record.get(field), dict):
                        record[field] = {
                            key: value for key, value in record[field].items() if key not in heavy
                        }
                # Lightweight row retaining everything cost_summary and summarize_estimates need.
                usage = accounted.get("usage") or {}
                cost_row = {
                    "id": run_id,
                    "case_id": accounted.get("case_id"),
                    "case_title": accounted.get("case_title"),
                    "profile_id": accounted.get("profile_id"),
                    "profile": accounted.get("profile"),
                    "model": accounted.get("model"),
                    "harness": accounted.get("harness"),
                    "effort": accounted.get("effort"),
                    "status": accounted.get("status"),
                    "created_at": accounted.get("created_at", ""),
                    "usage": {
                        "input_tokens": usage.get("input_tokens"),
                        "output_tokens": usage.get("output_tokens"),
                        "cached_input_tokens": usage.get("cached_input_tokens"),
                        "cost_usd": usage.get("cost_usd"),
                    },
                }
                return (run_id, base_key, record, estimate, cost_row)

            built = (
                list(view_workers.map(build_one, pending_ids))
                if len(pending_ids) > 4
                else [build_one(item) for item in pending_ids]
            )
            with listing_cache_lock:
                for entry in built:
                    if entry is None:
                        continue
                    run_id, base_key, record, estimate, cost_row = entry
                    listing_cache[run_id] = (base_key, record, estimate, cost_row)
                    listing_cache.move_to_end(run_id)
                    while len(listing_cache) > listing_cache_limit:
                        listing_cache.popitem(last=False)
                    cached_results[run_id] = (record, estimate, cost_row)

        ordered = sorted(
            cached_results.values(),
            key=lambda item: (item[0].get("created_at", ""), item[0]["id"]),
            reverse=True,
        )
        return (
            [item[0] for item in ordered],
            [item[1] for item in ordered],
            [item[2] for item in ordered],
        )

    @app.get("/api/runs")
    def runs(case_id: str | None = None, profile_id: str | None = None):
        (
            case_stats,
            profiles_ver,
            _suites_ver,
            manifest_ver,
            local_sig,
            pub_sig_key,
            output_bucket,
            local_entries,
            pub_sig,
        ) = _catalog_versions()
        cache_key = (
            case_stats,
            profiles_ver,
            manifest_ver,
            local_sig,
            pub_sig_key,
            output_bucket,
        )
        if not case_id and not profile_id:
            with response_cache_lock:
                hit = response_cache.get("runs")
                if hit is not None and hit[0] == cache_key:
                    return Response(hit[1], media_type="application/json")
        case_map = {item["id"]: item for item in store.cases()}
        settings = view_settings()
        projected, _, _ = _project_runs(
            local_entries, pub_sig, profiles_ver, output_bucket, case_map, settings
        )
        if case_id or profile_id:
            projected = [
                row
                for row in projected
                if (not case_id or row["case_id"] == case_id)
                and (not profile_id or row["profile_id"] == profile_id)
            ]
            return json_response(projected)
        body = json_bytes(projected)
        with response_cache_lock:
            response_cache["runs"] = (cache_key, body)
        return Response(body, media_type="application/json")

    @app.post("/api/runs", status_code=202)
    def submit(body: RunRequest):
        if body.case_ids is None and not body.tags:
            raise HTTPException(400, "Choose cases or at least one inclusion tag")
        candidates = (
            [store.case(case_id) for case_id in body.case_ids]
            if body.case_ids is not None
            else store.cases()
        )
        included, excluded = set(body.tags or []), set(body.exclude_tags or [])
        selected_ids = [
            case["id"]
            for case in candidates
            if (not included or included.intersection(case.get("tags", [])))
            and not excluded.intersection(case.get("tags", []))
        ]
        if not selected_ids:
            raise HTTPException(400, "No cases match the selected tags and exclusions")
        if body.profile_ids:
            selected = [store.profile(profile_id) for profile_id in dict.fromkeys(body.profile_ids)]
        elif body.harness and body.model:
            profile_id = "custom-" + secrets.token_hex(4)
            selected = [
                {
                    "id": profile_id,
                    "name": body.model,
                    "harness": body.harness,
                    "model": body.model,
                    "effort": body.effort,
                }
            ]
        else:
            raise HTTPException(400, "Choose profiles or provide harness and model")
        records = runner.submit(
            selected_ids,
            selected,
            timeout_seconds=body.timeout_seconds,
            retry_of=body.retry_of,
            retry_reason=body.retry_reason,
        )
        settings = view_settings()
        return {"runs": [public_run(row, settings=settings) for row in records]}

    @app.get("/api/runs/{run_id}")
    def run(run_id: str):
        return public_run(store.run(run_id), detail=True)

    @app.get("/api/runs/{run_id}/manifest")
    def manifest(run_id: str):
        store.run(run_id)
        return FileResponse(
            store.run_dir(run_id) / "run.json",
            media_type="application/json",
            filename=f"{run_id}.json",
        )

    @app.post("/api/runs/{run_id}/cancel")
    def cancel(run_id: str):
        return public_run(runner.cancel(run_id), detail=True)

    @app.post("/api/runs/{run_id}/reconcile")
    def reconcile(run_id: str):
        return public_run(runner.reconcile(run_id), detail=True)

    @app.post("/api/runs/{run_id}/app/start")
    def start_app(run_id: str):
        if store.run(run_id)["status"] in ACTIVE_STATUSES:
            raise HTTPException(409, "Wait for the harness to finish before starting its app")
        return runtime.start(run_id)

    @app.post("/api/runs/{run_id}/app/stop")
    def stop_app(run_id: str):
        return runtime.stop(run_id)

    @app.post("/api/runs/{run_id}/capture")
    def capture(run_id: str, body: CaptureRequest | None = None):
        if store.run(run_id)["status"] in ACTIVE_STATUSES:
            raise HTTPException(
                409, "Wait for the harness to finish before archiving browser evidence"
            )
        duration = body.video_seconds if body is not None else None
        if duration is not None and 0 < duration < 1:
            raise HTTPException(422, "video_seconds must be 0 or between 1 and 30")
        runtime.capture(run_id, video_seconds=duration)
        return public_run(store.run(run_id), detail=True)

    @app.post("/api/runs/{run_id}/preview")
    def preview(run_id: str):
        if store.run(run_id)["status"] in ACTIVE_STATUSES:
            raise HTTPException(409, "Wait for the harness to finish before capturing a preview")
        outcome, run = backfill_static_preview(store, run_id)
        return {"outcome": outcome, "run": public_run(run, detail=True)}

    def cost_report(
        records: list[dict],
        *,
        settings: tuple[dict, dict, dict] | None = None,
        profiles: list[dict] | None = None,
        estimates: list[dict] | None = None,
    ) -> dict:
        from .pricing import summarize_estimates

        pricing, renames, prepared = view_settings() if settings is None else settings
        profile_list = store.profiles() if profiles is None else profiles
        return {
            **cost_summary([renamed_run(row, renames) for row in records], profile_list),
            "estimates": summarize_estimates(
                records, pricing, renames, estimates=estimates, _prepared=prepared
            ),
        }

    @app.get("/api/costs")
    def costs():
        (
            _case_stats,
            profiles_ver,
            _suites_ver,
            manifest_ver,
            local_sig,
            pub_sig_key,
            output_bucket,
            local_entries,
            pub_sig,
        ) = _catalog_versions()
        cache_key = (profiles_ver, manifest_ver, local_sig, pub_sig_key)
        with response_cache_lock:
            hit = response_cache.get("costs")
            if hit is not None and hit[0] == cache_key:
                return Response(hit[1], media_type="application/json")
        case_map = {item["id"]: item for item in store.cases()}
        settings = view_settings()
        _, estimates, cost_rows = _project_runs(
            local_entries, pub_sig, profiles_ver, output_bucket, case_map, settings
        )
        body = json_bytes(cost_report(cost_rows, settings=settings, estimates=estimates))
        with response_cache_lock:
            response_cache["costs"] = (cache_key, body)
        return Response(body, media_type="application/json")

    @app.get("/api/overview")
    def overview():
        harness_list = harnesses()
        harness_sig = tuple((row["id"], row["binary"]) for row in harness_list)
        (
            case_stats,
            profiles_ver,
            suites_ver,
            manifest_ver,
            local_sig,
            pub_sig_key,
            output_bucket,
            local_entries,
            pub_sig,
        ) = _catalog_versions()
        cache_key = (
            case_stats,
            profiles_ver,
            suites_ver,
            manifest_ver,
            local_sig,
            pub_sig_key,
            output_bucket,
            harness_sig,
        )
        with response_cache_lock:
            hit = response_cache.get("overview")
            if hit is not None and hit[0] == cache_key:
                return Response(hit[1], media_type="application/json")
        case_list = store.cases()
        case_map = {item["id"]: item for item in case_list}
        raw_pricing = store.pricing()
        raw_profiles = store.profiles()
        settings = view_settings()
        _, renames, _ = settings
        projected, estimates, cost_rows = _project_runs(
            local_entries, pub_sig, profiles_ver, output_bucket, case_map, settings
        )
        body = json_bytes(
            {
                "cases": case_list,
                "capabilities": {
                    "video_capture": True,
                    "max_video_seconds": 30,
                    "origin_retaining_artifact_previews": True,
                    "output_resolution": True,
                    "conversation_view": True,
                },
                "runs": projected,
                "profiles": [
                    {**profile, "model": renames.get(profile["model"], profile["model"])}
                    for profile in raw_profiles
                ],
                "harnesses": harness_list,
                "suites": store.suites(),
                "pricing": raw_pricing,
                "costs": cost_report(
                    cost_rows, settings=settings, profiles=raw_profiles, estimates=estimates
                ),
                "summary": {
                    "cases": len(case_list),
                    "runs": len(projected),
                    "running": sum(row["status"] == "running" for row in projected),
                    "completed": sum(row["status"] == "completed" for row in projected),
                },
            }
        )
        with response_cache_lock:
            response_cache["overview"] = (cache_key, body)
        return Response(body, media_type="application/json")

    @app.get("/api/comparison-videos")
    def comparison_videos():
        return videos.jobs()

    @app.post("/api/comparison-videos", status_code=202)
    def create_comparison_video(body: ComparisonVideoRequest):
        labels = [label.strip() for label in body.labels]
        if not all(0 < len(label) <= 60 for label in labels):
            raise HTTPException(400, "Each label needs 1 to 60 characters")
        for segment in body.segments:
            if any(bool(side.run_id) != bool(side.path) for side in segment.sides):
                raise HTTPException(400, "Each side needs both a run and a file, or neither")
            if not any(side.run_id for side in segment.sides):
                raise HTTPException(400, f"{segment.case_id} has no saved output")
        return videos.submit({**body.model_dump(), "labels": labels})

    @app.get("/")
    def index():
        return FileResponse(store.root / "static" / "index.html", media_type="text/html")

    app.mount(
        "/static", StaticFiles(directory=store.root / "static", check_dir=False), name="static"
    )
    return app


def serve(store, port: int, artifact_port: int, workers: int = 4, external_worker: bool = False):
    if port == artifact_port or not 1024 <= port <= 65535 or not 1024 <= artifact_port <= 65535:
        raise ValueError("Choose distinct unprivileged control and artifact ports")
    runner = Runner(store, workers=workers)
    runtime = Runtime(store, artifact_origin=f"http://127.0.0.1:{artifact_port}")
    artifact_server = uvicorn.Server(
        uvicorn.Config(
            make_artifact_app(store, control_port=port),
            host="127.0.0.1",
            port=artifact_port,
            log_level="warning",
            proxy_headers=False,
        )
    )
    artifact_thread = threading.Thread(
        target=artifact_server.run, name="hardcase-artifacts", daemon=True
    )
    artifact_thread.start()
    print(
        f"Hardcase: http://127.0.0.1:{port}\nRead-only artifacts: http://127.0.0.1:{artifact_port}",
        flush=True,
    )
    try:
        uvicorn.run(
            make_app(
                store, runner, runtime, port, artifact_port, manage_runner=not external_worker
            ),
            host="127.0.0.1",
            port=port,
            log_level="info",
            proxy_headers=False,
        )
    finally:
        artifact_server.should_exit = True
        artifact_thread.join(timeout=5)
