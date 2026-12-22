"""Bounded, finalized browser video evidence. No generated motion or overlays."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

from .artifacts import read_artifact

MAX_VIDEO_SECONDS = 30.0
MAX_VIDEO_BYTES = 32 * 1024 * 1024
MAX_FRAME_SAMPLES = 300
MAX_DECODED_FRAMES = 2048
VIDEO_SIZE = {"width": 1440, "height": 1000}
WINDOW_TOLERANCE_SECONDS = 0.15
DECODE_TIMELINE_TOLERANCE_SECONDS = 0.02


def video_seconds(value) -> float:
    """Zero disables recording; nonzero durations must be finite and bounded."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (value != 0 and not 1 <= value <= MAX_VIDEO_SECONDS)
        or not math.isfinite(value)
    ):
        raise ValueError("video_seconds must be 0 or a finite number between 1 and 30")
    return float(value)


# One decoder thread reads a 20-second clip in a few seconds on an idle machine. With 15 seconds,
# every clip failed verification while other jobs kept the machine busy.
FRAME_DECODE_TIMEOUT_SECONDS = 60


def _run_media(command: list[str], data: bytes, *, timeout: float):
    # A seekable, owned stdin file avoids Python's blocking pipe-write path.
    # In particular, an early-exiting decoder must not defeat communicate's
    # timeout while Python is still writing a large input buffer.
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        return subprocess.run(
            command, stdin=source, capture_output=True, timeout=timeout, check=False
        )


def _probe_webm(path: Path) -> dict:
    """Probe bounded copied bytes, without granting ffprobe network access."""
    data, _ = read_artifact(path.parent, path.name, limit=MAX_VIDEO_BYTES)
    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        raise ValueError("Recording is not a nonempty WebM container")
    executable = shutil.which("ffprobe")
    if not executable:
        raise RuntimeError("ffprobe is unavailable; finalized video could not be verified")
    probe = _run_media(
        [
            executable,
            "-v",
            "error",
            "-protocol_whitelist",
            "pipe",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_type,codec_name,width,height:format=duration,format_name",
            "-of",
            "json",
            "-i",
            "pipe:0",
        ],
        data,
        timeout=10,
    )
    if probe.returncode or probe.stderr.strip():
        detail = probe.stderr.decode("utf-8", errors="replace")[-2000:]
        raise ValueError(f"Finalized video validation failed: {detail}")
    information = json.loads(probe.stdout)
    streams = information.get("streams") or []
    format_info = information.get("format") or {}
    if not streams or "webm" not in str(format_info.get("format_name", "")):
        raise ValueError("Recording has no readable WebM video stream")
    stream = streams[0]
    duration = float(format_info.get("duration", 0))
    width, height = stream.get("width", 0), stream.get("height", 0)
    if (
        stream.get("codec_type") != "video"
        or stream.get("codec_name") not in {"vp8", "vp9", "av1"}
        or not isinstance(width, int)
        or not isinstance(height, int)
        or not 0 < width <= VIDEO_SIZE["width"]
        or not 0 < height <= VIDEO_SIZE["height"]
        or not math.isfinite(duration)
        or duration <= 0
    ):
        raise ValueError(
            "Recording has invalid dimensions, codec, or an incomplete duration "
            f"(native duration {duration!r}s)"
        )
    return {
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "duration_seconds": duration,
        "width": width,
        "height": height,
        "codec": stream["codec_name"],
    }


def inspect_webm(path: Path, requested_seconds: float) -> dict:
    """Validate finalized media. Existing callers may include encoding overhead."""
    result = _probe_webm(path)
    duration = result["duration_seconds"]
    if (
        not max(0.1, requested_seconds - 1)
        <= duration
        <= min(MAX_VIDEO_SECONDS, requested_seconds + 2)
    ):
        raise ValueError(
            "Recording has an incomplete duration or an overlong duration "
            f"({duration:.3f}s; expected approximately {requested_seconds:.3f}s)"
        )
    return result


