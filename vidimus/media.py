"""ffmpeg / ffprobe helpers."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, check=True, text=True, encoding="utf-8",
    ).stdout
    info = json.loads(out)
    fmt = info.get("format", {})
    # a cover image in an mp3/m4a is reported as a video stream: that is not a picture to read
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), {})
    return {
        "path": str(path.resolve()),
        "duration": float(fmt.get("duration", 0)),
        "size_bytes": int(fmt.get("size", 0)),
        "title": (fmt.get("tags") or {}).get("title"),
        "has_audio": any(s.get("codec_type") == "audio" for s in info.get("streams", [])),
        "width": video.get("width"),
        "height": video.get("height"),
    }


def load_audio(path: Path) -> np.ndarray:
    """Decode any audio/video file to 16 kHz mono float32, straight from ffmpeg (no temp file)."""
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
         "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
