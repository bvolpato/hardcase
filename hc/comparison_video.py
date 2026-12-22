"""Render side-by-side comparison videos from saved run output. Makes no model calls."""

from __future__ import annotations

import base64
import html
import json
import logging
import math
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .comparison_audio import mux_audio, write_segment_audio
from .portable import is_restricted
from .store import atomic_write
from .usage import normalize_usage

LOG = logging.getLogger("hardcase.comparison_video")

WIDTH, HEIGHT = 1920, 1080
TITLE_HEIGHT, LABEL_HEIGHT, MARGIN = 92, 72, 20
MAX_VIDEO_MODELS = 4


@dataclass(frozen=True)
class Panel:
    left: int
    top: int
    width: int
    height: int
    label_height: int


def panels(count: int) -> list[Panel]:
    """Position the HTML labels and FFmpeg overlays on the same even pixel boundaries."""
    if not 2 <= count <= MAX_VIDEO_MODELS:
        raise ValueError(f"Choose 2 to {MAX_VIDEO_MODELS} models")
    columns = 3 if count == 3 else 2
    rows = math.ceil(count / columns)
    label_height = 108 if columns == 3 else LABEL_HEIGHT
    width = (WIDTH - (columns + 1) * MARGIN) // columns // 2 * 2
    height = ((HEIGHT - TITLE_HEIGHT) // rows - label_height - MARGIN) // 2 * 2
    left = (WIDTH - columns * width - (columns - 1) * MARGIN) // 2
    return [
        Panel(
            left + index % columns * (width + MARGIN),
            TITLE_HEIGHT + label_height + index // columns * (height + label_height + MARGIN),
            width,
            height,
            label_height,
        )
        for index in range(count)
    ]


# Keep the same source resolution for recordings and SVGs in every layout.
PAIR = panels(2)
PANEL_WIDTH, PANEL_HEIGHT = PAIR[0].width, PAIR[0].height
PANEL_LEFT = tuple(panel.left for panel in PAIR)
IMAGE_SECONDS = 5.0
MAX_CLIP_SECONDS = 15.0
MAX_FIXED_SECONDS = 30
FPS = 30
# A full-page screenshot this wide stays readable when it scrolls.
MIN_CROP_WIDTH = 1000
# Pages and PDFs scroll this fast at most, in panel pixels, so the text stays readable.
SCROLL_PANEL_SPEED = 240
SCROLL_HOLD_SECONDS = 0.5
# Recordings match the aspect ratio of a two-model panel.
LIVE_WIDTH, LIVE_HEIGHT = 1240, 1194
LIVE_SETTLE_SECONDS = 1.5
LIVE_SCROLL_SPEED = SCROLL_PANEL_SPEED * LIVE_WIDTH / PANEL_WIDTH
MIN_SCROLL_PIXELS = 120
# These cases are about what happens on screen, so they get the longer clip and no scrolling.
ACTION_TAGS = {"motion", "game", "typing"}
TYPING_DELAY_MS = 70
# Freezes shorter than this are normal in a page that is still doing something.
FREEZE_SECONDS = 2
PDF_PAGES = 3
VIDEO_SUFFIXES = {".mp4", ".webm", ".mov", ".m4v"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
PDF_SUFFIX = ".pdf"
ACTIVE_JOB_STATUSES = {"queued", "running"}
COMMAND_TIMEOUT_SECONDS = 300


def media_group(path: str) -> tuple[str, str]:
    """Map a run's artifact path to its archive group and the path inside that group."""
    if path.startswith("evidence/"):
        return "evidence", path.removeprefix("evidence/")
    return "artifacts", path


def _run(command: list[str]) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS, check=False
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-500:] or f"{command[0]} failed")
    return result


