"""Run llama.cpp's llama-server for the duration of a job and talk to it.

The server starts lazily on the first request, so a fully cached rerun never loads the model,
and one server instance serves both the frame descriptions and the notes.
"""
from __future__ import annotations

import base64
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

import httpx

# Qwen4 recommended non-thinking sampling, but presence_penalty lowered from 1.5 to 0.5:
# at 1.0 Slovak notes already picked up Cyrillic letters ("skratок").
SAMPLING = {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0, "presence_penalty": 0.5}
IMAGE_MAX_TOKENS = 1536  # enough to read slide text on a 1080p screen recording
PARALLEL = 4  # requests served at once; MoE generation is memory-bound, so batching is nearly free

_THINK = re.compile(r"<think>.*?</think>\s*", re.S)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LlamaServer:
    def __init__(self, exe: Path, model: Path, ctx: int, log_path: Path,
                 mmproj: Path | None = None, parallel: int = PARALLEL, startup_timeout: int = 900):
        self.exe, self.model, self.ctx, self.log_path = exe, model, ctx, log_path
        self.parallel = parallel
        self.mmproj = mmproj
        self.startup_timeout = startup_timeout
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self._log = None
        self._start_lock = threading.Lock()

    def __enter__(self) -> "LlamaServer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _start(self) -> None:
        if not self.exe.is_file():
            raise SystemExit(f"llama-server not found: {self.exe}")
        cmd = [
            str(self.exe), "-m", str(self.model),
            "--host", "127.0.0.1", "--port", str(self.port),
            # one shared KV pool (-c) for all slots, so a single long request can still use all of it
            "-c", str(self.ctx), "-np", str(self.parallel), "--kv-unified",
            "--fit", "on",           # auto-split layers / MoE experts between VRAM and RAM
            "--jinja", "--no-webui",
        ]
        if self.mmproj:
            cmd += ["--mmproj", str(self.mmproj), "--image-max-tokens", str(IMAGE_MAX_TOKENS)]
        else:
            cmd += ["--no-mmproj"]
        self._log = open(self.log_path, "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            cmd, stdout=self._log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        t0 = time.time()
        while True:
            if self.proc.poll() is not None:
                self._log.flush()
                tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
                raise SystemExit(f"llama-server exited with code {self.proc.returncode}.\n{tail}")
            try:
                if httpx.get(f"{self.url}/health", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.time() - t0 > self.startup_timeout:
                self.close()
                raise SystemExit(f"llama-server did not become ready in {self.startup_timeout}s; see {self.log_path}")
            time.sleep(1)
        print(f"  llama-server ready in {time.time() - t0:.0f}s", flush=True)

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        if self._log:
            self._log.close()
            self._log = None

    def chat(self, system: str | None, user: str, max_tokens: int = 4096,
             images: list[Path] | None = None, grammar: str | None = None) -> tuple[str, dict]:
        with self._start_lock:
            if self.proc is None:
                self._start()
        content: str | list = user
        if images:
            content = [{"type": "text", "text": user}] + [
                {"type": "image_url", "image_url": {
                    "url": "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()}}
                for p in images
            ]
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": content}]
        body = {
            "messages": messages,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
            **SAMPLING,
        }
        if grammar:
            body["grammar"] = grammar
        r = httpx.post(f"{self.url}/v1/chat/completions", json=body, timeout=None)
        r.raise_for_status()
        data = r.json()
        choice = data["choices"][0]
        text = _THINK.sub("", choice["message"].get("content") or "").strip()
        stats = {
            "prompt_tokens": data.get("usage", {}).get("prompt_tokens"),
            "completion_tokens": data.get("usage", {}).get("completion_tokens"),
            "tok_per_s": (data.get("timings") or {}).get("predicted_per_second"),
            "finish_reason": choice.get("finish_reason"),
        }
        return text, stats
