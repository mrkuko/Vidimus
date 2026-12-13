# Vidimus

Turn a video file into structured Markdown notes, using only local AI.

*Vidimus* is Latin for "we have seen". It was also the name for a certified written copy of a document.

```
video.mp4 ──► speech-to-text ──► transcript with timestamps ─┐
          └─► screen changes ─► what's on the slides/screen ─┴─► LLM ──► notes.md (+ screenshots)
```

- **Fully local:** no cloud APIs and no uploads. Whisper and the LLM both run on your GPU.
- **All in one:** one command, from the video file to finished notes. Nothing to prepare by hand.
- **Reads the screen:** slides, diagrams, code and app demos are read by a vision model. They fix the spelling of
  terms the speech recognition got wrong, and the important slides are embedded as images.
- **Steerable:** `--focus "…"` tells the model what to pay attention to.
- **Any language** Whisper knows. The notes are written in the video's language unless you choose another.
- **Audio files too** (mp3, m4a, wav, flac…): there is no picture, so the screen step is skipped automatically.

## Output

For each video, `out/<video name>/` contains:

| File | What |
|---|---|
| `notes.md` | Title, TL;DR, key takeaways, action items & deadlines, terms, contents, then detailed notes with `[H:MM:SS]` timestamps and embedded slides |
| `transcript.md` / `transcript.json` | The full timestamped transcript |
| `frames/`, `frames.json` | Kept screenshots and what the vision model read on each |
| `chunks/`, `summary.md` | Cached LLM outputs. A rerun only redoes what's missing. |
| `llama-server.log` | For debugging the LLM stage |

## Usage

```powershell
.\vidimus.cmd "C:\path\to\lecture.mp4"           # Windows
python -m vidimus /path/to/lecture.mp4             # any OS, from the repo folder with the venv active
```

| Flag | Effect |
|---|---|
| `--focus "…"` | Extra instructions, appended to every prompt with priority (see below) |
| `--notes-lang en` | Language of the notes (default: same as the video) |
| `--language sk` | Spoken language (default: auto-detect) |
| `--hint "Cisco, OSPF, VLAN"` | Domain words that help speech recognition spell technical terms |
| `--no-frames` | Speech only: don't read the screen (faster). Automatic for audio files. |
| `--max-frames 150` | Cap on how many screen changes are read |
| `--mask [START-END=]IMAGE` | Only watch and read the white area of a black/white image. Repeat it for different periods (see below). |
| `--snapshot 45:00` | Save a full-size frame to paint a mask on, then exit |
| `--redo notes` / `--redo all` | Ignore cached results |
| `--transcribe-only` | Stop after the transcript |
| `--llm-model PATH.gguf` | Use a different GGUF model |
| `--whisper-model large-v3-turbo` | Use a different Whisper model |
| `--ctx 65536`, `--chunk-minutes 8` | LLM context size, and transcript minutes per notes chunk |

### Web UI

A small local web interface for the same pipeline: pick a video, type the focus, draw the screen areas to read, and watch the progress.
It runs only on your machine (`127.0.0.1`) and needs no internet.

```powershell
.venv\Scripts\python -m pip install -r requirements-web.txt   # once
.\vidimus-web.cmd                                              # or: python -m vidimus.web  (--port 8765, --no-browser)
```

- **New run:** the same options as the CLI. The mode is **Speech + screen** or **Speech only**. Speech only is faster,
  and it is the only mode for audio files. **Screen areas** replace painting mask images by hand:
  - Drag on the picture to mark the part to read. Move it or resize it by its corners.
  - The timeline below the picture shows the **periods**. Click or drag it to move through the video. Drag a period's
    edges to change it, or type the times. Periods never overlap. A new period that would start inside another one
    starts at that period's end.
  - Time outside every period reads the whole screen, so you only mark what differs. A period can also skip the screen.
  - Vidimus writes the black/white masks itself and remembers the periods for each video.
- **Notes:** all finished results are listed and rendered with their slides. Download the Markdown or open the folder.
- A run is a normal `python -m vidimus` process, so the CLI and the UI share the same cache and output folders.
  Cancel stops Whisper, ffmpeg and `llama-server` together. Only one run at a time, since they share the GPU.

### Steering with `--focus`

```powershell
.\vidimus.cmd lecture.mp4 --redo notes --focus "Focus on technical terms and abbreviations; define each one precisely and end with a complete list of terms."
.\vidimus.cmd lecture.mp4 --redo notes --focus "Write it as exam prep: end with 15 review questions and their answers."
.\vidimus.cmd lecture.mp4 --redo notes --focus "List every command that was said or shown on screen."
```

With `--redo notes`, the transcript and screen reading are reused, so only the notes are rewritten.
Requests for whole-document sections (a list of terms, review questions) go into the summary once, not into every part.

### Masking part of the screen: `--mask`

Screen recordings often show more than the content: a video-call grid, a chat, a clock. Each of these can trigger a
"screen changed" frame or end up in a screenshot. A mask is a black-and-white image: **white = watch and read this area,
black = ignore it.**

1. Export a frame to paint on:
   ```powershell
   .\vidimus.cmd lecture.mp4 --snapshot 45:00 --snapshot 1:20:00   # -> out/<video>/snapshots/*.png
   ```
2. In any image editor, paint the area you care about white and everything else black, then save it as PNG.
   Any size works: the mask is stretched to the video's resolution.
3. Pass it to the run. Use one mask for the whole video, or different masks for different time periods:
   ```powershell
   .\vidimus.cmd lecture.mp4 --mask slides.png
   .\vidimus.cmd lecture.mp4 --mask 0:00-30:00=slides.png --mask 30:00-=simulator.png
   .\vidimus.cmd lecture.mp4 --mask 0:00-5:00=black.png --mask 5:00-=slides.png   # all black = skip that period
   ```

