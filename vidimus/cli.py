"""vidimus VIDEO  ->  out/<name>/{transcript.json, transcript.md, notes.md}"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .frames import describe_frames, frame_name, grab_frame, load_cached
from .masks import MaskRule, Masks, parse_time
from .llm import LlamaServer
from .media import probe
from .notes import make_notes, ts, write_transcript_md


def slugify(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name, flags=re.UNICODE).strip("_") or "video"


def main(argv: list[str] | None = None) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="vidimus", description="Video -> transcript -> Markdown notes, fully local.")
    ap.add_argument("video", type=Path)
    ap.add_argument("--out", type=Path, help=f"output folder (default: {config.OUT_DIR}\\<video name>)")
    ap.add_argument("--language", help="spoken language code, e.g. sk, cs, en (default: auto-detect)")
    ap.add_argument("--notes-lang", help="language of the notes (default: same as the video)")
    ap.add_argument("--hint", help='domain words to help speech recognition, e.g. "Cisco, Packet Tracer, OSPF, VLAN"')
    ap.add_argument("--focus", help='extra instructions for the notes, e.g. "focus on terms and exam questions"')
    ap.add_argument("--no-frames", action="store_true", help="ignore what is on screen (audio only)")
    ap.add_argument("--max-frames", type=int, default=150, help="max screen changes to read (default 150)")
    ap.add_argument("--mask", action="append", default=[], metavar="[START-END=]IMAGE",
                    help="black/white image: only the white area is watched and read. Repeat with time ranges, "
                         "e.g. --mask 0:00-30:00=slides.png --mask 30:00-=demo.png (all black = skip that period)")
    ap.add_argument("--snapshot", action="append", default=[], metavar="TIME",
                    help="save a full-size frame at TIME (e.g. 45:00) to paint a mask on, then exit")
    ap.add_argument("--whisper-model", default=config.WHISPER_MODEL)
    ap.add_argument("--llm-model", help=f"GGUF path (default: first model in {config.MODELS_DIR})")
    ap.add_argument("--ctx", type=int, default=config.CTX_SIZE, help="LLM context size")
    ap.add_argument("--chunk-minutes", type=float, default=config.CHUNK_MINUTES)
    ap.add_argument("--transcribe-only", action="store_true")
    ap.add_argument("--redo", choices=["all", "notes"], help="ignore cached results")
    a = ap.parse_args(argv)

    video = a.video.expanduser()
    if not video.is_file():
        raise SystemExit(f"Not a file: {video}")
    out_dir = a.out or config.OUT_DIR / slugify(video.stem)
    out_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.time()

    source = probe(video)
    if not source["has_audio"]:
        raise SystemExit("This video has no audio track.")
    (out_dir / "source.json").write_text(json.dumps(source, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Vidimus: {video.name} ({ts(source['duration'])}) -> {out_dir}")
    if not source["width"]:  # an audio file: there is no picture to read
        if a.snapshot or a.mask:
            raise SystemExit("--snapshot and --mask need a picture, and this file is audio only.")
        if not a.no_frames:
            print("  audio only: the screen step is skipped")
        a.no_frames = True

    if a.snapshot:
        from PIL import Image
        snap_dir = out_dir / "snapshots"
        snap_dir.mkdir(exist_ok=True)
        for spec in a.snapshot:
            t = parse_time(spec)
            path = snap_dir / frame_name(t, "png")
            Image.fromarray(grab_frame(video, t, source["width"], source["height"])).save(path)
            print(f"  {path}")
        print("Paint white over what should be read, black over the rest, save as PNG and pass it with --mask.")
        return

    try:
        masks = Masks([MaskRule.parse(m) for m in a.mask], source["width"], source["height"]) if a.mask else None
    except ValueError as e:
        raise SystemExit(f"--mask: {e}")

    # 1. transcript (separate process, so Whisper's VRAM is fully freed afterwards)
    tr_json = out_dir / "transcript.json"
    if a.redo == "all" or not tr_json.exists():
        print(f"[1/3] Transcribing with Whisper {a.whisper_model}…", flush=True)
        cmd = [sys.executable, "-m", "vidimus.transcribe", str(video), str(tr_json),
               "--model", a.whisper_model]
        if a.language:
            cmd += ["--language", a.language]
        if a.hint:
            cmd += ["--hint", a.hint]
        env = {**os.environ, "PYTHONPATH": str(config.ROOT), "PYTHONIOENCODING": "utf-8"}
        if subprocess.run(cmd, env=env, cwd=config.ROOT).returncode != 0:
            raise SystemExit("Transcription failed.")
    else:
        print("[1/3] Transcript cached.")
    transcript = json.loads(tr_json.read_text(encoding="utf-8"))
    write_transcript_md(transcript, out_dir / "transcript.md", source.get("title") or video.stem)
    if a.transcribe_only:
        print(f"Done in {time.time() - t_start:.0f}s: {out_dir / 'transcript.md'}")
        return

    # 2 + 3. screen and notes, one llama-server (started only if something is not cached)
    model = config.find_llm_model(a.llm_model)
    mmproj = None if a.no_frames else config.find_mmproj(model)
    if not a.no_frames and not mmproj:
        print(f"  (no mmproj-*.gguf next to {model.name}: skipping the screen, audio only)")
    with LlamaServer(config.LLAMA_SERVER, model, a.ctx, out_dir / "llama-server.log", mmproj=mmproj) as llm:
        frames: list[dict] = []
        if mmproj:
            cached = None if a.redo == "all" else load_cached(out_dir / "frames.json", masks.spec() if masks else None)
            if cached is None:
                print("[2/3] Reading the screen (slides, demos)" + (" through masks" if masks else "") + "…", flush=True)
                frames = describe_frames(video, out_dir, llm, a.max_frames, a.focus,
                                         source["width"], source["height"], masks)
            else:
                print("[2/3] Screen cached.")
                frames = cached

        print(f"[3/3] Writing notes with {model.name}…", flush=True)
        notes = make_notes(
            llm=llm, transcript=transcript, source=source, out_dir=out_dir,
            notes_lang=a.notes_lang or transcript["language"], chunk_minutes=a.chunk_minutes,
            model_name=model.name, force=a.redo is not None, focus=a.focus, frames=frames,
        )
    print(f"Done in {(time.time() - t_start) / 60:.1f} min: {notes}")
