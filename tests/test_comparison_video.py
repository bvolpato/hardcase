from __future__ import annotations

import json
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hc import comparison_video as video
from hc.server import make_app, make_artifact_app
from hc.store import Store

ORIGIN = "http://127.0.0.1:8420"
CASE = "---\nid: example\ntitle: Example <case>\ntimeout_seconds: 60\n---\n\nBuild it.\n"
ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is unavailable"
)


def make_media(path: Path, source: str, *options: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", source, *options, path],
        check=True,
    )


def seconds_of(path: Path) -> float:
    return video.probe(path)["seconds"]


@contextmanager
def no_live_page(_run_id, _start_apps):
    yield None


def fake_frames(pages: list[str], directory: Path) -> list[Path]:
    paths = []
    for index, _ in enumerate(pages):
        path = directory / f"frame-{index}.png"
        make_media(path, f"color=c=gray:s={video.WIDTH}x{video.HEIGHT}", "-frames:v", "1")
        paths.append(path)
    return paths


@pytest.fixture
def store(tmp_path):
    (tmp_path / "cases").mkdir()
    (tmp_path / "cases" / "example.md").write_text(CASE)
    (tmp_path / "profiles.yaml").write_text("profiles: []\npricing: {}\n")
    (tmp_path / "suites.yaml").write_text("all: '*'\n")
    return Store(tmp_path, tmp_path / "data")


def add_run(store, run_id: str, status="completed") -> Path:
    store.save_run({"id": run_id, "case_id": "example", "model": "m", "status": status})
    return store.run_dir(run_id)


@pytest.mark.parametrize(
    ("sides", "seconds"),
    [
        ([{"kind": "image", "seconds": 5}, {"kind": "image", "seconds": 5}], 5.0),
        ([{"kind": "image", "seconds": 5}, None], 5.0),
        ([{"kind": "video", "seconds": 8}, {"kind": "image", "seconds": 5}], 8.0),
        ([{"kind": "video", "seconds": 3}, {"kind": "video", "seconds": 9}], 9.0),
        ([{"kind": "video", "seconds": 90}, {"kind": "image", "seconds": 5}], 15.0),
    ],
)
def test_segment_length_follows_the_longest_clip_up_to_the_cap(sides, seconds):
    assert video.segment_seconds(sides) == seconds


def test_media_fits_its_panel_and_only_wide_pages_scroll():
    assert video.fit_filter(1440, 1000)[1:] == (930, 644)
    fit, width, height = video.fit_filter(1440, 6000)
    assert "crop" in fit and (width, height) == (video.PANEL_WIDTH, video.PANEL_HEIGHT)
    assert "*max(0,t-" in video.fit_filter(1440, 6000, scroll=True)[0] and "t-" not in fit
    fit, width, height = video.fit_filter(390, 844)
    assert "crop" not in fit and height <= video.PANEL_HEIGHT and width % 2 == 0


def test_frame_escapes_every_typed_value_and_hides_an_absent_price():
    page = video.frame_html("<t>", ["<a>", "b&c"], ["Est. $1", None], [False, True])
    assert "<t>" not in page and "<a>" not in page and "&lt;a&gt;" in page and "b&amp;c" in page
    assert "Est. $1" in page and page.count("<span>") == 1 and "No saved output" in page


def api(store) -> tuple[TestClient, str]:
    client = TestClient(make_app(store, manage_runner=False), base_url=ORIGIN)
    token = client.get("/api/session").json()["token"]
    return client, token


def post(client, token, payload):
    return client.post("/api/comparison-videos", json=payload, headers={"X-Hardcase-Token": token})


def request_body(left, right):
    return {
        "labels": ["Model A", "Model B"],
        "segments": [{"case_id": "example", "sides": [left, right]}],
    }


BLANK = {"run_id": None, "path": None, "price": None}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({**request_body(BLANK, BLANK), "labels": [" ", "Model B"]}, 400),
        ({**request_body(BLANK, BLANK), "metric": "speed"}, 422),
        ({**request_body(BLANK, BLANK), "labels": ["a", "b", "c", "d", "e"]}, 422),
        (
            {
                **request_body({"run_id": "r", "path": "workspace/film.mp4"}, BLANK),
                "labels": ["a", "b", "c"],
            },
            400,
        ),
        (request_body(BLANK, BLANK), 400),
        (request_body({"run_id": "r", "path": None}, BLANK), 400),
        (request_body({"run_id": "r", "path": "workspace/page.html"}, BLANK), 400),
        (
            {
                **request_body({"run_id": "r", "path": "workspace/film.mp4"}, BLANK),
                "segment_seconds": 0,
            },
            422,
        ),
        (
            {
                **request_body({"run_id": "r", "path": "workspace/film.mp4"}, BLANK),
                "segment_seconds": 31,
            },
            422,
        ),
        ({"labels": ["a", "b"], "segments": []}, 422),
    ],
)
def test_invalid_requests_create_no_job(store, body, status):
    add_run(store, "r")
    client, token = api(store)
    with client:
        assert post(client, token, body).status_code == status
        assert client.get("/api/comparison-videos").json() == []