def _finalize_window(path: Path, seconds: float) -> dict:
    """Trim only native excess tail packets. Never pad or invent missing frames."""
    native = _probe_webm(path)
    duration = native["duration_seconds"]
    if duration < seconds - WINDOW_TOLERANCE_SECONDS:
        raise ValueError(
            f"Native recording is too short ({duration:.3f}s for {seconds:.3f}s); "
            "missing footage is not padded"
        )
    result = {
        "native_recording": native,
        "duration_policy": "native_within_requested_window",
        "trimmed_tail_seconds": 0.0,
        "synthetic_frames_added": False,
    }
    finalized = native
    if duration > seconds + 0.04 or duration > MAX_VIDEO_SECONDS:
        executable = shutil.which("ffmpeg")
        if not executable:
            raise RuntimeError("ffmpeg is unavailable; excess native video tail was not trimmed")
        data, _ = read_artifact(path.parent, path.name, limit=MAX_VIDEO_BYTES)
        if hashlib.sha256(data).hexdigest() != native["sha256"]:
            raise ValueError("Native recording changed before window finalization")
        with tempfile.NamedTemporaryFile(
            prefix=".capture-window-", suffix=".webm", dir=path.parent, delete=False
        ) as temporary:
            trimmed_path = Path(temporary.name)
        try:
            trimmed = _run_media(
                [
                    executable,
                    "-v",
                    "error",
                    "-nostdin",
                    "-protocol_whitelist",
                    "pipe",
                    "-i",
                    "pipe:0",
                    "-map",
                    "0:v:0",
                    "-an",
                    "-c:v",
                    "copy",
                    "-t",
                    f"{seconds:.6f}",
                    "-fs",
                    str(MAX_VIDEO_BYTES),
                    "-f",
                    "webm",
                    "-y",
                    str(trimmed_path),
                ],
                data,
                timeout=15,
            )
            if trimmed.returncode or trimmed.stderr.strip():
                detail = trimmed.stderr.decode("utf-8", errors="replace")[-2000:]
                raise ValueError(f"Native video window trim failed: {detail}")
            finalized = _probe_webm(trimmed_path)
            if (
                abs(finalized["duration_seconds"] - seconds) > WINDOW_TOLERANCE_SECONDS
                or finalized["duration_seconds"] > MAX_VIDEO_SECONDS
                or any(finalized[key] != native[key] for key in ("codec", "width", "height"))
            ):
                raise ValueError("Stream-copy trim did not produce the requested video window")
            # Only this newly created capture is replaced, before it is archived.
            current, _ = read_artifact(path.parent, path.name, limit=MAX_VIDEO_BYTES)
            if hashlib.sha256(current).hexdigest() != native["sha256"]:
                raise ValueError("Native recording changed during window finalization")
            trimmed_path.replace(path)
            result.update(
                duration_policy="stream_copy_trim_native_excess_tail",
                trimmed_tail_seconds=duration - finalized["duration_seconds"],
            )
        finally:
            trimmed_path.unlink(missing_ok=True)
    result.update(finalized)
    return result


