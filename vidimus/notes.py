"""Transcript -> Markdown notes (map: notes per chunk, reduce: summary on top)."""
from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .llm import LlamaServer

LANG_NAMES = {
    "sk": "Slovak", "cs": "Czech", "en": "English", "de": "German", "pl": "Polish",
    "hu": "Hungarian", "uk": "Ukrainian", "ru": "Russian", "fr": "French", "es": "Spanish",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch",
}
DETAIL_HEADING = {"sk": "Podrobné poznámky", "cs": "Podrobné poznámky", "en": "Detailed notes"}
# Summary headings are given to the model ready-made: asked to "translate the headings",
# Qwen4 kept them in English.
SUMMARY_HEADINGS = {
    "sk": ("TL;DR", "Kľúčové poznatky", "Úlohy a termíny", "Pojmy", "Obsah"),
    "cs": ("TL;DR", "Klíčové poznatky", "Úkoly a termíny", "Pojmy", "Obsah"),
    "en": ("TL;DR", "Key takeaways", "Action items & deadlines", "Glossary", "Contents"),
}
META_LABELS = {
    "sk": ("Zdroj", "Dĺžka", "Jazyk", "Spracované", "Prepis"),
    "cs": ("Zdroj", "Délka", "Jazyk", "Zpracováno", "Přepis"),
    "en": ("Source", "Duration", "Language", "Processed", "Transcript"),
}

SYSTEM = (
    "You are an expert note-taker. You turn raw speech-recognition transcripts of recordings (lectures, talks, meetings) into "
    "accurate, well-structured notes in Markdown. You never invent facts that are not in the transcript."
)

MAP_PROMPT = """Below is part {i} of {n} of an automatic transcript of a recording ({start}–{end}). Each line starts with a [H:MM:SS] timestamp.
The transcript comes from speech recognition, so it contains mis-heard words and misspellings: fix obvious errors from context (especially technical terms and product names) and write in correct {lang} spelling. If something is unclear, leave it out rather than guess.

Write detailed notes for THIS part only, in {lang}:
- Split it into topics. Each topic gets a heading `### <topic> [H:MM:SS]` with the timestamp where it starts.
- Under each heading write bullet points with the actual content: explanations, definitions, facts, numbers, names, examples, instructions, deadlines, recommendations. Be specific: prefer the concrete detail over a vague summary.
- End important bullets with a timestamp like [H:MM:SS].
- Use **bold** for key terms, sub-bullets where they help, and a code block if code or commands are dictated.
- Skip filler, greetings, repetition and off-topic chatter.
- Output only the Markdown notes, no preamble.{screen_rules}

<transcript>
{text}
</transcript>{screen}{focus}"""

SCREEN_RULES = """
- The <screen> section lists what was visible on screen during this part (slides, demos), each with its time and image path. Use it:
  slide titles help you structure the topics, take the correct spelling of terms and names from the slides, and include key slide content
  (definitions, lists, diagrams, commands) even when the speaker only mentions it briefly.
- Embed the most useful slides as `![](<image path>)` on its own line right below the bullet it supports: at most one image per topic, only slides with real content."""

FOCUS_BLOCK = """

Extra instructions from the user. Follow them; they take priority over the defaults above:
{focus}"""

# Per-part variant: without it, "add a list of terms at the end" gets added to every part.
MAP_FOCUS_BLOCK = """

Extra instructions from the user. Let them shape what you emphasise and how you write the notes for this part; they take priority over the defaults above.
Requests for whole-document sections (summaries, complete lists, glossaries, question sets) are handled separately at the end: do not add such sections here, and use only `###` headings.
{focus}"""