def probe(path: Path) -> dict:
    """Return the size and, for a timed stream, the duration of a media file."""
    result = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height:format=duration",
            "-of",
            "json",
            str(path),
        ]
    )
    data = json.loads(result.stdout)
    streams = data.get("streams") or []
    if not streams:
        raise ValueError(f"{path.name} has no video stream")
    try:
        seconds = float(data.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        seconds = MAX_CLIP_SECONDS
    return {"width": streams[0]["width"], "height": streams[0]["height"], "seconds": seconds}


def overflow(width: int, height: int, panel: Panel = PAIR[0]) -> int:
    """How many panel pixels of a full-page image stay hidden at full panel width."""
    # Keep ordinary screenshots in full view even in the shorter four-model grid.
    if width < MIN_CROP_WIDTH or height <= width:
        return 0
    return max(0, round(height * panel.width / width) - panel.height)


def fit_filter(
    width: int,
    height: int,
    *,
    panel: Panel = PAIR[0],
    video: bool = False,
    scroll: bool = False,
    seconds: float = IMAGE_SECONDS,
) -> tuple[str, int, int]:
    """Fit media inside a panel. A full-page image fills the panel, and can scroll down slowly."""
    scale = min(panel.width / width, panel.height / height)
    hidden = 0 if video else overflow(width, height, panel)
    if hidden:
        speed = min(SCROLL_PANEL_SPEED, hidden / max(1 / FPS, seconds - SCROLL_HOLD_SECONDS))
        top = f"'min(in_h-out_h,{speed:.2f}*max(0,t-{SCROLL_HOLD_SECONDS}))'" if scroll else "0"
        return (
            f"scale={panel.width}:-2,crop={panel.width}:{panel.height}:0:{top}",
            panel.width,
            panel.height,
        )
    fitted_width = max(2, int(width * scale) // 2 * 2)
    fitted_height = max(2, int(height * scale) // 2 * 2)
    return f"scale={fitted_width}:{fitted_height}", fitted_width, fitted_height


def segment_seconds(sides: list[dict | None]) -> float:
    """A segment lasts as long as its longest clip, up to the cap. Stills alone get a fixed time."""
    clips = [side["seconds"] for side in sides if side and side["kind"] == "video"]
    return min(max(clips), MAX_CLIP_SECONDS) if clips else IMAGE_SECONDS


def runtime_label(seconds: float | None) -> str:
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return ""
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return (
        f"Run {hours}h {minutes:02d}m {seconds:02d}s" if hours else f"Run {minutes}m {seconds:02d}s"
    )


def frame_html(
    title: str,
    labels: list[str],
    metrics: list[str | None],
    missing: list[bool],
    runtimes: list[float | None] | None = None,
) -> str:
    """The static layout behind one segment. Every value is escaped text."""
    sides = []
    layout = panels(len(labels))
    for index, panel in enumerate(layout):
        metric = metrics[index]
        runtime = runtime_label(runtimes[index]) if runtimes else ""
        stats = f"<small>{runtime}</small>" if runtime else ""
        if metric:
            stats += f"<span>{html.escape(metric)}</span>"
        if stats:
            stats = f'<div class="stats">{stats}</div>'
        sides.append(
            f'<div class="label" style="left:{panel.left}px;top:{panel.top - panel.label_height}px">'
            f"<b>{html.escape(labels[index])}</b>"
            f"{stats}</div>"
            f'<div class="panel" style="left:{panel.left}px;top:{panel.top}px">'
            f"{'No saved output' if missing[index] else ''}</div>"
        )
    return f"""<!doctype html><meta charset="utf-8"><style>
*{{box-sizing:border-box;margin:0}}
body{{width:{WIDTH}px;height:{HEIGHT}px;background:#15171a;color:#f4f3ef;overflow:hidden;
font-family:-apple-system,"Helvetica Neue",Arial,sans-serif}}
h1{{position:absolute;inset:0 {MARGIN}px auto;height:{TITLE_HEIGHT}px;display:flex;align-items:center;
justify-content:center;font-size:42px;font-weight:650;white-space:nowrap;overflow:hidden}}
.label{{position:absolute;width:{layout[0].width}px;height:{layout[0].label_height}px;display:flex;
align-items:center;justify-content:space-between;gap:24px;padding:0 6px;font-size:36px}}
.label b,.label span{{max-width:100%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.stats{{display:flex;align-items:center;gap:22px;white-space:nowrap;font-variant-numeric:tabular-nums;max-width:75%}}
.stats small{{color:#d9d8d5;font-size:28px;font-weight:550}}
.stats small+span{{padding-left:22px;border-left:1px solid #48494b}}
.label span{{color:#f47858;font-size:32px;font-weight:600;white-space:nowrap}}
.models-3 .label{{display:grid;grid-template-columns:minmax(0,1fr);justify-items:center;
align-content:center;gap:6px;font-size:34px}}
.models-3:has(.stats) .label{{grid-template-rows:42px 34px}}
.models-3 .stats{{max-width:100%;gap:14px}}
.models-3 .stats small+span{{padding-left:14px}}
.models-3 .stats small{{font-size:24px}}
.models-3 .label span{{font-size:27px}}
.models-4 .label{{font-size:30px}}
.models-4 .stats small{{font-size:24px}}
.models-4 .label span{{font-size:28px}}
.panel{{position:absolute;width:{layout[0].width}px;height:{layout[0].height}px;background:#0c0d0f;
border-radius:8px;display:flex;align-items:center;justify-content:center;color:#8d9096;font-size:32px}}
</style><body class="models-{len(labels)}"><h1>{html.escape(title)}</h1>{"".join(sides)}"""


def render_frames(pages: list[str], directory: Path) -> list[Path]:
    """Draw each layout in Hardcase's headless browser, because ffmpeg may not have drawtext."""
    from playwright.sync_api import sync_playwright

    from .browser import cdp_url

    paths = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp_url(), timeout=15_000)
        context = browser.new_context(
            viewport={"width": WIDTH, "height": HEIGHT},
            device_scale_factor=1,
            java_script_enabled=False,
        )
        try:
            page = context.new_page()
            for index, content in enumerate(pages):
                page.set_content(content, wait_until="load")
                path = directory / f"frame-{index:03}.png"
                page.screenshot(path=str(path))
                paths.append(path)
        finally:
            context.close()
            browser.close()
    return paths


def rasterize_svg(source: Path, target: Path) -> None:
    """Draw an SVG as an image, so it cannot run its scripts or load anything external."""
    from playwright.sync_api import sync_playwright

    from .browser import cdp_url

    encoded = base64.b64encode(source.read_bytes()).decode()
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp_url(), timeout=15_000)
        context = browser.new_context(
            viewport={"width": PANEL_WIDTH, "height": PANEL_HEIGHT},
            device_scale_factor=2,
            java_script_enabled=False,
        )
        try:
            page = context.new_page()
            page.set_content(
                '<!doctype html><body style="margin:0">'
                '<img style="display:block;width:100vw;height:auto;max-height:100vh;'
                'object-fit:contain;background:#fff" '
                f'src="data:image/svg+xml;base64,{encoded}">',
                wait_until="load",
            )
            # The image's own box leaves no bars for the panel to show.
            page.locator("img").screenshot(path=str(target))
        finally:
            context.close()
            browser.close()


def stack_pdf_pages(source: Path, target: Path) -> None:
    """Draw a PDF's first pages as one tall image."""
    if not shutil.which("pdftoppm"):
        raise ValueError("Install Poppler to show PDF files")
    prefix = target.with_suffix("")
    _run(
        [
            "pdftoppm",
            "-png",
            "-f",
            "1",
            "-l",
            str(PDF_PAGES),
            "-scale-to-x",
            str(LIVE_WIDTH),
            "-scale-to-y",
            "-1",
            str(source),
            str(prefix),
        ]
    )
    pages = sorted(target.parent.glob(f"{prefix.name}-*.png"))
    if not pages:
        raise ValueError(f"{source.name} has no pages")
    inputs = [part for page in pages for part in ("-i", str(page))]
    join = f"vstack=inputs={len(pages)}" if len(pages) > 1 else "null"
    _run(["ffmpeg", "-nostdin", "-y", "-v", "error", *inputs, "-filter_complex", join, str(target)])


def still_until(path: Path, seconds: float) -> float:
    """Return when a clip stops changing on screen, so that a still ending can be cut."""
    result = _run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "info",
            "-protocol_whitelist",
            "file",
            "-i",
            str(path),
            "-t",
            f"{seconds:.3f}",
            "-vf",
            f"scale=320:-2,freezedetect=n=0.0005:d={FREEZE_SECONDS}",
            "-an",
            "-f",
            "null",
            "-",
        ]
    )
    events = re.findall(r"freeze_(start|end): ([0-9.]+)", result.stderr)
    starts = [float(value) for name, value in events if name == "start"]
    # The filter can close a freeze just before the last frames, so a late end still counts as open.
    if starts and (events[-1][0] == "start" or float(events[-1][1]) >= seconds - 1):
        return starts[-1]
    return seconds


