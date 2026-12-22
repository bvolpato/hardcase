"""Keep source audio aligned with the comparison video."""

from __future__ import annotations

import subprocess
import sys
from array import array
from pathlib import Path
from typing import BinaryIO

SAMPLE_RATE = 48_000
CHANNELS = 2
FADE_SAMPLES = SAMPLE_RATE // 25
FILE_INPUT = ["-protocol_whitelist", "file"]
RAW_INPUT = ["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS)]


def _run(program: str, *args: str) -> bytes:
    result = subprocess.run(
        [program, "-v", "error", *args], capture_output=True, timeout=300, check=False
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip()[-500:])
    return result.stdout


def _source_audio(side: dict | None, frames: int) -> array | None:
    if not side or side["kind"] != "video":
        return None
    path = side.get("audio_file") or side["file"]
    stream = _run(
        "ffprobe",
        *FILE_INPUT,
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        str(path),
    )
    if not stream.strip():
        return None

    filters = [f"aresample={SAMPLE_RATE}:first_pts=0"]
    offset = round(side.get("audio_offset", 0) * SAMPLE_RATE)
    if offset > 0:
        filters.append(f"adelay={offset}S:all=1")
    elif offset < 0:
        filters.append(f"atrim=start_sample={-offset}")
    fade = min(frames // 2, FADE_SAMPLES)
    filters.extend(
        [
            f"apad=whole_len={frames}",
            f"atrim=end_sample={frames}",
            f"afade=t=in:ss=0:ns={fade}",
            f"afade=t=out:ss={frames - fade}:ns={fade}",
        ]
    )
    payload = _run(
        "ffmpeg",
        "-nostdin",
        *FILE_INPUT,
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-af",
        ",".join(filters),
        *RAW_INPUT,
        "-c:a",
        "pcm_s16le",
        "-",
    )
    samples = array("h")
    samples.frombytes(payload)
    if len(samples) != frames * CHANNELS:
        raise RuntimeError(f"Unexpected audio length in {Path(path).name}")
    if sys.byteorder == "big":
        samples.byteswap()
    return samples if any(samples) else None


def _sequential(sources: list[array], frames: int) -> array:
    """Give each narrator an equal turn at the matching point in the video."""
    mixed = array("h")
    count = len(sources)
    fade = min(frames // count // 2, FADE_SAMPLES)
    for position, source in enumerate(sources):
        cut = frames * position // count
        end = frames * (position + 1) // count
        mixed.extend(source[cut * CHANNELS : end * CHANNELS])
        if not cut:
            continue
        for index in range(fade):
            before = (cut - fade + index) * CHANNELS
            after = (cut + index) * CHANNELS
            for channel in range(CHANNELS):
                mixed[before + channel] = round(mixed[before + channel] * (1 - index / fade))
                mixed[after + channel] = round(mixed[after + channel] * index / fade)
    return mixed


def _panned(sources: dict[int, array], frames: int, columns: int) -> array:
    """Pan each source toward its column. Limit the combined gain to one per channel."""
    left_gains = (0.8, 0.5, 0.2) if columns == 3 else (0.8, 0.2)
    weights = [left_gains[position % columns] for position in sources]
    left_total = sum(weights)
    scale = max(left_total, len(weights) - left_total)
    inputs = [
        (source, weight / scale, (1 - weight) / scale)
        for source, weight in zip(sources.values(), weights, strict=True)
    ]
    mixed = array("h")
    for index in range(0, frames * CHANNELS, CHANNELS):
        left = right = 0.0
        for source, left_gain, right_gain in inputs:
            sample = (source[index] + source[index + 1]) / 2
            left += left_gain * sample
            right += right_gain * sample
        mixed.append(round(left))
        mixed.append(round(right))
    return mixed


def write_segment_audio(
    sides: list[dict | None], seconds: float, tracks: tuple[BinaryIO, ...]
) -> bool:
    """Write a mix and one track per model. Return true when any model has sound."""
    frames = round(seconds * SAMPLE_RATE)
    sources = [_source_audio(side, frames) for side in sides]
    audible = {index: source for index, source in enumerate(sources) if source is not None}
    silence = bytes(frames * CHANNELS * 2)
    if len(audible) <= 1:
        mixed = next(iter(audible.values()), None)
    elif all((sides[index] or {}).get("own") for index in audible):
        mixed = _sequential(list(audible.values()), frames)
    else:
        mixed = _panned(audible, frames, 3 if len(sides) == 3 else 2)
    for track, samples in zip(tracks, (mixed, *sources), strict=True):
        if samples is None:
            track.write(silence)
        elif sys.byteorder == "little":
            track.write(samples.tobytes())
        else:
            little_endian = samples[:]
            little_endian.byteswap()
            track.write(little_endian.tobytes())
    return bool(audible)


def mux_audio(video: Path, tracks: list[Path], labels: list[str], target: Path) -> None:
    """Add the default mix and the selectable model tracks to the joined video."""
    args = ["-nostdin", "-y", *FILE_INPUT, "-i", str(video)]
    for track in tracks:
        args.extend([*FILE_INPUT, *RAW_INPUT, "-i", str(track)])
    args.extend(["-map", "0:v:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k"])
    for index, label in enumerate(["Comparison mix", *labels]):
        args.extend(
            [
                "-map",
                f"{index + 1}:a:0",
                f"-metadata:s:a:{index}",
                f"handler_name={label}",
                f"-disposition:a:{index}",
                "0" if index else "default",
            ]
        )
    _run("ffmpeg", *args, "-movflags", "+faststart", str(target))
