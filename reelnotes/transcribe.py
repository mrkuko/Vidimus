"""Speech -> timestamped transcript with faster-whisper.

Run as its own process (python -m reelnotes.transcribe VIDEO OUT.json) so that all GPU
memory is released when it exits, before the LLM is loaded.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
from pathlib import Path


def _add_cuda_dlls() -> None:
    """CTranslate2 needs cublas64_12.dll; it comes from the nvidia-cublas-cu12 wheel (Windows only)."""
    if os.name != "nt":
        return
    for d in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
        os.add_dll_directory(d)
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")


def transcribe(video: Path, out_json: Path, model_name: str, language: str | None, batch_size: int,
               hint: str | None = None) -> None:
    _add_cuda_dlls()
    from faster_whisper import BatchedInferencePipeline, WhisperModel

    from .media import SAMPLE_RATE, load_audio

    t0 = time.time()
    audio = load_audio(video)
    duration = len(audio) / SAMPLE_RATE
    print(f"  audio decoded: {duration / 60:.1f} min ({time.time() - t0:.0f}s)", flush=True)

    try:
        model = WhisperModel(model_name, device="cuda", compute_type="float16")
        device = "cuda"
    except Exception as e:  # no GPU / CUDA problem: still works, just slower
        print(f"  CUDA unavailable ({e}); falling back to CPU int8", flush=True)
        model = WhisperModel(model_name, device="cpu", compute_type="int8")
        device = "cpu"

    lang_prob = None
    if not language:
        language, lang_prob, _ = model.detect_language(
            audio, vad_filter=True, language_detection_segments=4)
        print(f"  language: {language} (p={lang_prob:.2f})", flush=True)

    pipeline = BatchedInferencePipeline(model)
    segments_iter, _info = pipeline.transcribe(
        audio, language=language, batch_size=batch_size if device == "cuda" else 4,
        initial_prompt=hint)  # domain vocabulary helps Whisper spell technical terms

    t1 = time.time()
    segments, last_pct = [], -1
    for s in segments_iter:
        text = s.text.strip()
        if text:
            segments.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": text})
        pct = int(100 * s.end / max(duration, 1))
        if pct // 10 > last_pct // 10:
            print(f"  transcribing… {pct}%", flush=True)
            last_pct = pct
    elapsed = time.time() - t1
    print(f"  transcribed in {elapsed:.0f}s ({duration / max(elapsed, 1e-6):.0f}x realtime), "
          f"{len(segments)} segments", flush=True)

    out_json.write_text(json.dumps({
        "language": language,
        "language_probability": lang_prob,
        "duration": duration,
        "model": model_name,
        "device": device,
        "segments": segments,
    }, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("video", type=Path)
    ap.add_argument("out_json", type=Path)
    ap.add_argument("--model", default="large-v3")
    ap.add_argument("--language", default=None)
    ap.add_argument("--batch-size", type=int, default=16)
    ap.add_argument("--hint", default=None)
    a = ap.parse_args()
    transcribe(a.video, a.out_json, a.model, a.language, a.batch_size, a.hint)


if __name__ == "__main__":
    main()