@ffmpeg
def test_render_end_to_end_keeps_clip_timing_and_serves_the_file(store, monkeypatch):
    monkeypatch.setattr(video.ComparisonVideos.__init__, "__defaults__", (fake_frames, None))
    left = add_run(store, "left")
    right = add_run(store, "right")
    make_media(
        left / "artifacts/workspace/film.mp4", "testsrc=s=320x240:r=30:d=3", "-pix_fmt", "yuv420p"
    )
    make_media(right / "evidence/shot.png", "color=c=red:s=1440x1000", "-frames:v", "1")
    make_media(right / "evidence/tall.png", "color=c=blue:s=1440x6000", "-frames:v", "1")
    client, token = api(store)
    with client:
        response = post(
            client,
            token,
            {
                "labels": ["Model A", "Model B"],
                "segments": [
                    {
                        "case_id": "example",
                        "sides": [
                            {"run_id": "left", "path": "workspace/film.mp4", "price": "Est. $1"},
                            {"run_id": "right", "path": "evidence/shot.png"},
                        ],
                    },
                    {
                        "case_id": "example",
                        "sides": [BLANK, {"run_id": "right", "path": "evidence/tall.png"}],
                    },
                ],
            },
        )
        assert response.status_code == 202, response.text
        job = response.json()
        assert job["show_price"] is True and job["file_name"] == "model-a-vs-model-b.mp4"
        for _ in range(240):
            current = client.get("/api/comparison-videos").json()[0]
            if current["status"] not in video.ACTIVE_JOB_STATUSES:
                break
            time.sleep(0.25)
    assert current["status"] == "completed", current["error"]
    assert current["duration_seconds"] == 8.0
    output = store.data / "comparison-videos" / job["id"] / job["file_name"]
    info = video.probe(output)
    assert (info["width"], info["height"]) == (video.WIDTH, video.HEIGHT)
    assert info["seconds"] == pytest.approx(8.0, abs=0.2)
    assert sorted(path.name for path in output.parent.iterdir()) == sorted(
        [job["file_name"], "job.json"]
    )
    with TestClient(make_artifact_app(store)) as artifacts:
        served = artifacts.get(f"/comparison-videos/{job['id']}/{job['file_name']}")
        assert served.status_code == 200 and served.headers["content-type"] == "video/mp4"
        assert artifacts.get(f"/comparison-videos/{job['id']}/job.json").status_code == 404


@ffmpeg
@pytest.mark.parametrize("metric", ["cost", "tokens", "none"])
def test_fixed_length_comparison_shows_runtime_and_keeps_source_audio(store, monkeypatch, metric):
    pages = []

    def capture_frames(layouts, directory):
        pages.extend(layouts)
        return fake_frames(layouts, directory)

    monkeypatch.setattr(video.ComparisonVideos.__init__, "__defaults__", (capture_frames, None))
    left = add_run(store, "left")
    store.update_run("left", duration_seconds=1517.574, usage={"total_tokens": 1234567})
    original = left / "artifacts/workspace/film.mp4"
    make_media(
        original,
        "testsrc=s=320x240:r=30:d=1",
        "-f",
        "lavfi",
        "-i",
        "sine=duration=1",
        "-c:a",
        "aac",
        "-pix_fmt",
        "yuv420p",
    )
    client, token = api(store)
    with client:
        payload = request_body(
            {"run_id": "left", "path": "workspace/film.mp4", "price": "Est. $2"}, BLANK
        )
        if metric == "tokens":
            right = add_run(store, "right")
            make_media(right / "evidence/shot.png", "color=s=320x240", "-frames:v", "1")
            payload["labels"].append("Third")
            payload["segments"][0]["sides"].append({"run_id": "right", "path": "evidence/shot.png"})
        payload["metric"] = metric
        response = post(
            client,
            token,
            {**payload, "segment_seconds": 3, "show_runtime": True, "include_audio": True},
        )
        assert response.status_code == 202
        job = response.json()
        for _ in range(120):
            current = client.get("/api/comparison-videos").json()[0]
            if current["status"] not in video.ACTIVE_JOB_STATUSES:
                break
            time.sleep(0.1)
    assert current["status"] == "completed", current["error"]
    assert current["show_runtime"] and current["has_audio"] and current["duration_seconds"] == 3
    assert current["metric"] == metric and "Run 25m 18s" in pages[0]
    assert current["show_price"] == ("Est. $2" in pages[0]) == (metric == "cost")
    assert ("1.2M tokens" in pages[0]) == (metric == "tokens")
    if metric == "tokens":
        assert "Tokens unknown" in pages[0] and pages[0].count("No saved output") == 1
    output = store.data / "comparison-videos" / job["id"] / job["file_name"]
    assert seconds_of(output) == pytest.approx(3, abs=0.035)


