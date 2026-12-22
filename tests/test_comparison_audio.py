from __future__ import annotations

import io
import json
import shutil
import struct
import subprocess

import pytest

from hc.comparison_audio import SAMPLE_RATE, mux_audio, write_segment_audio

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is unavailable"
)


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args], check=True)


def sample(track, time, channel=0):
    offset = 4 * round(time * SAMPLE_RATE) + 2 * channel
    return struct.unpack_from("<h", track.getvalue(), offset)[0]


def test_source_audio_is_aligned_and_narrators_do_not_overlap(tmp_path):
    seconds = 0.8
    frames = round(seconds * SAMPLE_RATE)
    left, right, silent = (tmp_path / f"{name}.wav" for name in ("left", "right", "silent"))
    for path, value in [(left, 0.1), (right, -0.2), (silent, 0)]:
        ffmpeg("-f", "lavfi", "-i", f"aevalsrc={value}:s={SAMPLE_RATE}:d=0.7", str(path))
    sides = [{"kind": "video", "file": str(path), "own": True} for path in (left, right)]
    tracks = (io.BytesIO(), io.BytesIO(), io.BytesIO())
    assert write_segment_audio(sides, seconds, tracks)
    assert all(track.tell() == frames * 4 for track in tracks)

    mix, left_only, right_only = tracks
    assert sample(mix, 0.2) == sample(left_only, 0.2) > 2000
    assert sample(mix, 0.6) == sample(right_only, 0.6) < -4000
    assert sample(mix, 0.4) == 0
    assert sample(mix, 0.75) == 0

    tracks = (io.BytesIO(), io.BytesIO(), io.BytesIO())
    assert write_segment_audio(
        [sides[0], {"kind": "video", "file": str(right), "audio_offset": 0.2}], seconds, tracks
    )
    mix, _, right_only = tracks
    assert sample(right_only, 0.1) == 0
    assert sample(right_only, 0.6) < -4000
    assert sample(mix, 0.6, 0) > 0 > sample(mix, 0.6, 1)

    tracks = (io.BytesIO(), io.BytesIO(), io.BytesIO())
    assert not write_segment_audio([{"kind": "video", "file": str(silent)}, None], seconds, tracks)
    assert all(track.getvalue() == bytes(frames * 4) for track in tracks)


def test_mix_skips_missing_narrators_and_keeps_their_track_positions(tmp_path):
    sides = []
    for i, value in enumerate((0.1, 0.3, -0.2)):
        path = tmp_path / f"{i}.wav"
        ffmpeg("-f", "lavfi", "-i", f"aevalsrc={value}:s={SAMPLE_RATE}:d=0.6", str(path))
        sides.append({"kind": "video", "file": str(path), "own": True})
    tracks = tuple(io.BytesIO() for _ in range(5))
    assert write_segment_audio([sides[0], None, *sides[1:]], 0.6, tracks)
    mix, first, missing, third, fourth = tracks
    assert missing.getvalue() == bytes(round(0.6 * SAMPLE_RATE) * 4)
    assert sample(mix, 0.1) == sample(first, 0.1) > 0
    assert sample(mix, 0.3) == sample(third, 0.3) > sample(first, 0.3)
    assert sample(mix, 0.5) == sample(fourth, 0.5) < 0
    assert sample(mix, 0.2) == sample(mix, 0.4) == 0

    tracks = tuple(io.BytesIO() for _ in range(4))
    assert write_segment_audio([{**side, "own": False} for side in sides], 0.6, tracks)
    assert sample(tracks[0], 0.3, 0) > sample(tracks[0], 0.3, 1) > 0

    tracks = tuple(io.BytesIO() for _ in range(5))
    page = {**sides[1], "own": False}
    assert write_segment_audio([page, None, page, None], 0.6, tracks)
    assert sample(tracks[0], 0.3, 0) == sample(tracks[1], 0.3) > sample(tracks[0], 0.3, 1)


@pytest.mark.parametrize("labels", [["Left", "Right"], ["A", "B", "C", "D"]])
def test_mux_preserves_video_and_names_audio_tracks(tmp_path, labels):
    film, target = tmp_path / "film.mp4", tmp_path / "with-audio.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=30:d=1", "-c:v", "libx264", str(film))
    tracks = [tmp_path / f"track-{index}.raw" for index in range(len(labels) + 1)]
    for track in tracks:
        track.write_bytes(bytes(SAMPLE_RATE * 4))

    mux_audio(film, tracks, labels, target)
    result = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(target)]
    )
    video, *audio = json.loads(result)["streams"]
    assert video["codec_name"] == "h264" and video["nb_frames"] == "30"
    assert [stream["tags"]["handler_name"] for stream in audio] == ["Comparison mix", *labels]
    assert [stream["disposition"]["default"] for stream in audio] == [1] + [0] * len(labels)
    assert all(
        stream["codec_name"] == "aac" and stream["duration"] == "1.000000" for stream in audio
    )
