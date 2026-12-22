"""Record audio produced by a comparison page in its private browser context."""

from __future__ import annotations

import base64
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page

_MAX_RECORDERS = 8
_MAX_BYTES = 512 * 1024

_CAPTURE = """
(() => {
  if (window !== window.top) return;
  const mimeType = "audio/webm;codecs=opus";
  if (!window.MediaRecorder?.isTypeSupported(mimeType)) return;

  const connect = AudioNode.prototype.connect;
  const disconnect = AudioNode.prototype.disconnect;
  const play = HTMLMediaElement.prototype.play;
  const taps = new Map();
  const recorders = [];
  const media = new WeakSet();
  let openedAt;
  let closed = false;

  function record(stream) {
    if (openedAt === undefined || closed || recorders.length === 8) return;
    const recorder = new MediaRecorder(stream, {mimeType, audioBitsPerSecond: 96000});
    const chunks = [];
    let bytes = 0;
    const offset = Math.max(0, Math.round(performance.now() - openedAt));
    const finished = new Promise(resolve => {
      recorder.addEventListener("dataavailable", ({data}) => {
        bytes += data.size;
        if (bytes <= 512 * 1024) chunks.push(data);
      });
      recorder.addEventListener("error", () => resolve(null), {once: true});
      recorder.addEventListener("stop", () => {
        if (!bytes || bytes > 512 * 1024) {
          resolve(null);
          return;
        }
        const reader = new FileReader();
        reader.addEventListener("load", () => resolve({
          offset,
          data: reader.result.split(",")[1]
        }), {once: true});
        reader.addEventListener("error", () => resolve(null), {once: true});
        reader.readAsDataURL(new Blob(chunks, {type: mimeType}));
      }, {once: true});
    });
    recorder.start(1000);
    const stop = () => {
      if (recorder.state !== "inactive") recorder.stop();
    };
    const timer = window.setTimeout(stop, Math.max(0, 30000 - offset));
    recorders.push({stop, timer, finished});
  }

  AudioNode.prototype.connect = function(destination, ...args) {
    const result = Reflect.apply(connect, this, [destination, ...args]);
    const context = this.context;
    if (destination === context.destination && context.createMediaStreamDestination) {
      try {
        if (!taps.has(context) && taps.size < 8) {
          const sink = context.createMediaStreamDestination();
          taps.set(context, sink);
          record(sink.stream);
        }
        const sink = taps.get(context);
        if (sink) Reflect.apply(connect, this, [sink, args[0] ?? 0, 0]);
      } catch {}
    }
    return result;
  };

  AudioNode.prototype.disconnect = function(...args) {
    const result = Reflect.apply(disconnect, this, args);
    const sink = taps.get(this.context);
    if (sink && args[0] === this.context.destination) {
      try {
        Reflect.apply(disconnect, this, [sink, ...args.slice(1)]);
      } catch {}
    }
    return result;
  };

  function recordElement(element) {
    if (openedAt === undefined || closed || media.has(element) || !element.captureStream
        || element.muted || !element.volume || element.srcObject instanceof MediaStream
        || element.mediaKeys) return;
    try {
      const source = element.currentSrc;
      if (!source || !["http:", "https:", "blob:", "data:"].includes(new URL(source).protocol))
        return;
      const [track] = element.captureStream().getAudioTracks();
      if (track) {
        record(new MediaStream([track]));
        media.add(element);
      }
    } catch {}
  }

  document.addEventListener("playing", event => recordElement(event.target), true);
  HTMLMediaElement.prototype.play = function(...args) {
    const result = Reflect.apply(play, this, args);
    result.then(() => recordElement(this), () => {});
    return result;
  };

  window.__hardcaseAudio = {
    start() {
      openedAt = performance.now();
      for (const sink of taps.values()) record(sink.stream);
      for (const element of document.querySelectorAll("audio,video"))
        if (!element.paused) recordElement(element);
    },
    async stop() {
      closed = true;
      for (const entry of recorders) {
        window.clearTimeout(entry.timer);
        entry.stop();
      }
      return Promise.race([
        Promise.all(recorders.map(entry => entry.finished)),
        new Promise(resolve => window.setTimeout(() => resolve([]), 2000))
      ]);
    }
  };
})();
"""


class BrowserAudio:
    """Tap the rendered page's audio stream without changing playback settings."""

    def __init__(self, context: BrowserContext):
        context.add_init_script(_CAPTURE)

    def start(self, page: Page) -> None:
        page.evaluate("() => window.__hardcaseAudio?.start()")

    def save(self, page: Page, target: Path) -> bool:
        """Write a mix of all captured sources at their offsets from screencast start."""
        captured = page.evaluate("() => window.__hardcaseAudio?.stop()") or []
        tracks = [track for track in captured[:_MAX_RECORDERS] if track]
        if not tracks:
            return False
        with tempfile.TemporaryDirectory(dir=target.parent) as work:
            inputs = []
            filters = []
            for index, track in enumerate(tracks):
                data = base64.b64decode(track["data"], validate=True)
                offset = int(track["offset"])
                if not 0 <= offset < 30_000 or not 0 < len(data) <= _MAX_BYTES:
                    raise ValueError("Invalid browser audio capture")
                path = Path(work) / f"audio-{index}.webm"
                path.write_bytes(data)
                inputs.extend(["-protocol_whitelist", "file", "-f", "matroska", "-i", str(path)])
                filters.append(
                    f"[{index}:a]aresample=48000,aformat=channel_layouts=stereo,"
                    f"adelay={offset}:all=1[a{index}]"
                )
            mix = "".join(f"[a{index}]" for index in range(len(tracks)))
            filters.append(
                f"{mix}amix=inputs={len(tracks)}:normalize=0,alimiter=limit=0.95:level=0:latency=1"
            )
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    *inputs,
                    "-filter_complex",
                    ";".join(filters),
                    "-t",
                    "30",
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "96k",
                    "-y",
                    str(target),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if result.returncode:
                raise RuntimeError(result.stderr.strip()[-500:] or "Could not mix browser audio")
        return True