REDUCE_PROMPT = """Below are detailed notes made from consecutive parts of one recording ({duration} long). Write the summary block that goes at the top of the final document, in {lang}.{translate} Use this structure:

# <a short, descriptive title for the recording>

## {h0}
3–7 bullets: what the recording is about and its most important points.

## {h1}
The 5–12 most important facts, ideas or conclusions. Each one specific, ending with a [H:MM:SS] timestamp.

## {h2}
Tasks, deadlines, dates, requirements or instructions given to the viewer, with timestamps. If there are none, write one line saying so.

## {h3}
Important terms, tools or names with a one-line explanation. Leave the section out if there are none.

## {h4}
The main topics in order, each with its start timestamp.

If the user's extra instructions below ask for something specific (for example a list of all terms), add a section for it.
Use only information from the notes. Output only the Markdown, no preamble. Do not embed images.

<notes>
{notes}
</notes>{focus}"""


LATIN_SCRIPT = {"sk", "cs", "en", "de", "pl", "hu", "fr", "es", "it", "pt", "nl", "hr", "sl", "ro", "sv", "da", "no", "fi"}
# Qwen4 drifts into Cyrillic in Slavic languages ("трафіku"); this GBNF grammar makes it impossible.
NO_CYRILLIC = r"root ::= [^Ѐ-ӿ]*"


def strip_doc_sections(text: str) -> str:
    """Drop `## …` sections from a part's notes (parts use `###` only).

    Whole-document extras such as a glossary are written in the summary; without this, a
    focus like "add a list of terms at the end" also gets appended to some of the parts.
    """
    out, skipping = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            skipping = True
        elif line.startswith("### ") or line.startswith("# "):
            skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out).strip()