def _sample_video_frames(path: Path, expected_seconds: float) -> dict:
    """Require complete decoded coverage; retain only bounded hash samples."""
    data, _ = read_artifact(path.parent, path.name, limit=MAX_VIDEO_BYTES)
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("ffmpeg is unavailable; video frames could not be decoded")
    decoded = _run_media(
        [
            executable,
            "-v",
            "warning",
            "-nostdin",
            "-xerror",
            "-err_detect",
            "explode",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "pipe",
            "-i",
            "pipe:0",
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            "scale=160:-2,format=rgb24",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(MAX_DECODED_FRAMES),
            "-f",
            "framehash",
            "-hash",
            "sha256",
            "pipe:1",
        ],
        data,
        timeout=FRAME_DECODE_TIMEOUT_SECONDS,
    )
    if decoded.returncode or decoded.stderr.strip():
        detail = decoded.stderr.decode("utf-8", errors="replace")[-2000:]
        raise ValueError(f"Finalized video frame decoding failed: {detail}")
    if len(decoded.stdout) > MAX_DECODED_FRAMES * 256 + 4096:
        raise ValueError("Decoded frame report exceeded its bound")
    time_base = None
    frames = []
    for line in decoded.stdout.decode("ascii").splitlines():
        if line.startswith("#tb 0:"):
            time_base = Fraction(line.split(":", 1)[1].strip())
        elif line and not line.startswith("#"):
            columns = [value.strip() for value in line.split(",")]
            if len(columns) != 6:
                raise ValueError("Malformed decoded frame report")
            stream, _, pts, duration, size = map(int, columns[:5])
            digest = columns[5]
            if (
                stream != 0
                or pts < 0
                or duration <= 0
                or size <= 0
                or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)
            ):
                raise ValueError("Invalid decoded frame timing or hash")
            frames.append((pts, duration, digest))
    # Reaching the decoder limit is not proof of EOF. Fail closed rather than
    # accept a capped prefix or trust the WebM header's advertised duration.
    if time_base is None or not 0 < time_base <= 1 or not 1 <= len(frames) < MAX_DECODED_FRAMES:
        raise ValueError("Finalized video has no complete bounded decoded frame report")
    samples = []
    first_start = float(frames[0][0] * time_base)
    previous_start = previous_end = first_start
    maximum_gap = 0.0
    next_sample = first_start
    for pts, duration, digest in frames:
        start, end = float(pts * time_base), float((pts + duration) * time_base)
        if start < previous_start or end <= start:
            raise ValueError("Non-monotonic decoded frame coverage")
        maximum_gap = max(maximum_gap, start - previous_end)
        previous_start, previous_end = start, end
        if start + 1e-9 >= next_sample and len(samples) < MAX_FRAME_SAMPLES:
            samples.append(digest)
            next_sample = first_start + len(samples) * 0.5
    if (
        first_start > DECODE_TIMELINE_TOLERANCE_SECONDS
        or maximum_gap > DECODE_TIMELINE_TOLERANCE_SECONDS
        or abs(previous_end - expected_seconds) > DECODE_TIMELINE_TOLERANCE_SECONDS
    ):
        raise ValueError(
            "Incomplete decoded coverage "
            f"({first_start:.3f}s..{previous_end:.3f}s, largest gap {maximum_gap:.3f}s; "
            f"expected {expected_seconds:.3f}s)"
        )
    return {
        "frame_observation_source": "post_finalize_decode_2fps_scaled_rgb_sha256",
        "frame_observation_caveat": "Decoded differences may include compression noise; not a task-quality or motion claim.",
        "decoded_frame_count": len(frames),
        "decoded_start_seconds": first_start,
        "decoded_end_seconds": previous_end,
        "decoded_maximum_gap_seconds": maximum_gap,
        "decoder_diagnostics": "none",
        "sampled_frames": len(samples),
        "distinct_sampled_frames": len(set(samples)),
        "frame_sampling_truncated": len(samples) == MAX_FRAME_SAMPLES,
        "first_sample_sha256": samples[0],
        "last_sample_sha256": samples[-1],
    }


def record_page_video(page, target: Path, seconds: float) -> dict:
    """Record the settled viewport and finalize before reporting usable evidence."""
    seconds = video_seconds(seconds)
    if not seconds:
        raise ValueError("record_page_video requires a positive video_seconds value")
    result = {
        "status": "failed",
        "scope": "passive_browser_screencast",
        "requested_seconds": seconds,
        "frame_sample_limit": MAX_FRAME_SAMPLES,
    }
    if target.exists() or target.is_symlink():
        result["error"] = "Refusing to overwrite an existing video path"
        return result
    failures = []
    recording = None
    started = None

    try:
        recording = page.screencast
        result["started_at"] = datetime.now(UTC).isoformat()
        # on_frame sends every JPEG through Python IPC, with per-frame ACKs.
        # Record inside Playwright's driver and inspect the saved bytes instead.
        recording.start(path=str(target), size=VIDEO_SIZE)
        started = time.monotonic()
        # Pump Playwright events while the page's own animations run. Do not add
        # interactions, presentation overlays, or synthetic animation.
        page.wait_for_timeout(seconds * 1000)
        result["observed_window_seconds"] = time.monotonic() - started
    except Exception as exc:
        failures.append(f"{type(exc).__name__}: {exc}"[-2000:])
    finally:
        if recording is not None:
            try:
                recording.stop()
            except Exception as exc:
                failures.append(f"Video finalization failed: {type(exc).__name__}: {exc}"[-2000:])
        result["finished_at"] = datetime.now(UTC).isoformat()
    if not failures:
        try:
            result.update(_finalize_window(target, seconds))
            result.update(_sample_video_frames(target, result["duration_seconds"]), status="passed")
            return result
        except Exception as exc:
            failures.append(f"Video verification failed: {type(exc).__name__}: {exc}"[-2000:])
    # This path did not exist before our attempt. Never retain an unfinished
    # recording as usable evidence, and never remove a preexisting file.
    try:
        target.unlink(missing_ok=True)
        result["cleanup_complete"] = True
    except OSError as exc:
        failures.append(f"Video cleanup failed: {type(exc).__name__}: {exc}"[-2000:])
        result["cleanup_complete"] = False
    result["error"] = "; ".join(failures)[-8000:]
    return result
