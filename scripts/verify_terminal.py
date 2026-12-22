#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyte>=0.8,<1", "psutil>=6,<8", "PyYAML>=6,<7"]
# ///
"""Drive a generated terminal app in a real PTY without editing its run record.

Use an already installed script interpreter with --python to avoid dependency
or venv changes. Coordinates are terminal cells, one-based. Actions are JSON:
[{"name":"power_off","type":"click","x":20,"y":30},
 {"name":"dim","type":"drag","x":20,"y":35,"to_x":35,"to_y":35}].
The saved cells and output establish actual input/render behavior, not a GUI
framework's headless simulation. Run only reviewed, explicitly selected code.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import pty
import secrets
import select
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pyte

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hc.runtime import Runtime, _owned_members, _process_identity, _remember_members
from hc.store import Store


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def luma(color: str) -> float:
    if len(color) != 6 or any(char not in "0123456789abcdefABCDEF" for char in color):
        return 0.0
    red, green, blue = (int(color[index : index + 2], 16) for index in (0, 2, 4))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--python", required=True, help="Existing script-environment interpreter")
    parser.add_argument("--entry", default="02_lamp.py")
    parser.add_argument("--actions", default="[]")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--width", type=int, default=120)
    parser.add_argument("--height", type=int, default=40)
    parser.add_argument(
        "--region", default="0,0,120,40", help="Zero-based x,y,width,height RGB comparison region"
    )
    parser.add_argument("--initial-wait", type=float, default=2.5)
    parser.add_argument("--settle", type=float, default=0.4)
    parser.add_argument("--timeout", type=float, default=25)
    parser.add_argument("--print-screens", action="store_true")
    args = parser.parse_args()
    if not 20 <= args.width <= 200 or not 10 <= args.height <= 80 or not 1 <= args.timeout <= 60:
        parser.error("Use a bounded 20-200 by 10-80 PTY and a 1-60 second timeout")
    if not 0 <= args.initial_wait <= 5 or not 0 <= args.settle <= 2:
        parser.error("Initial wait must be 0-5s; settling must be 0-2s")
    actions = json.loads(args.actions)
    if not isinstance(actions, list) or len(actions) > 30:
        parser.error("At most 30 explicit mouse actions are allowed")
    region_x, region_y, region_width, region_height = map(int, args.region.split(","))
    if (
        min(region_x, region_y) < 0
        or min(region_width, region_height) <= 0
        or region_x + region_width > args.width
        or region_y + region_height > args.height
    ):
        parser.error("Region must be nonempty and contained inside the PTY")
    store = Store(Path(__file__).resolve().parents[1])
    run = store.run(args.run_id)
    if run["status"] != "completed":
        parser.error("This validation requires a completed run")
    run_dir = store.run_dir(args.run_id).resolve()
    workspace_path = run_dir / "workspace"
    workspace = workspace_path.resolve()
    if (
        workspace_path.is_symlink()
        or not workspace.is_dir()
        or not workspace.is_relative_to(run_dir)
    ):
        parser.error("Run workspace must be a real directory confined to the run")
    entry = (workspace / args.entry).resolve()
    if not entry.is_relative_to(workspace) or not entry.is_file():
        parser.error("Entry must be an existing file inside this run workspace")
    interpreter = Path(args.python)
    if (
        not interpreter.is_absolute()
        or not interpreter.is_file()
        or not os.access(interpreter, os.X_OK)
    ):
        parser.error("--python must name an existing absolute executable interpreter")
    output = args.output.resolve()
    if output.is_relative_to(store.runs_dir):
        parser.error("QA output must be outside the run archive")
    output.mkdir(parents=True, exist_ok=True)
    record = store.run_dir(args.run_id) / "run.json"
    before = {"source_sha256": digest(entry), "run_record_sha256": digest(record)}
    runtime = Runtime(store)
    state = {"owner_token": secrets.token_hex(24)}
    environment = runtime._app_environment(args.run_id, workspace)
    environment.update(
        TERM="xterm-256color",
        COLORTERM="truecolor",
        COLUMNS=str(args.width),
        LINES=str(args.height),
        PYTHONDONTWRITEBYTECODE="1",
        HARDCASE_RUN_ID=args.run_id,
        HARDCASE_OWNER_TOKEN=state["owner_token"],
    )
    environment.pop("NO_COLOR", None)
    for key in list(environment):
        if key.startswith("TEXTUAL_"):
            environment.pop(key)
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", args.height, args.width, 0, 0))
    screen = pyte.Screen(args.width, args.height)
    stream = pyte.ByteStream(screen)
    raw = bytearray()
    frames = []
    process = None
    started = time.monotonic()
    deadline = started + args.timeout
    cleanup = False
    failure = None

    def pump(seconds: float) -> None:
        until = min(deadline, time.monotonic() + seconds)
        while time.monotonic() < until:
            if len(raw) >= 8 * 1024 * 1024:
                raise RuntimeError("PTY output exceeded 8 MiB")
            _remember_members(state)
            readable, _, _ = select.select(
                [master], [], [], min(0.1, max(0, until - time.monotonic()))
            )
            if readable:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno == 5:
                        return
                    raise
                if not chunk:
                    return
                raw.extend(chunk)
                stream.feed(chunk)
            elif process is not None and process.poll() is not None:
                return
        if time.monotonic() >= deadline:
            raise TimeoutError("Terminal validation reached its bounded deadline")

    def mouse(code: int, x: int, y: int, release: bool = False) -> None:
        if not 1 <= x <= args.width or not 1 <= y <= args.height:
            raise ValueError("Mouse coordinates must remain inside the PTY")
        os.write(master, f"\x1b[<{code};{x};{y}{'m' if release else 'M'}".encode())
        pump(0.07)

    def snapshot(name: str, action=None) -> None:
        cells = [
            [
                (screen.buffer[y][x].data, screen.buffer[y][x].fg, screen.buffer[y][x].bg)
                for x in range(args.width)
            ]
            for y in range(args.height)
        ]
        region = [
            cell
            for row in cells[region_y : region_y + region_height]
            for cell in row[region_x : region_x + region_width]
        ]
        previous = frames[-1]["region_cells"] if frames else []
        frame = {
            "name": name,
            "action": action,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "rows": screen.display,
            "region_cells": region,
            "region_sha256": hashlib.sha256(json.dumps(region).encode()).hexdigest(),
            "changed_region_cells": sum(a != b for a, b in zip(previous, region, strict=False))
            if previous
            else None,
            "mean_background_rgb_luma": round(
                sum(luma(cell[2]) for cell in region) / len(region), 3
            ),
            "mean_foreground_rgb_luma": round(
                sum(luma(cell[1]) for cell in region) / len(region), 3
            ),
        }
        frames.append(frame)
        index = len(frames) - 1
        (output / f"{index:02d}.screen.txt").write_text("\n".join(screen.display) + "\n")
        (output / f"{index:02d}.cells.json").write_text(json.dumps(cells))

    try:
        process = subprocess.Popen(
            [str(interpreter), str(entry)],
            cwd=workspace,
            env=environment,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            shell=False,
            start_new_session=True,
        )
        runtime._processes[args.run_id] = process
        os.close(slave)
        slave = None
        state.update(pid=process.pid, pgid=process.pid, identities=[_process_identity(process.pid)])
        pump(args.initial_wait)
        snapshot("initial")
        for action in actions:
            if process.poll() is not None:
                raise RuntimeError(f"Generated app exited early with code {process.returncode}")
            kind, x, y = action["type"], int(action["x"]), int(action["y"])
            mouse(35, x, y)
            if kind in {"click", "drag"}:
                mouse(0, x, y)
                if kind == "drag":
                    x, y = int(action["to_x"]), int(action["to_y"])
                    mouse(32, x, y)
                mouse(0, x, y, release=True)
            elif kind in {"wheel_up", "wheel_down"}:
                mouse(64 if kind == "wheel_up" else 65, x, y)
            else:
                raise ValueError(f"Unsupported mouse action: {kind}")
            # Move away so hover tooltips cannot masquerade as lamp RGB changes.
            mouse(35, 1, 1)
            pump(args.settle)
            snapshot(action["name"], action)
        os.write(master, b"q")
        pump(0.5)
    except Exception as error:
        failure = f"{type(error).__name__}: {error}"
    finally:
        if state.get("identities"):
            cleanup = runtime._terminate(args.run_id, state) or not _owned_members(state)
        elif process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
            cleanup = True
        for descriptor in (slave, master):
            if descriptor is not None:
                os.close(descriptor)
        runtime._processes.pop(args.run_id, None)
    after = {"source_sha256": digest(entry), "run_record_sha256": digest(record)}
    report = {
        "run_id": args.run_id,
        "model": run["model"],
        "entry": str(entry),
        "interpreter": str(interpreter),
        "size": [args.width, args.height],
        "region": [region_x, region_y, region_width, region_height],
        "before": before,
        "after": after,
        "source_unchanged": before["source_sha256"] == after["source_sha256"],
        "run_record_unchanged": before["run_record_sha256"] == after["run_record_sha256"],
        "cleanup_complete": cleanup,
        "exit_code": process.poll() if process else None,
        "error": failure,
        "duration_seconds": round(time.monotonic() - started, 3),
        "transcript_bytes": len(raw),
        "frames": frames,
    }
    (output / "terminal.ansi").write_bytes(raw)
    (output / "evidence.json").write_text(json.dumps(report, indent=2) + "\n")
    for frame in report["frames"]:
        frame.pop("region_cells")
        if not args.print_screens:
            frame.pop("rows")
    print(json.dumps(report, indent=2))
    return 1 if failure or not cleanup or not report["source_unchanged"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
