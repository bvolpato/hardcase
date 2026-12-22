import shutil
import subprocess

import pytest

from hc import comparison_video as video


def test_four_models_show_square_illustrations_in_full_but_scroll_tall_pages():
    panel = video.panels(4)[0]
    assert video.fit_filter(2400, 2400, panel=panel, scroll=True)[1:] == (
        panel.height,
        panel.height,
    )
    assert video.overflow(1440, 6000, panel) > 0


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is unavailable")
@pytest.mark.parametrize(
    ("count", "centers", "bottom"),
    [
        (3, [(320, 630), (960, 630), (1600, 630)], 900),
        (4, [(480, 365), (1440, 365), (480, 840), (1440, 840)], 1020),
    ],
)
def test_missing_models_keep_their_slots_and_the_last_clip_fits(tmp_path, count, centers, bottom):
    frame = tmp_path / "black.pgm"
    frame.write_bytes(b"P5\n1920 1080\n255\n" + bytes(video.WIDTH * video.HEIGHT))
    clip = tmp_path / "clip.mp4"
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error"]
    source = "color=gray:s=1200x1200:d=0.2,drawbox=y=1000:h=200:color=white:t=fill"
    subprocess.run([*ffmpeg, "-f", "lavfi", "-i", source, clip], check=True)
    side = {"kind": "video", "file": str(clip), "width": 1200, "height": 1200}
    output = tmp_path / "out.mp4"
    video.render_segment(frame, [side, *([None] * (count - 2)), side], 0.2, output)

    pixels = subprocess.check_output(
        [*ffmpeg, "-i", output, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    )
    assert len(pixels) == video.WIDTH * video.HEIGHT
    for index, (x, y) in enumerate(centers):
        brightness = pixels[y * video.WIDTH + x]
        if index in (0, count - 1):
            assert 100 < brightness < 155
        else:
            assert brightness < 20
    # The white band at the bottom disappears if a wide panel crops the square video.
    assert pixels[bottom * video.WIDTH + centers[-1][0]] > 220