def test_token_label_rounds_to_one_decimal_and_promotes_the_unit():
    assert video.token_label({"total_tokens": 899_999}) == "900K tokens"
    assert video.token_label({"total_tokens": 999_950}) == "1M tokens"
    assert video.token_label({"total_tokens": 8_610_000}) == "8.6M tokens"
    assert video.token_label({"total_tokens": 9_350_000, "coverage": "partial"}) == "9.4M+ tokens"


def test_token_label_does_not_add_cache_reads_or_reasoning_twice():
    usage = {
        "input_tokens": 100,
        "cached_input_tokens": 80,
        "output_tokens": 9,
        "reasoning_tokens": 7,
    }
    assert video.token_label(usage) == "109 tokens"
    assert video.token_label({**usage, "coverage": "partial"}) == "109+ tokens"
    assert video.token_label({"input_tokens": 1}) == "Tokens unknown"
    assert video.token_label({"total_tokens": 0}) == "0 tokens"


@ffmpeg
def test_a_bad_file_fails_the_job_with_its_case_name(store):
    add_run(store, "left")
    videos = video.ComparisonVideos(
        store, lambda *_: Path("/nonexistent/film.mp4"), ORIGIN, fake_frames
    )
    job = videos.submit(
        {
            "labels": ["a", "b"],
            "segments": [
                {
                    "case_id": "example",
                    "sides": [{"run_id": "left", "path": "workspace/film.mp4"}, BLANK],
                }
            ],
        }
    )
    videos.executor.shutdown(wait=True)
    failed = videos.jobs()[0]
    assert failed["id"] == job["id"] and failed["status"] == "failed"
    assert failed["error"].startswith("example:")


@ffmpeg
def test_svg_is_drawn_by_the_browser_step(store, tmp_path, monkeypatch):
    def draw(source, target):
        assert source.suffix == ".svg"
        make_media(target, "color=c=white:s=930x896", "-frames:v", "1")

    monkeypatch.setattr(video, "rasterize_svg", draw)
    source = tmp_path / "art.svg"
    source.write_text("<svg/>")
    videos = video.ComparisonVideos(store, lambda *_: source, ORIGIN, no_live_page, fake_frames)
    side = videos._saved({"run_id": "r", "path": "workspace/art.svg"}, tmp_path, "still")
    assert side["kind"] == "image" and (side["width"], side["height"]) == (930, 896)


def test_restart_marks_an_unfinished_job_failed(store):
    path = store.data / "comparison-videos" / "j" / "job.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": "j", "status": "running", "created_at": "2026-01-01"}))
    videos = video.ComparisonVideos(store, lambda *_: Path(), ORIGIN, no_live_page, fake_frames)
    assert videos.jobs()[0]["status"] == "failed"


@ffmpeg
def test_a_tall_page_scrolls_from_its_top_down_to_its_limit(tmp_path):
    page = tmp_path / "page.png"
    # Black above white: the panel starts black, and the white reaches it as the page scrolls.
    make_media(
        page,
        "color=c=white:s=1440x2000",
        "-vf",
        "drawbox=x=0:y=0:w=1440:h=1400:color=black:t=fill",
        "-frames:v",
        "1",
    )
    frame = tmp_path / "frame.png"
    make_media(frame, f"color=c=gray:s={video.WIDTH}x{video.HEIGHT}", "-frames:v", "1")
    target = tmp_path / "out.mp4"
    side = {"kind": "image", "file": str(page), "width": 1440, "height": 2000}
    video.render_segment(frame, [side, None], video.IMAGE_SECONDS, target)

    def brightness(at: float) -> int:
        pixel = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                str(at),
                "-i",
                target,
                "-frames:v",
                "1",
                "-vf",
                f"crop=2:2:{video.PANEL_LEFT[0] + 400}:{video.HEIGHT - 40}",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout
        return pixel[0]

    assert brightness(0.1) < 40
    assert brightness(4.9) > 200


@ffmpeg
def test_a_clip_is_cut_where_it_stops_changing(tmp_path):
    clip = tmp_path / "clip.mp4"
    make_media(
        clip,
        "testsrc=s=320x240:r=30:d=9",
        "-vf",
        "trim=end=3,tpad=stop_mode=clone:stop_duration=6",
        "-pix_fmt",
        "yuv420p",
    )
    assert video.still_until(clip, 9) == pytest.approx(3, abs=0.2)
    moving = tmp_path / "moving.mp4"
    make_media(moving, "testsrc=s=320x240:r=30:d=4", "-pix_fmt", "yuv420p")
    assert video.still_until(moving, 4) == 4


