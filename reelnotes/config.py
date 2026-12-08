"""Paths and defaults. Override any of them with CLI flags or environment variables."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# LLM weights live on the SSD: Qwen4's n-gram "Engram" table is memory-mapped and read
# at random during generation, which is slow on a spinning disk.
MODELS_DIR = Path(os.environ.get("REELNOTES_MODELS", Path.home() / ".cache" / "reelnotes" / "models"))


def _default_llama_server() -> Path:
    """tools/llama.cpp/ inside the repo first, then llama-server on PATH."""
    for name in ("llama-server.exe", "llama-server"):
        p = ROOT / "tools" / "llama.cpp" / name
        if p.is_file():
            return p
    found = shutil.which("llama-server")
    return Path(found) if found else ROOT / "tools" / "llama.cpp" / "llama-server.exe"


LLAMA_SERVER = Path(os.environ.get("REELNOTES_LLAMA_SERVER") or _default_llama_server())
OUT_DIR = Path(os.environ.get("REELNOTES_OUT", ROOT / "out"))

WHISPER_MODEL = "large-v3"  # turbo is faster but noticeably worse on Slovak/Czech
CTX_SIZE = 65536  # shared by the parallel slots; Qwen4's KV cache is small
CHUNK_MINUTES = 8.0


def find_llm_model(explicit: str | None = None) -> Path:
    """Return the GGUF to load: an explicit path, or the first model found in MODELS_DIR.

    For split models (…-00001-of-00002.gguf) llama.cpp only needs the first shard.
    """
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise SystemExit(f"LLM model not found: {p}")
        return p
    candidates = sorted(
        p for p in MODELS_DIR.rglob("*.gguf")
        if "mmproj" not in p.name.lower() and ("-of-" not in p.name or "-00001-of-" in p.name)
    )
    if not candidates:
        raise SystemExit(f"No .gguf model in {MODELS_DIR}. Pass --llm-model or set REELNOTES_MODELS.")
    return candidates[0]


def find_mmproj(model: Path) -> Path | None:
    """The vision encoder (mmproj*.gguf) next to the model, else anywhere in MODELS_DIR."""
    found = sorted(model.parent.glob("mmproj*.gguf")) or sorted(MODELS_DIR.rglob("mmproj*.gguf"))
    return found[0] if found else None