def _click_start(page) -> bool:
    """Press the page's own start control, if a visible one says so."""
    index = page.evaluate(
        r"""() => {
        const word = /^\W*(start|play|begin|race|launch|go|run|new game|new race|enter|simulate|train|generate|ignite)\b/i;
        const controls = [...document.querySelectorAll(
            'button,[role=button],input[type=button],input[type=submit]')];
        return controls.findIndex(control => control.checkVisibility()
            && !control.disabled && word.test(control.innerText || control.value || ''));
    }"""
    )
    if index < 0:
        return False
    try:
        page.locator("button,[role=button],input[type=button],input[type=submit]").nth(index).click(
            timeout=1000
        )
    except Exception as error:
        LOG.info("Start control was not clickable: %s", error)
        return False
    return True


def _longest_text(page) -> str:
    """Find the passage that a typing game asks for."""
    text = page.evaluate(
        """() => {
        let best = '';
        for (const element of document.querySelectorAll('body *')) {
            if (element.closest('nav,header,footer,button,script,style')) continue;
            const inline = [...element.children].every(child =>
                getComputedStyle(child).display.startsWith('inline'));
            const text = element.innerText || '';
            if (inline && text.length > best.length && element.checkVisibility()) best = text;
        }
        return best;
    }"""
    )
    return " ".join(text.split())


