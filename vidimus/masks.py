"""Black-and-white masks that limit the screen track to part of the frame, per time period.

    --mask slides.png                      whole video
    --mask 0:00-30:00=slides.png           only from 0:00 to 30:00
    --mask 30:00-=packet_tracer.png        from 30:00 to the end

White = watch and read this area, black = ignore it. The mask image can have any size: it is
stretched to the video's resolution. Changes are only detected inside the white area, and the
vision model (and the screenshot embedded in the notes) gets the frame cropped to it.
A completely black mask skips that period. Where no rule matches, the whole frame is used.
The first matching rule wins.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image


def parse_time(s: str) -> float:
    """'1:02:03', '62:03', '3723' or '3723.5' -> seconds."""
    parts = s.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.strip() for p in parts):
        raise ValueError(f"bad time: {s!r}")
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    return sec


@dataclass(frozen=True)
class MaskRule:
    start: float
    end: float
    path: Path

    @classmethod
    def parse(cls, arg: str) -> "MaskRule":
        rng, sep, path = arg.rpartition("=")
        if not sep:  # just a path: whole video
            rng, path = "", arg
        start, end = 0.0, float("inf")
        if rng:
            a, dash, b = rng.partition("-")
            if not dash:
                raise ValueError(f"time range must look like START-END, got {rng!r}")
            start = parse_time(a) if a.strip() else 0.0
            end = parse_time(b) if b.strip() else float("inf")
            if end <= start:
                raise ValueError(f"empty time range: {rng!r}")
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"mask image not found: {p}")
        return cls(start, end, p)


class Masks:
    def __init__(self, rules: list[MaskRule], width: int, height: int):
        self.rules = rules
        self._full: dict[Path, np.ndarray] = {}
        for r in rules:
            if r.path not in self._full:
                img = Image.open(r.path).convert("L").resize((width, height), Image.Resampling.NEAREST)
                self._full[r.path] = np.asarray(img) >= 128
        self._small: dict[tuple[Path, int, int], np.ndarray] = {}

    def rule_index(self, t: float) -> int | None:
        for i, r in enumerate(self.rules):
            if r.start <= t < r.end:
                return i
        return None

    def full(self, t: float) -> np.ndarray | None:
        i = self.rule_index(t)
        return None if i is None else self._full[self.rules[i].path]

    def small(self, t: float, w: int, h: int) -> np.ndarray | None:
        """Mask at the change-detection resolution."""
        i = self.rule_index(t)
        if i is None:
            return None
        key = (self.rules[i].path, w, h)
        if key not in self._small:
            img = Image.fromarray(self._full[key[0]].astype(np.uint8) * 255)
            self._small[key] = np.asarray(img.resize((w, h), Image.Resampling.BOX)) >= 128
        return self._small[key]

    def skips(self, t: float) -> bool:
        m = self.full(t)
        return m is not None and not m.any()

    def spec(self) -> list:
        """What the cached screen reading depends on: rules plus each image's mtime."""
        return [[r.start, None if r.end == float("inf") else r.end, str(r.path), r.path.stat().st_mtime]
                for r in self.rules]


def apply(rgb: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    """Black out what's outside the mask and crop to the white area's bounding box."""
    if mask is None:
        return rgb
    out = rgb.copy()
    out[~mask] = 0
    ys, xs = np.nonzero(mask)
    return out[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
