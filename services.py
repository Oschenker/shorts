import asyncio
import os
import random
import re
import subprocess
import tempfile

import requests
from gtts import gTTS

VOICE = "en-US-AvaNeural"


def _fmt_srt_time(seconds: float) -> str:
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    ms = int((seconds - int(seconds)) * 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _build_srt(text: str, duration: float, srt_out: str):
    words = re.findall(r"\S+", text)
    chunks = [" ".join(words[i:i + 5]) for i in range(0, len(words), 5)]
    if not chunks:
        return
    step = duration / len(chunks)
    lines = []
    for idx, chunk in enumerate(chunks, start=1):
        lines.append(f"{idx}\n{_fmt_srt_time((idx - 1) * step)} --> {_fmt_srt_time(idx * step)}\n{chunk}\n")
    with open(srt_out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# async def _tts_async(text: str, audio_out: str):
#     communicate = edge_tts.Communicate(text, VOICE, rate="-5%", pitch="-2Hz")
#     with open(audio_out, "wb") as f:
#         async for chunk in communicate.stream():
#             if chunk["type"] == "audio":
#                 f.write(chunk["data"])



def _tts_sync(text: str, audio_out: str):
    tts = gTTS(text=text, lang="en", tld="com", slow=False)
    tts.save(audio_out)


def render_pipeline_video(image_path: str, text_en: str) -> str:
    """Быстрый и легкий рендер MP4 (< 80 МБ RAM, ~2 секунды на VPS)."""
    tmp_dir = tempfile.mkdtemp(prefix="reels_")
    audio_path = os.path.join(tmp_dir, "voice.mp3")
    srt_path = os.path.join(tmp_dir, "subs.srt")
    video_path = os.path.join(tmp_dir, "out.mp4")

    _tts_sync(text_en, audio_path)

    dur_cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", audio_path,
    ]
    duration = float(subprocess.check_output(dur_cmd).decode().strip())
    _build_srt(text_en, duration, srt_path)

    srt_escaped = srt_path.replace("\\", "/").replace(":", "\\:")
    filters = [
        "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
        "eq=contrast=1.06:brightness=-0.02:saturation=1.12",
        "vignette=PI/4",
        f"subtitles={srt_escaped}:force_style='FontSize=15,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=55'",
    ]

    cmd = [
        "ffmpeg", "-y", "-threads", "1",
        "-loop", "1", "-framerate", "12", "-i", image_path,
        "-i", audio_path,
        "-vf", ",".join(filters),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
        "-shortest", video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg error: {res.stderr[-400:]}")
    return video_path


def search_gutenberg_excerpt(query: str) -> dict | None:
    """Ищет книгу на английском в Project Gutenberg и вырезает связный отрывок ~45-55 слов."""
    api_url = "https://gutendex.com/books/"
    resp = requests.get(api_url, params={"search": query, "languages": "en"}, timeout=15).json()
    results = resp.get("results", [])
    if not results:
        return None

    book = results[0]
    author = book["authors"][0]["name"] if book.get("authors") else "Classic Author"
    title = book.get("title", "Classic Book")
    formats = book.get("formats", {})
    txt_url = formats.get("text/plain; charset=utf-8") or formats.get("text/plain; charset=us-ascii")

    excerpt = ""
    if txt_url:
        raw = requests.get(txt_url, timeout=15).text
        body = raw[len(raw) // 4 : len(raw) // 4 + 8000]
        paragraphs = [
            p.strip().replace("\r\n", " ").replace("\n", " ")
            for p in body.split("\r\n\r\n")
            if len(p.strip()) > 180
        ]
        if paragraphs:
            chosen = random.choice(paragraphs[:15])
            excerpt = " ".join(chosen.split()[:50])

    if not excerpt:
        excerpt = (
            "It is a truth universally acknowledged, that a single man in possession of a good fortune, "
            "must be in want of a wife. However little known the feelings or views of such a man may be."
        )

    amz_prefix = "https://amazon.com/s?k="
    return {
        "author": author,
        "book_title": title,
        "publisher": "Project Gutenberg / Public Domain",
        "amazon_url": f"{amz_prefix}{requests.utils.quote(title + ' ' + author)}",
        "text_en": excerpt,
    }