def _enable_sound(page) -> None:
    disabled_sound = page.get_by_role(
        "button",
        name=re.compile(r"^(enable (sound|audio)|unmute( (sound|audio))?|sound off)$", re.I),
    )
    if disabled_sound.count() and disabled_sound.first.is_visible():
        disabled_sound.first.click(timeout=1000)


def _demonstrate(page, tags: set[str], until: float) -> None:
    """Use an app as a viewer would: press start, then type or drive until time runs out."""
    pressed = _click_start(page)
    if "typing" in tags:
        for character in _longest_text(page):
            if time.monotonic() >= until:
                return
            page.keyboard.type(character)
            page.wait_for_timeout(TYPING_DELAY_MS)
    elif "game" in tags:
        if not pressed:
            page.keyboard.press("Enter")
            page.keyboard.press("Space")
        for key in ("ArrowUp", "w"):
            page.keyboard.down(key)
    page.wait_for_timeout(max(0, until - time.monotonic()) * 1000)


def _scroll_down(page, distance: float, seconds: float) -> None:
    """Turn the mouse wheel slowly, so that sticky headers and lazy content behave normally."""
    page.mouse.move(LIVE_WIDTH / 2, LIVE_HEIGHT / 2)
    speed = min(LIVE_SCROLL_SPEED, distance / seconds)
    last, until = time.monotonic(), time.monotonic() + seconds
    while (now := time.monotonic()) < until:
        page.mouse.wheel(0, speed * (now - last))
        last = now
        page.wait_for_timeout(30)