def live_videos(store, tmp_path, opened, record=None):
    still = tmp_path / "still.png"
    make_media(still, "color=c=red:s=800x600", "-frames:v", "1")
    return video.ComparisonVideos(store, lambda *_: still, ORIGIN, opened, fake_frames, record)


@ffmpeg
def test_live_recording_is_reused_and_a_failure_falls_back_with_a_note(store, tmp_path):
    calls = []

    @contextmanager
    def opened(run_id, start_apps):
        calls.append((run_id, start_apps))
        yield "http://127.0.0.1:8421/page"

    def record(url, target, tags):
        make_media(target, "testsrc=s=1240x1194:r=30:d=1", "-c:v", "libvpx")
        return {"seconds": 9.0}

    videos = live_videos(store, tmp_path, opened, record)
    case = store.case("example")
    side = {"run_id": "r", "path": "evidence/shot.png"}
    notes = []
    first = videos._side(side, case, True, tmp_path, "a", notes)
    second = videos._side(side, case, True, tmp_path, "b", notes)
    assert first == second and first["kind"] == "video" and first["seconds"] == 9.0
    assert calls == [("r", True)] and not notes

    def broken(url, target, tags):
        raise RuntimeError("no first paint")

    videos.record = broken
    fallback = videos._side(
        {"run_id": "s", "path": "evidence/shot.png"}, case, True, tmp_path, "c", notes
    )
    assert fallback["kind"] == "image" and "no first paint" in notes[0]


@ffmpeg
def test_live_recording_options_choose_the_cache_and_allow_refresh(store, tmp_path):
    calls = []

    @contextmanager
    def opened(run_id, start_apps):
        yield "http://127.0.0.1:8421/page"

    def record(url, target, tags, **options):
        calls.append(options)
        make_media(target, "testsrc=s=320x240:r=30:d=0.2", "-c:v", "libvpx")
        return {"seconds": options.get("duration", 5)}

    videos = live_videos(store, tmp_path, opened, record)
    case = store.case("example")
    side = {"run_id": "r", "path": "evidence/shot.png"}
    automatic = videos._live(side, case, True, tmp_path)
    fixed = videos._live(side, case, True, tmp_path, duration=10, include_audio=True)
    assert videos._live(side, case, True, tmp_path, duration=10, include_audio=True) == fixed
    videos._live(side, case, True, tmp_path, duration=10, include_audio=True, refresh=True)
    assert automatic["file"] != fixed["file"] and fixed["seconds"] == 10
    assert calls == [
        {},
        {"duration": 10, "include_audio": True},
        {"duration": 10, "include_audio": True},
    ]


@ffmpeg
def test_own_video_and_internal_data_never_open_a_live_page(store, tmp_path):
    @contextmanager
    def opened(run_id, start_apps):
        raise AssertionError("must not open")
        yield

    videos = live_videos(store, tmp_path, opened)
    public, internal = store.case("example"), {"title": "Internal Case", "tags": ["internal-data"]}
    film = tmp_path / "film.mp4"
    make_media(film, "testsrc=s=320x240:r=30:d=1", "-pix_fmt", "yuv420p")
    videos.resolve_media = lambda *_: film
    side = {"run_id": "r", "path": "workspace/film.mp4"}
    assert videos._side(side, public, True, tmp_path, "a", [])["kind"] == "video"
    videos.resolve_media = lambda *_: tmp_path / "still.png"
    shot = {"run_id": "r", "path": "evidence/shot.png"}
    assert videos._side(shot, internal, True, tmp_path, "b", [])["kind"] == "image"


@ffmpeg
@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="Poppler is unavailable")
@pytest.mark.parametrize(("pages", "height"), [(1, 2), (4, 2 * video.PDF_PAGES)])
def test_pdf_pages_become_one_tall_image(tmp_path, pages, height):
    kids = " ".join(f"{3 + page} 0 R" for page in range(pages))
    objects = [
        "1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj",
        f"2 0 obj<</Type/Pages/Kids[{kids}]/Count {pages}>>endobj",
        *(
            f"{3 + page} 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 100 200]>>endobj"
            for page in range(pages)
        ),
    ]
    source = tmp_path / "book.pdf"
    source.write_text("%PDF-1.4\n" + "\n".join(objects) + "\ntrailer<</Root 1 0 R>>\n%%EOF\n")
    target = tmp_path / "book.png"
    video.stack_pdf_pages(source, target)
    info = video.probe(target)
    assert info["width"] == video.LIVE_WIDTH
    assert info["height"] == pytest.approx(video.LIVE_WIDTH * height, abs=height)
