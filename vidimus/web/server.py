"""Local web UI for Vidimus. Start it with `python -m vidimus.web`.

A thin layer over the CLI: a run is `python -m vidimus ...` in a child process, and its output lines
are turned into progress. The server only listens on 127.0.0.1 and refuses foreign Host/Origin headers.
"""
from __future__ import annotations

import asyncio
import atexit
import io
import json
import os
import re
import shutil
import signal
import string
import subprocess
import sys
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from markdown_it import MarkdownIt
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from .. import config
from ..cli import slugify
from ..frames import grab_frame
from ..media import probe

STATIC = Path(__file__).parent / "static"
OUT_DIR = config.OUT_DIR
OUT_DIR.mkdir(parents=True, exist_ok=True)

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".mpg", ".mpeg", ".wmv", ".flv", ".ts"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac", ".wma"}
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
STAGE_NAMES = ("Transcript", "Screen", "Notes")

app = FastAPI(title="Vidimus", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def only_local(request: Request, call_next):
    """The API can read the disk and start jobs: refuse DNS rebinding and cross-site requests."""
    host = urlsplit("//" + request.headers.get("host", "")).hostname
    if host not in LOCAL_HOSTS:
        return JSONResponse({"detail": "Local access only."}, status_code=403)
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD") and origin and urlsplit(origin).hostname not in LOCAL_HOSTS:
        return JSONResponse({"detail": "Cross-site request refused."}, status_code=403)
    return await call_next(request)


# ---------------------------------------------------------------- media helpers

@lru_cache(maxsize=32)
def _probe(path: str, mtime: float) -> dict:
    return probe(Path(path))


def _media_info(raw: str) -> tuple[Path, dict]:
    p = Path(raw).expanduser()
    if not p.is_file():
        raise HTTPException(404, f"File not found: {p}")
    try:
        return p, _probe(str(p.resolve()), p.stat().st_mtime)
    except (subprocess.CalledProcessError, ValueError):
        raise HTTPException(400, "Not a readable media file.")


@app.get("/api/health")
def health():
    problems = []
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        problems.append("ffmpeg / ffprobe not found on PATH.")
    if not config.LLAMA_SERVER.is_file():
        problems.append(f"llama-server not found: {config.LLAMA_SERVER}")
    try:
        config.find_llm_model()
    except SystemExit as e:
        problems.append(str(e))
    videos = Path.home() / "Videos"
    return {"problems": problems, "videos_dir": str(videos if videos.is_dir() else Path.home()),
            "out_dir": str(OUT_DIR)}


@app.get("/api/browse")
def browse(path: str = ""):
    if not path:
        if os.name == "nt":
            drives = [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
            return {"path": "", "parent": None,
                    "entries": [{"name": d, "type": "dir", "path": d} for d in drives]}
        path = str(Path.home())
    p = Path(path).expanduser()
    if p.is_file():
        p = p.parent
    if not p.is_dir():
        raise HTTPException(404, f"Folder not found: {p}")
    entries = []
    try:
        for e in os.scandir(p):
            try:
                if e.is_dir():
                    if not e.name.startswith((".", "$")):
                        entries.append({"name": e.name, "type": "dir", "path": e.path})
                elif (ext := Path(e.name).suffix.lower()) in VIDEO_EXT | AUDIO_EXT:
                    entries.append({"name": e.name, "type": "file", "path": e.path, "size": e.stat().st_size,
                                    "media": "audio" if ext in AUDIO_EXT else "video"})
            except OSError:
                continue
    except PermissionError:
        raise HTTPException(403, "No access to this folder.")
    entries.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
    if p.parent != p:
        parent = str(p.parent)
    else:
        parent = "" if os.name == "nt" else None
    return {"path": str(p), "parent": parent, "entries": entries}


@app.get("/api/probe")
def api_probe(path: str):
    p, info = _media_info(path)
    if not info["has_audio"]:
        raise HTTPException(400, "This file has no audio track, so there is nothing to transcribe.")
    out = OUT_DIR / slugify(p.stem)
    return {"name": p.name, "duration": info["duration"], "width": info["width"], "height": info["height"],
            "has_video": bool(info["width"]), "has_audio": info["has_audio"],
            "out_name": out.name, "has_notes": (out / "notes.md").is_file()}


@app.get("/api/frame")
def api_frame(path: str, t: float = 0.0, w: int = 1280):
    p, info = _media_info(path)
    if not info["width"]:
        raise HTTPException(400, "This file has no picture.")
    t = min(max(t, 0.0), max(info["duration"] - 0.2, 0.0))
    try:
        rgb = grab_frame(p, t, info["width"], info["height"])
    except (subprocess.CalledProcessError, ValueError):
        raise HTTPException(400, "Could not read a frame at this time.")
    img = Image.fromarray(rgb)
    w = min(max(w, 320), info["width"])
    if img.width > w:
        img = img.resize((w, round(img.height * w / img.width)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return Response(buf.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


# ---------------------------------------------------------------- jobs

class MaskIn(BaseModel):
    start: float | None = Field(None, ge=0)  # seconds, None = from the beginning
    end: float | None = Field(None, ge=0)  # seconds, None = to the end
    kind: Literal["region", "skip"] = "region"
    rect: list[float] | None = None  # x, y, width, height as fractions of the frame


class JobIn(BaseModel):
    video: str
    focus: str = ""
    hint: str = ""
    language: str = Field("", pattern=r"^([a-z]{2,3})?$")
    notes_lang: str = Field("", pattern=r"^([a-z]{2,3})?$")
    no_frames: bool = False
    max_frames: int = Field(150, ge=1, le=1000)
    redo: Literal["", "notes", "all"] = ""
    masks: list[MaskIn] = []


RE_STAGE = re.compile(r"^\[(\d)/3\]")
RE_TRANSCRIBE = re.compile(r"transcribing… (\d+)%")
RE_READ = re.compile(r"read (\d+)/(\d+) frames")
RE_PART = re.compile(r"part (\d+)/(\d+) \[")
RE_SUMMARY = re.compile(r"^\s*summary \d")


class Job:
    def __init__(self, video: Path, out_dir: Path, no_frames: bool):
        self.id = uuid.uuid4().hex[:8]
        self.video = video.name
        self.out_dir = out_dir
        self.no_frames = no_frames
        self.state = "running"  # running | done | failed | cancelled
        self.stages = [{"name": n, "state": "pending", "pct": 0, "text": ""} for n in STAGE_NAMES]
        self.lines: list[str] = []
        self.error = ""
        self.started = time.time()
        self.finished: float | None = None
        self.cancelled = False
        self.proc: subprocess.Popen | None = None
        self._parts = [0, 0]  # finished, total

    def snapshot(self) -> dict:
        return {"id": self.id, "state": self.state, "video": self.video, "out_name": self.out_dir.name,
                "stages": self.stages, "error": self.error,
                "elapsed": (self.finished or time.time()) - self.started}

    def feed(self, line: str) -> None:
        """Turn one output line of the CLI into stage progress."""
        s = self.stages
        if m := RE_STAGE.match(line):
            n = int(m.group(1)) - 1
            for st in s[:n]:  # everything before is finished, or was never started
                if st["state"] == "pending":
                    st["state"] = "skipped"
                elif st["state"] == "running":
                    st.update(state="done", pct=100)
            cached = "cached" in line
            s[n].update(state="cached" if cached else "running", pct=100 if cached else 0)
        elif m := RE_TRANSCRIBE.search(line):
            s[0].update(pct=int(m.group(1)), text=f"{m.group(1)} %")
        elif m := RE_READ.search(line):
            done, total = int(m.group(1)), int(m.group(2))
            s[1].update(pct=round(100 * done / total), text=f"{done} / {total} frames")
        elif m := RE_PART.search(line):
            self._parts[0] += 1
            self._parts[1] = int(m.group(2))
            done, total = self._parts
            s[2].update(pct=min(95, round(100 * done / total)), text=f"{done} / {total} parts")
        elif RE_SUMMARY.match(line):
            s[2].update(pct=100, text="summary written")

    def finish(self, rc: int) -> None:
        if self.cancelled:
            self.state = "cancelled"
        elif rc == 0:
            self.state = "done"
        else:
            self.state = "failed"
            noise = ("  ", "[", "Traceback", "File ")
            self.error = next((ln for ln in reversed(self.lines) if ln.strip() and not ln.startswith(noise)),
                              f"Exited with code {rc}.")
        for st in self.stages:
            if st["state"] == "running":
                st["state"] = {"done": "done", "failed": "failed", "cancelled": "cancelled"}[self.state]
                if self.state == "done":
                    st["pct"] = 100
        self.finished = time.time()


CURRENT: Job | None = None
_lock = threading.Lock()


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop the run and everything it started (Whisper process, ffmpeg, llama-server)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass


atexit.register(lambda: CURRENT and CURRENT.proc and kill_tree(CURRENT.proc))


def _run_job(job: Job, cmd: list[str]) -> None:
    env = {**os.environ, "PYTHONPATH": str(config.ROOT), "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    rc = -1
    try:
        job.proc = subprocess.Popen(cmd, cwd=config.ROOT, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, **kwargs)
        for raw in job.proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            job.feed(line)
            job.lines.append(line)
        rc = job.proc.wait()
    except Exception as e:  # the process could not even start
        job.lines.append(f"Could not start the run: {e}")
    job.finish(rc)


def _write_mask(out_dir: Path, width: int, height: int, m: MaskIn) -> Path:
    """Black/white PNG for one rule. Named by content, so the same area is not rewritten
    (the CLI caches the screen reading by mask file and modification time)."""
    folder = out_dir / "masks"
    folder.mkdir(exist_ok=True)
    box = None
    if m.kind == "region":
        if not m.rect or len(m.rect) != 4:
            raise HTTPException(400, "A watch area needs a rectangle: drag on the preview to draw it.")
        x, y, w, h = m.rect
        if not (0 <= x < 1 and 0 <= y < 1 and w > 0 and h > 0):
            raise HTTPException(400, "Invalid rectangle.")
        x0, y0 = round(x * width), round(y * height)
        x1, y1 = min(width, max(x0 + 1, round((x + w) * width))), min(height, max(y0 + 1, round((y + h) * height)))
        box = (x0, y0, x1, y1)
    name = "skip" if box is None else "area_{}_{}_{}_{}".format(*box)
    path = folder / f"{name}_{width}x{height}.png"
    if not path.exists():
        img = Image.new("L", (width, height), 0)
        if box:
            ImageDraw.Draw(img).rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=255)
        img.save(path)
    return path


@app.post("/api/jobs")
def start_job(body: JobIn):
    global CURRENT
    with _lock:
        if CURRENT and CURRENT.state == "running":
            raise HTTPException(409, "A run is already in progress.")
        video, info = _media_info(body.video)
        if not info["has_audio"]:
            raise HTTPException(400, "This file has no audio track.")
        if not info["width"]:  # audio file: speech only, whatever the form says
            body.no_frames = True
        out_dir = OUT_DIR / slugify(video.stem)
        out_dir.mkdir(parents=True, exist_ok=True)

        args = [str(video), "--max-frames", str(body.max_frames)]
        for flag, value in (("--focus", body.focus.strip()), ("--hint", body.hint.strip()),
                            ("--language", body.language), ("--notes-lang", body.notes_lang),
                            ("--redo", body.redo)):
            if value:
                args += [flag, value]
        if body.no_frames:
            args.append("--no-frames")
        else:
            spans = sorted((m.start or 0, float("inf") if m.end is None else m.end) for m in body.masks)
            if any(b[0] < a[1] for a, b in zip(spans, spans[1:])):
                raise HTTPException(400, "Screen-area periods must not overlap.")
            for m in body.masks:
                if m.start is not None and m.end is not None and m.end <= m.start:
                    raise HTTPException(400, "A time range must end after it starts.")
                png = _write_mask(out_dir, info["width"], info["height"], m)
                a = f"{m.start or 0:.3f}"  # never empty: argparse would read "-=path" as a flag
                b = "" if m.end is None else f"{m.end:.3f}"
                args += ["--mask", f"{a}-{b}={png}"]

        job = Job(video, out_dir, body.no_frames)
        CURRENT = job
        threading.Thread(target=_run_job, args=(job, [sys.executable, "-u", "-m", "vidimus", *args]),
                         daemon=True).start()
        return job.snapshot()


def _job(job_id: str) -> Job:
    if not CURRENT or CURRENT.id != job_id:
        raise HTTPException(404, "No such run.")
    return CURRENT


@app.get("/api/jobs/current")
def current_job():
    return CURRENT.snapshot() if CURRENT else None


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    job = _job(job_id)
    if job.state != "running" or job.proc is None:
        raise HTTPException(409, "The run is not running.")
    job.cancelled = True
    kill_tree(job.proc)
    return job.snapshot()


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str):
    """Server-sent events: all log lines so far, then new ones, each with the current progress."""
    job = _job(job_id)

    async def stream():
        sent = 0
        while True:
            finished = job.state != "running"  # read first: lines are always appended before the state changes
            lines = job.lines[sent:]
            sent += len(lines)
            yield "data: " + json.dumps({"lines": lines, "job": job.snapshot()}, ensure_ascii=False) + "\n\n"
            if finished:
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- finished notes

_MD = MarkdownIt("commonmark", {"html": False}).enable("table")


def _result_dir(name: str) -> Path:
    d = OUT_DIR / name
    if name in ("", ".", "..") or Path(name).name != name or not (d / "notes.md").is_file():
        raise HTTPException(404, "Notes not found.")
    return d


@app.get("/api/results")
def results():
    items = []
    for d in OUT_DIR.iterdir():
        notes = d / "notes.md"
        if not notes.is_file():
            continue
        title = next((ln[2:].strip() for ln in notes.read_text(encoding="utf-8").splitlines()
                      if ln.startswith("# ")), d.name)
        try:
            duration = json.loads((d / "source.json").read_text(encoding="utf-8")).get("duration")
        except (OSError, ValueError):
            duration = None
        items.append({"name": d.name, "title": title, "duration": duration, "mtime": notes.stat().st_mtime})
    return sorted(items, key=lambda x: -x["mtime"])


@app.get("/api/results/{name}")
def result(name: str):
    d = _result_dir(name)
    base = f"/files/{quote(name)}/"
    md = (d / "notes.md").read_text(encoding="utf-8")
    md = md.replace("](frames/", f"]({base}frames/").replace("](transcript.md)", f"]({base}transcript.md)")
    return {"name": name, "html": _MD.render(md)}


@app.post("/api/open/{name}")
def open_folder(name: str):
    d = _result_dir(name)
    if os.name == "nt":
        os.startfile(d)  # noqa: S606 - a folder under our own output directory
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(d)])
    return {"ok": True}


app.mount("/files", StaticFiles(directory=OUT_DIR), name="files")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})