def record_live(
    url: str,
    target: Path,
    tags: set[str],
    *,
    duration: int | None = None,
    include_audio: bool = False,
) -> dict:
    """Open a page and record it from its first paint. Nothing else is saved from the session."""
    from playwright.sync_api import sync_playwright

    from .browser import cdp_url
    from .comparison_browser_audio import BrowserAudio

    size = {"width": LIVE_WIDTH, "height": LIVE_HEIGHT}
    allowed = urlsplit(url)
    action = bool(tags & ACTION_TAGS)
    seconds = duration or (MAX_CLIP_SECONDS if action else IMAGE_SECONDS)
    audio_path = target.with_suffix(".audio.webm")
    info = {}

    def local_navigation(route):
        parsed = urlsplit(route.request.url)
        if route.request.is_navigation_request() and (
            parsed.scheme,
            parsed.hostname,
            parsed.port,
        ) != (allowed.scheme, allowed.hostname, allowed.port):
            route.abort()
        else:
            route.continue_()

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp_url(), timeout=15_000)
        context = browser.new_context(
            viewport=size, device_scale_factor=1, accept_downloads=False, service_workers="block"
        )
        try:
            context.route("**/*", local_navigation)
            audio = BrowserAudio(context) if include_audio else None
            page = context.new_page()
            page.goto(url, wait_until="commit", timeout=15_000)
            until = time.monotonic() + seconds
            page.screencast.start(path=str(target), size=size, fps=FPS, quality=90)
            if audio:
                try:
                    audio.start(page)
                except Exception as error:
                    info["audio_error"] = str(error)
                    audio = None
            page.wait_for_load_state("domcontentloaded", timeout=15_000)
            settle = min(LIVE_SETTLE_SECONDS, max(0, until - time.monotonic()))
            page.wait_for_timeout(settle * 1000)
            hidden = page.evaluate(
                """() => {
                const page = document.scrollingElement;
                let hidden = page ? page.scrollHeight - page.clientHeight : 0;
                for (const element of document.querySelectorAll('body *')) {
                    const style = getComputedStyle(element).overflowY;
                    if ((style === 'auto' || style === 'scroll')
                        && element.clientHeight > innerHeight / 2) {
                        hidden = Math.max(hidden, element.scrollHeight - element.clientHeight);
                    }
                }
                return hidden;
            }"""
            )
            scrolls = not action and hidden >= MIN_SCROLL_PIXELS
            if remaining := max(0, until - time.monotonic()):
                if scrolls:
                    _scroll_down(page, hidden, remaining)
                else:
                    if include_audio and action:
                        try:
                            _enable_sound(page)
                        except Exception as error:
                            LOG.info("Could not enable page sound: %s", error)
                    _demonstrate(page, tags, until)
            page.screencast.stop()
            if audio:
                try:
                    audio.save(page, audio_path)
                except Exception as error:
                    info["audio_error"] = str(error)
        finally:
            context.close()
            browser.close()
    if duration or scrolls or include_audio:
        info["seconds"] = seconds
    else:
        info["seconds"] = max(IMAGE_SECONDS, min(seconds, still_until(target, seconds) + 1))
    return info


def render_segment(
    frame: Path,
    sides: list[dict | None],
    seconds: float,
    target: Path,
    *,
    scroll_seconds: float = IMAGE_SECONDS,
) -> None:
    """Compose one segment: the layout, then each side's media inside its panel."""
    inputs = ["-loop", "1", "-t", f"{seconds:.3f}", "-i", str(frame)]
    filters, last, stream = [], "0:v", 1
    layout = panels(len(sides))
    for index, side in enumerate(sides):
        if side is None:
            continue
        panel = layout[index]
        fit, width, height = fit_filter(
            side["width"],
            side["height"],
            panel=panel,
            video=side["kind"] == "video",
            scroll=side["kind"] == "image",
            seconds=scroll_seconds,
        )
        if side["kind"] == "video":
            inputs += ["-protocol_whitelist", "file", "-t", f"{seconds:.3f}", "-i", side["file"]]
            fit += f",fps={FPS},tpad=stop_mode=clone:stop_duration={seconds:.3f}"
        else:
            inputs += ["-loop", "1", "-t", f"{seconds:.3f}", "-i", side["file"]]
            fit = f"fps={FPS},{fit}"
        filters.append(f"[{stream}:v]{fit}[media{index}]")
        x = panel.left + (panel.width - width) // 2
        y = panel.top + (panel.height - height) // 2
        filters.append(f"[{last}][media{index}]overlay={x}:{y}[stage{index}]")
        last, stream = f"stage{index}", stream + 1
    filters.append(f"[{last}]fps={FPS},format=yuv420p[out]")
    _run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            *inputs,
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[out]",
            "-t",
            f"{seconds:.3f}",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            str(target),
        ]
    )