Times are `H:MM:SS`, `M:SS` or seconds. Leave out the end for "to the end" (`30:00-`). Write `0:00` for the beginning,
because a value starting with `-` would be read as a flag.
The first matching rule wins, and where none matches the whole frame is used. Screen changes are detected inside the
white area only. The vision model and the screenshots in the notes get the frame cropped to it, which also makes
screen reading faster (fewer image tokens). After you change the masks, the screen is read again automatically.

## How it works

1. **Transcribe.** ffmpeg decodes the audio and [faster-whisper](https://github.com/SYSTRAN/faster-whisper) `large-v3`
   transcribes it on the GPU (batched, with VAD). This runs in its own process, so its VRAM is freed before the LLM loads.
2. **Read the screen.** Only keyframes are decoded, so a 1–2 hour video takes seconds. A frame is kept when the screen changed
   and the next keyframe looks the same, so transitions are skipped. The vision model reads each kept frame. Frames with
   nothing informative are dropped, and so are repeats of the same slide.
3. **Write notes.** Vidimus starts [llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server` with 4 parallel slots.
   The transcript is split into ~8-minute parts, and each part is written up with the slides shown during it (map). A final call
   writes the summary on top (reduce). The server is stopped at the end.

Measured on a Ryzen 9 9900X, 64 GB RAM and RTX 5070 Ti 16 GB, for a 1h42m lecture with slides: transcript in ~70 s,
screen reading in ~10 min (60 frames), notes in ~8 min. With `--no-frames`, the whole run takes ~7 min.

## Setup

Requirements: an NVIDIA GPU (12–16 GB VRAM recommended, ≥ 32 GB RAM for the default model),
Python 3.10+, and [ffmpeg](https://ffmpeg.org/) on `PATH`.
The models are **not** included in this repo. Download them as described below.

### 1. Python environment

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt     # Linux/macOS: .venv/bin/python -m pip ...
```

The Whisper model (~3 GB) downloads itself to the Hugging Face cache on the first run.

### 2. llama.cpp

Download a prebuilt `llama-server` from the [llama.cpp releases](https://github.com/ggml-org/llama.cpp/releases).
On Windows with an NVIDIA GPU, get both of these from the same release and unzip them into `tools/llama.cpp/`:

- `llama-<build>-bin-win-cuda-<version>-x64.zip`
- `cudart-llama-bin-win-cuda-<version>-x64.zip`

Pick a CUDA version your driver supports (`nvidia-smi` shows it top right). RTX 50-series (Blackwell) cards need CUDA 12.8 or newer.

Vidimus looks for `tools/llama.cpp/llama-server(.exe)` first, then for `llama-server` on `PATH`.
You can also set `VIDIMUS_LLAMA_SERVER` to its full path.

### 3. LLM (GGUF)

The default is **Qwen4-35B-A3B**: a mixture-of-experts model with only 3B parameters active per token, so it's fast.
It also has a vision encoder, so the same model reads the screen. Download from
[unsloth/Qwen4-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF):

- `UD-Q4_K_M/` – both shards (`…-00001-of-00002.gguf`, `…-00002-of-00002.gguf`), ~35 GB
- `mmproj-F16.gguf` – the vision encoder, 0.9 GB (skip it if you only want audio)

Put them in `~/.cache/vidimus/models/` (Windows: `%USERPROFILE%\.cache\vidimus\models\`), or point `VIDIMUS_MODELS`
at another folder. For example, with the Hugging Face CLI:

```powershell
pip install -U huggingface_hub
hf download unsloth/Qwen4-35B-A3B-GGUF --include "UD-Q4_K_M/*" "mmproj-F16.gguf" --local-dir "$env:USERPROFILE\.cache\vidimus\models"
```

Tips:
- **Keep the model on an SSD.** Qwen4's n-gram "Engram" table is memory-mapped and read at random while generating,
  which is slow on a hard disk.
- `llama-server --fit on` splits the model between VRAM and RAM automatically, so there are no layer counts to tune.
- The first `.gguf` in the models folder is used (`mmproj*` files are recognised as vision encoders).
  For another model, pass `--llm-model`. With less memory, a smaller model such as
  [MiniCPM5-15B-A2.5B](https://huggingface.co/bartowski/MiniCPM5-15B-A2.5B-GGUF) fits fully in VRAM.

### Troubleshooting

| Problem | Fix |
|---|---|
| `Library cublas64_12.dll is not found` | `pip install nvidia-cublas-cu12` (in `requirements.txt`). CTranslate2 is built for CUDA 12, and a newer driver runs it fine. |
| `no kernel image is available` | Your llama.cpp build is too old for your GPU: use a newer CUDA build |
| Odd Cyrillic letters in Slovak/Czech notes | Already prevented by a grammar for Latin-script languages. If it shows up in another language, add the language code to `LATIN_SCRIPT` in `vidimus/notes.py`. |
| Notes stopped mid-sentence | Raise `--ctx`, or lower `--chunk-minutes` |

## Limitations

- The LLM can add facts that are not in the video, or get a definition wrong. Check anything important against the transcript.
- Speaker names (diarization) are not supported yet.
- Input is a local file. Download online videos first, for example with `yt-dlp`.

## License

Copyright © 2026 mrkuko. Licensed under the [GNU General Public License v3.0 or later](LICENSE).

This covers the Vidimus code only. The models and tools you download (Whisper, Qwen4, llama.cpp) keep their own licenses.
