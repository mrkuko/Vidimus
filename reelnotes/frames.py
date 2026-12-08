"""Visual track: pick frames where the screen changed, then let the vision model read them.

Selection works on keyframes only (-skip_frame nokey), which decodes a 1h42m 1080p video
in ~12 s. A frame is kept when it differs from the last kept frame AND the next keyframe
looks the same (so slide transitions and animations are skipped).
Optional masks (see masks.py) limit both the detection and the reading to part of the screen.
"""
from __future__ import annotations

import difflib
import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image

from . import masks as masklib
from .llm import LlamaServer
from .notes import ts

W, H = 192, 108
PIXEL_DELTA = 20       # grey levels a pixel must change by to count as changed
CHANGED_FRACTION = 0.01  # share of changed pixels that counts as "the screen changed"

VISION_PROMPT = """This is a frame (at {t}) from a screen recording of a lecture or tutorial.
Report only the informative content a student would want in their notes:
- slide title and slide text (verbatim, in the original language),
- what diagrams, charts or network topologies show,
- code, commands, CLI output or configuration visible on screen,
- in an application window (simulator, IDE, browser): what is being built or configured.
Ignore the video-call interface (participant tiles, names, toolbars), the taskbar, the desktop and window borders.
If the frame contains nothing informative, reply with exactly: SKIP
Be concise: plain Markdown, at most 10 short lines. Do not repeat the instructions.{masked}{focus}"""
MASKED_NOTE = "\nThe image is cropped to the area of interest; black areas were masked out on purpose, ignore them."


def _keyframes(video: Path) -> tuple[np.ndarray, list[float]]:
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
         "-skip_frame", "nokey", "-i", str(video), "-an",
         "-vf", f"showinfo,scale={W}:{H},format=gray", "-fps_mode", "passthrough",
         "-f", "rawvideo", "-"],
        capture_output=True, check=True,
    )
    times = [float(m) for m in re.findall(rb"pts_time:\s*([\d.]+)", proc.stderr)]
    frames = np.frombuffer(proc.stdout, np.uint8).reshape(-1, H, W).astype(np.int16)
    n = min(len(times), len(frames))
    return frames[:n], times[:n]


def _change(a: np.ndarray, b: np.ndarray, mask: np.ndarray | None = None) -> float:
    changed = np.abs(a - b) > PIXEL_DELTA
    return float(changed[mask].mean() if mask is not None else changed.mean())


def select_times(video: Path, max_frames: int, masks: masklib.Masks | None = None) -> list[float]:
    frames, times = _keyframes(video)
    picked: list[tuple[float, float]] = []  # (time, change magnitude)
    last, last_rule = None, None
    for i, f in enumerate(frames):
        t = times[i]
        if masks and masks.skips(t):
            continue  # all-black mask: ignore this period
        rule = masks.rule_index(t) if masks else None
        m = masks.small(t, W, H) if masks else None
        # a new mask period always starts with a fresh frame
        c = 1.0 if last is None or rule != last_rule else _change(f, last, m)
        if c < CHANGED_FRACTION:
            continue
        if i + 1 < len(frames) and _change(f, frames[i + 1], m) >= CHANGED_FRACTION:
            continue  # still moving: wait until the screen settles
        picked.append((t, c))
        last, last_rule = f, rule
    if len(picked) > max_frames:  # keep the biggest changes
        picked = sorted(sorted(picked, key=lambda p: -p[1])[:max_frames])
    print(f"  {len(frames)} keyframes scanned, {len(picked)} screen changes kept", flush=True)
    return [t for t, _ in picked]


def grab_frame(video: Path, t: float, width: int, height: int) -> np.ndarray:
    """One full-resolution RGB frame at time t."""
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video),
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, np.uint8)[: width * height * 3].reshape(height, width, 3)


def frame_name(t: float, ext: str = "jpg") -> str:
    s = int(t)
    return f"{s // 3600}_{s % 3600 // 60:02d}_{s % 60:02d}.{ext}"


def load_cached(frames_json: Path, mask_spec: list | None) -> list[dict] | None:
    """Cached frames, or None if they were made with different masks."""
    if not frames_json.exists():
        return None
    data = json.loads(frames_json.read_text(encoding="utf-8"))
    if isinstance(data, list):  # older format, made without masks
        data = {"masks": None, "frames": data}
    return data["frames"] if data.get("masks") == mask_spec else None


def describe_frames(video: Path, out_dir: Path, llm: LlamaServer, max_frames: int, focus: str | None,
                    width: int, height: int, masks: masklib.Masks | None = None) -> list[dict]:
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    for old in frames_dir.glob("*.jpg"):
        old.unlink()
    t0 = time.time()
    times = select_times(video, max_frames, masks)

    paths = []
    for t in times:
        path = frames_dir / frame_name(t)
        rgb = masklib.apply(grab_frame(video, t, width, height), masks.full(t) if masks else None)
        Image.fromarray(rgb).save(path, quality=90)
        paths.append(path)

    focus_line = f"\nThe user is especially interested in: {focus}" if focus else ""
    done = 0
    lock = threading.Lock()

    def read(i: int) -> str:
        nonlocal done
        masked = MASKED_NOTE if masks and masks.full(times[i]) is not None else ""
        text, _ = llm.chat(None, VISION_PROMPT.format(t=ts(times[i]), focus=focus_line, masked=masked),
                           images=[paths[i]], max_tokens=400)
        with lock:
            done += 1
            if done % 10 == 0 or done == len(times):
                print(f"  read {done}/{len(times)} frames", flush=True)
        return text.strip()

    with ThreadPoolExecutor(llm.parallel) as pool:
        texts = list(pool.map(read, range(len(times))))

    kept: list[dict] = []
    for t, path, text in zip(times, paths, texts):
        skip = not text or text.upper().startswith("SKIP")
        # same slide seen again (e.g. only the cursor or a call tile changed)
        if not skip and kept and difflib.SequenceMatcher(None, kept[-1]["text"], text).ratio() > 0.85:
            skip = True
        if skip:
            path.unlink(missing_ok=True)
        else:
            kept.append({"t": round(t, 2), "image": f"frames/{path.name}", "text": text})
    print(f"  {len(kept)} informative frames in {time.time() - t0:.0f}s", flush=True)
    (out_dir / "frames.json").write_text(json.dumps(
        {"masks": masks.spec() if masks else None, "frames": kept}, ensure_ascii=False, indent=1), encoding="utf-8")
    return kept