def join_segments(segments: list[Path], target: Path) -> None:
    listing = target.parent / "segments.txt"
    listing.write_text("".join(f"file '{path.name}'\n" for path in segments))
    _run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-protocol_whitelist",
            "file",
            "-i",
            str(listing),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(target),
        ]
    )


def file_name(labels: list[str]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", " vs ".join(labels).lower()).strip("-")[:80]
    return f"{slug or 'comparison'}.mp4"


def _compact_count(total: int) -> str:
    if total < 1000:
        return str(total)
    # Match the preview's Intl.NumberFormat, including the step from 999.95K to 1M.
    for power, suffix in enumerate(("K", "M", "B", "T"), start=1):
        scale = 1000**power
        tenths = (10 * total + scale // 2) // scale
        if tenths < 10_000 or suffix == "T":
            break
    return f"{tenths / 10:.1f}".removesuffix(".0") + suffix


def token_label(usage: dict) -> str:
    total = normalize_usage(usage)["total_tokens"]
    if total is None:
        return "Tokens unknown"
    partial = "partial" in str(usage.get("coverage", ""))
    unit = "token" if total == 1 and not partial else "tokens"
    return f"{_compact_count(total)}{'+' if partial else ''} {unit}"


class ComparisonVideos:
    """Queue one render at a time and keep each job's record and video on disk."""

    def __init__(
        self,
        store,
        resolve_media: Callable[[str, str, str], Path],
        artifact_origin: str,
        open_live: Callable,
        frames: Callable[[list[str], Path], list[Path]] = render_frames,
        record: Callable[..., dict] = record_live,
        *,
        accounting_view: Callable[[dict], dict] | None = None,
    ):
        self.store = store
        self.directory = store.data / "comparison-videos"
        self.resolve_media = resolve_media
        self.artifact_origin = artifact_origin
        self.open_live = open_live
        self.frames = frames
        self.record = record
        self.accounting_view = accounting_view
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hardcase-video")
        for job in self.jobs():
            if job["status"] in ACTIVE_JOB_STATUSES:
                self._save({**job, "status": "failed", "error": "The server restarted first"})

    def _save(self, job: dict) -> dict:
        path = self.directory / job["id"] / "job.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(job, indent=2) + "\n")
        return job

    def jobs(self) -> list[dict]:
        if not self.directory.is_dir():
            return []
        records = [json.loads(path.read_text()) for path in self.directory.glob("*/job.json")]
        return sorted(records, key=lambda job: job["created_at"], reverse=True)

    def submit(self, request: dict) -> dict:
        count = len(request["labels"])
        if not 2 <= count <= MAX_VIDEO_MODELS:
            raise ValueError(f"Choose 2 to {MAX_VIDEO_MODELS} models")
        has_prices = False
        for segment in request["segments"]:
            if len(segment["sides"]) != count:
                raise ValueError("Each case needs one output slot per model")
            self.store.case(segment["case_id"])
            for side in segment["sides"]:
                if side.get("run_id"):
                    has_prices = has_prices or bool(side.get("price"))
                    run = self.store.run(side["run_id"])
                    if run["case_id"] != segment["case_id"]:
                        raise ValueError(f"Run {run['id']} does not belong to {segment['case_id']}")
                    if Path(side["path"]).suffix.lower() not in (
                        VIDEO_SUFFIXES | IMAGE_SUFFIXES | {PDF_SUFFIX}
                    ):
                        raise ValueError(f"Unsupported media file: {side['path']}")
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise ValueError("Install ffmpeg to render comparison videos")
        created = datetime.now(UTC)
        job_id = f"{created:%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
        name = file_name(request["labels"])
        metric = request.get("metric") or ("cost" if has_prices else "none")
        job = self._save(
            {
                "id": job_id,
                "status": "queued",
                "created_at": created.isoformat(),
                "labels": request["labels"],
                "metric": metric,
                "show_price": metric == "cost" and has_prices,
                "cases": [row["case_id"] for row in request["segments"]],
                "segments_done": 0,
                "segments_total": len(request["segments"]),
                "stage": "queued",
                "start_apps": bool(request.get("start_apps")),
                "segment_seconds": request.get("segment_seconds"),
                "show_runtime": bool(request.get("show_runtime")),
                "include_audio": bool(request.get("include_audio")),
                "refresh_recordings": bool(request.get("refresh_recordings")),
                "notes": [],
                "url": f"{self.artifact_origin}/comparison-videos/{job_id}/{name}",
                "file_name": name,
                "error": None,
            }
        )
        self.executor.submit(self._render, job, request)
        return job

    def _live(
        self,
        side: dict,
        case: dict,
        start_apps: bool,
        work: Path,
        *,
        duration: int | None = None,
        include_audio: bool = False,
        refresh: bool = False,
    ) -> dict | None:
        """Record a run's real page once, and reuse the recording for later videos."""
        if is_restricted(case) or (
            side["path"].startswith("workspace/")
            and Path(side["path"]).suffix.lower() in VIDEO_SUFFIXES
        ):
            return None
        directory = self.directory / "recordings"
        key = side["run_id"]
        if duration:
            key += f".{duration}s"
        if include_audio:
            key += ".with-audio"
        clip = directory / f"{key}.webm"
        details = directory / f"{key}.json"
        cached_audio = clip.with_suffix(".audio.webm")
        if refresh or not (clip.is_file() and details.is_file()):
            with self.open_live(side["run_id"], start_apps) as url:
                if url is None:
                    return None
                recording = work / f"{key}.webm"
                options = {"duration": duration, "include_audio": include_audio}
                info = self.record(
                    url,
                    recording,
                    set(case.get("tags") or []),
                    **{name: value for name, value in options.items() if value},
                )
            audio = recording.with_suffix(".audio.webm")
            if info.get("audio_error"):
                return {"kind": "video", "file": str(recording), **probe(recording), **info}
            directory.mkdir(parents=True, exist_ok=True)
            recording.replace(clip)
            if audio.is_file():
                audio.replace(cached_audio)
            else:
                cached_audio.unlink(missing_ok=True)
            atomic_write(details, json.dumps(info) + "\n")
        return {
            "kind": "video",
            "file": str(clip),
            "audio_file": str(cached_audio) if include_audio and cached_audio.is_file() else None,
            **probe(clip),
            **json.loads(details.read_text()),
        }

    def _saved(self, side: dict, directory: Path, name: str, *, keep_timing: bool = False) -> dict:
        """Prepare saved media. Stills become one decoded frame in a known format."""
        source = self.resolve_media(side["run_id"], *media_group(side["path"]))
        suffix = source.suffix.lower()
        if suffix in VIDEO_SUFFIXES:
            info = probe(source)
            own = not side["path"].startswith("evidence/")
            seconds = info["seconds"]
            if not own and not keep_timing:
                seconds = max(
                    IMAGE_SECONDS, still_until(source, min(seconds, MAX_CLIP_SECONDS)) + 1
                )
            return {
                "kind": "video",
                "file": str(source),
                **info,
                "seconds": seconds,
                "own": own,
            }
        still = directory / f"{name}.png"
        if suffix == PDF_SUFFIX:
            stack_pdf_pages(source, still)
        elif suffix == ".svg":
            rasterize_svg(source, still)
        else:
            _run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file",
                    "-i",
                    str(source),
                    "-frames:v",
                    "1",
                    str(still),
                ]
            )
        return {"kind": "image", "file": str(still), **probe(still)}

    def _side(
        self,
        side: dict,
        case: dict,
        start_apps: bool,
        directory: Path,
        name: str,
        notes: list[str],
        *,
        duration: int | None = None,
        include_audio: bool = False,
        refresh: bool = False,
    ) -> dict | None:
        """Prefer the real page. When it cannot be recorded, use what the run saved."""
        if not side.get("run_id"):
            return None
        try:
            live = self._live(
                side,
                case,
                start_apps,
                directory,
                duration=duration,
                include_audio=include_audio,
                refresh=refresh,
            )
        except Exception as error:
            LOG.warning("Live recording of %s failed: %s", side["run_id"], error)
            notes.append(f"{case['title']}: used saved output for {side['run_id']}: {error}"[:300])
            live = None
        if live and live.get("audio_error"):
            notes.append(
                f"{case['title']}: could not record audio for {side['run_id']}: {live['audio_error']}"[
                    :300
                ]
            )
        return live or self._saved(
            side, directory, name, keep_timing=bool(duration or include_audio)
        )

    def _frame(self, job: dict, row: dict, title: str) -> str:
        metrics, runtimes = [], []
        for side in row["sides"]:
            run_id = side.get("run_id")
            run = {}
            if run_id and (job["show_runtime"] or job["metric"] == "tokens"):
                run = self.store.run(run_id)
            runtimes.append(run.get("duration_seconds") if job["show_runtime"] else None)
            if run_id and job["metric"] == "tokens":
                if self.accounting_view:
                    run = self.accounting_view(run)
                metrics.append(token_label(run.get("usage") or {}))
            else:
                metrics.append(side.get("price") if run_id and job["show_price"] else None)
        missing = [not side.get("run_id") for side in row["sides"]]
        return frame_html(title, job["labels"], metrics, missing, runtimes)

    def _render(self, job: dict, request: dict) -> None:
        job = self._save({**job, "status": "running", "stage": "recording"})
        target = self.directory / job["id"] / job["file_name"]
        try:
            with tempfile.TemporaryDirectory(dir=target.parent, prefix="work-") as work:
                directory = Path(work)
                notes: list[str] = []
                prepared = []
                duration = job["segment_seconds"]
                include_audio = job["include_audio"]
                for index, row in enumerate(request["segments"]):
                    case = self.store.case(row["case_id"])
                    try:
                        sides = [
                            self._side(
                                side,
                                case,
                                job["start_apps"],
                                directory,
                                f"still-{index:03}-{position}",
                                notes,
                                duration=duration,
                                include_audio=include_audio,
                                refresh=job["refresh_recordings"],
                            )
                            for position, side in enumerate(row["sides"])
                        ]
                    except (OSError, ValueError, RuntimeError, KeyError) as error:
                        raise RuntimeError(f"{row['case_id']}: {error}") from error
                    prepared.append((row, case, sides))
                    job = self._save({**job, "segments_done": index + 1, "notes": notes})
                job = self._save({**job, "stage": "composing", "segments_done": 0})
                frames = self.frames(
                    [self._frame(job, row, case["title"]) for row, case, _ in prepared],
                    directory,
                )
                segments = []
                total = 0.0
                has_audio = False
                tracks = (
                    [directory / f"audio-{index}.raw" for index in range(1 + len(job["labels"]))]
                    if include_audio
                    else []
                )
                with ExitStack() as stack:
                    streams = tuple(stack.enter_context(path.open("wb")) for path in tracks)
                    for index, (row, _, sides) in enumerate(prepared):
                        try:
                            seconds = duration or segment_seconds(sides)
                            if include_audio:
                                seconds = max(1, round(seconds * FPS)) / FPS
                            segment = directory / f"segment-{index:03}.mp4"
                            render_segment(
                                frames[index],
                                sides,
                                seconds,
                                segment,
                                scroll_seconds=duration or IMAGE_SECONDS,
                            )
                            if include_audio:
                                has_audio = (
                                    write_segment_audio(sides, seconds, streams) or has_audio
                                )
                        except (OSError, ValueError, RuntimeError, KeyError) as error:
                            raise RuntimeError(f"{row['case_id']}: {error}") from error
                        segments.append(segment)
                        total += seconds
                        job = self._save({**job, "segments_done": index + 1})
                joined = directory / "joined.mp4"
                join_segments(segments, joined)
                if has_audio:
                    with_audio = directory / "with-audio.mp4"
                    mux_audio(joined, tracks, request["labels"], with_audio)
                    joined = with_audio
                joined.replace(target)
            self._save(
                {
                    **job,
                    "status": "completed",
                    "duration_seconds": round(total, 1),
                    "has_audio": has_audio,
                }
            )
        except Exception as error:
            LOG.exception("Comparison video %s failed", job["id"])
            self._save({**job, "status": "failed", "error": str(error)[:1000]})

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)