def ts(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def chunk_segments(segments: list[dict], minutes: float) -> list[list[dict]]:
    limit = minutes * 60
    chunks: list[list[dict]] = []
    cur: list[dict] = []
    for seg in segments:
        if cur and seg["end"] - cur[0]["start"] > limit:
            chunks.append(cur)
            cur = []
        cur.append(seg)
    if cur:
        # a short tail is merged into the previous chunk instead of standing alone
        if chunks and cur[-1]["end"] - cur[0]["start"] < limit / 3:
            chunks[-1].extend(cur)
        else:
            chunks.append(cur)
    return chunks


def render_lines(segments: list[dict]) -> str:
    return "\n".join(f"[{ts(s['start'])}] {s['text']}" for s in segments)


def write_transcript_md(transcript: dict, path: Path, title: str) -> None:
    lines = [f"# {title} (transcript)", ""]
    lines += [f"**[{ts(s['start'])}]** {s['text']}  " for s in transcript["segments"]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_screen(frames: list[dict]) -> str:
    if not frames:
        return ""
    body = "\n\n".join(f"[{ts(f['t'])}] {f['image']}\n{f['text']}" for f in frames)
    return f"\n\n<screen>\n{body}\n</screen>"


def make_notes(*, llm: LlamaServer, transcript: dict, source: dict, out_dir: Path, notes_lang: str,
               chunk_minutes: float, model_name: str, force: bool, focus: str | None,
               frames: list[dict]) -> Path:
    lang_name = LANG_NAMES.get(notes_lang, notes_lang)
    chunks = chunk_segments(transcript["segments"], chunk_minutes)
    n = len(chunks)
    focus_block = FOCUS_BLOCK.format(focus=focus) if focus else ""
    map_focus_block = MAP_FOCUS_BLOCK.format(focus=focus) if focus else ""

    # frames belong to the chunk whose time range they fall in
    bounds = [c[0]["start"] for c in chunks[1:]] + [float("inf")]
    chunk_frames: list[list[dict]] = [[] for _ in chunks]
    for f in frames:
        chunk_frames[next(i for i, b in enumerate(bounds) if f["t"] < b)].append(f)

    chunk_dir = out_dir / "chunks"
    chunk_dir.mkdir(exist_ok=True)
    meta_path = chunk_dir / "meta.json"
    meta = {"model": model_name, "chunk_minutes": chunk_minutes, "lang": notes_lang, "n": n,
            "focus": focus,
            "frames": hashlib.sha1(json.dumps(frames, sort_keys=True).encode()).hexdigest()[:12]}
    if force or not meta_path.exists() or json.loads(meta_path.read_text(encoding="utf-8")) != meta:
        for f in chunk_dir.glob("*.md"):
            f.unlink()
        (out_dir / "summary.md").unlink(missing_ok=True)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

    todo = [i for i in range(n) if not (chunk_dir / f"{i + 1:02d}.md").exists()]
    summary_path = out_dir / "summary.md"
    grammar = NO_CYRILLIC if notes_lang in LATIN_SCRIPT else None

    def map_chunk(i: int) -> None:
        seg = chunks[i]
        t0 = time.time()
        text, st = llm.chat(SYSTEM, MAP_PROMPT.format(
            i=i + 1, n=n, start=ts(seg[0]["start"]), end=ts(seg[-1]["end"]), lang=lang_name,
            text=render_lines(seg), screen_rules=SCREEN_RULES if chunk_frames[i] else "",
            screen=render_screen(chunk_frames[i]), focus=map_focus_block), grammar=grammar)
        (chunk_dir / f"{i + 1:02d}.md").write_text(strip_doc_sections(text) + "\n", encoding="utf-8")
        print(f"  part {i + 1}/{n} [{ts(seg[0]['start'])}–{ts(seg[-1]['end'])}] "
              f"{len(chunk_frames[i])} slides, {st['prompt_tokens']}→{st['completion_tokens']} tok, "
              f"{st['tok_per_s'] or 0:.0f} tok/s, {time.time() - t0:.0f}s"
              + ("  (output hit max_tokens!)" if st["finish_reason"] == "length" else ""),
              flush=True)

    with ThreadPoolExecutor(llm.parallel) as pool:
        list(pool.map(map_chunk, todo))

    if todo or not summary_path.exists():
        all_notes = "\n\n".join(
            (chunk_dir / f"{i + 1:02d}.md").read_text(encoding="utf-8") for i in range(n))
        t0 = time.time()
        summary, st = llm.chat(SYSTEM, REDUCE_PROMPT.format(
            duration=ts(transcript["duration"]), lang=lang_name, notes=all_notes, focus=focus_block,
            translate="" if notes_lang in SUMMARY_HEADINGS else f" Translate the section headings into {lang_name}.",
            **{f"h{k}": h for k, h in enumerate(SUMMARY_HEADINGS.get(notes_lang, SUMMARY_HEADINGS["en"]))}),
            max_tokens=8192, grammar=grammar)
        summary_path.write_text(summary + "\n", encoding="utf-8")
        print(f"  summary {st['prompt_tokens']}→{st['completion_tokens']} tok, "
              f"{time.time() - t0:.0f}s", flush=True)

    # assemble
    summary = summary_path.read_text(encoding="utf-8").strip()
    lines = summary.splitlines()
    if lines and lines[0].startswith("# "):
        title, body = lines[0][2:].strip(), "\n".join(lines[1:]).strip()
    else:
        title, body = source.get("title") or Path(source["path"]).stem, summary
    labels = META_LABELS.get(notes_lang, META_LABELS["en"])
    detail = "\n\n".join(
        (chunk_dir / f"{i + 1:02d}.md").read_text(encoding="utf-8").strip() for i in range(n))
    doc = "\n".join([
        f"# {title}",
        "",
        f"> {labels[0]}: `{source['path']}` · {labels[1]}: {ts(transcript['duration'])} · "
        f"{labels[2]}: {transcript['language']} · {labels[3]}: {time.strftime('%Y-%m-%d')} · "
        f"{labels[4]}: [transcript.md](transcript.md)",
        "",
        body,
        "",
        "---",
        "",
        f"## {DETAIL_HEADING.get(notes_lang, DETAIL_HEADING['en'])}",
        "",
        detail,
        "",
    ])
    notes_path = out_dir / "notes.md"
    notes_path.write_text(doc, encoding="utf-8")
    return notes_path
