import os
import random
import re
import subprocess
import tempfile

import requests
from gtts import gTTS

AMAZON_HOST = "https://www.amazon.com"
AMAZON_SEARCH_PATH = "/s?k="

POETRY_HOST = "https://poetrydb.org"
POETRY_RANDOM_PATH = "/random/5/title,author,lines,linecount"

FALLBACK_EXCERPTS = [
    {
        "author": "Edgar Allan Poe",
        "book_title": "A Dream Within a Dream",
        "publisher": "Public Domain / Classic Poetry",
        "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}Edgar+Allan+Poe+Poems",
        "text_en": (
            "Take this kiss upon the brow! And, in parting from you now, "
            "Thus much let me avow: You are not wrong, who deem That my days have been a dream; "
            "Yet if hope has flown away In a night, or in a day, In a vision, or in none, Is it therefore the less gone?"
        ),
    },
    {
        "author": "Emily Dickinson",
        "book_title": "Hope is the thing with feathers",
        "publisher": "Public Domain / Classic Poetry",
        "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}Emily+Dickinson+Poems",
        "text_en": (
            "Hope is the thing with feathers that perches in the soul, "
            "and sings the tune without the words, and never stops at all. "
            "And sweetest in the gale is heard; and sore must be the storm that could abash the little bird."
        ),
    },
    {
        "author": "Robert Frost",
        "book_title": "Stopping by Woods on a Snowy Evening",
        "publisher": "Henry Holt and Company",
        "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}Robert+Frost+Poetry",
        "text_en": (
            "The woods are lovely, dark and deep, But I have promises to keep, "
            "And miles to go before I sleep, And miles to go before I sleep."
        ),
    },
    {
        "author": "F. Scott Fitzgerald",
        "book_title": "The Great Gatsby",
        "publisher": "Charles Scribner's Sons",
        "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}The+Great+Gatsby+Fitzgerald",
        "text_en": (
            "So we beat on, boats against the current, borne back ceaselessly into the past. "
            "And in that quiet moment under the pale evening lights, everything felt fragile and infinitely alive."
        ),
    },
]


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


def _tts_sync(text: str, audio_out: str):
    tts = gTTS(text=text, lang="en", tld="com", slow=False)
    tts.save(audio_out)


def render_pipeline_video(image_path: str, text_en: str) -> str:
    """Генерирует озвучку, субтитры и легкий MP4 (< 80 МБ RAM, ~2 секунды)."""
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
        # 1. Масштабируем с запасом 10% (792x1408) и плавно двигаем/приближаем кадр (наезд-откат без zoompan)
        "scale=792:1408:force_original_aspect_ratio=increase,crop=792:1408",
        "crop=720:1280:'36+24*sin(t*0.7)':'64+40*cos(t*0.5)'",
        # 2. Световые акценты: мягкое мерцание теплого света (как от камина/свечи) + киношный контраст
        "eq=contrast=1.07:saturation=1.15:brightness='0.025*sin(t*2.8)':eval=frame",
        "colorbalance=rs=0.04:gs=0.01:bs=-0.03",
        "vignette=PI/4",
        # 3. Субтитры
        f"subtitles={srt_escaped}:force_style='FontSize=15,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=55'",
    ]

    cmd = [
        "ffmpeg", "-y", "-threads", "1",
        "-loop", "1", "-framerate", "24", "-i", image_path,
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


def get_random_emotional_excerpt() -> dict:
    """Мгновенно возвращает случайный эмоциональный отрывок (PoetryDB + встроенный резерв)."""
    try:
        r = requests.get(f"{POETRY_HOST}{POETRY_RANDOM_PATH}", timeout=4)
        if r.ok and isinstance(r.json(), list):
            candidates = [p for p in r.json() if 4 <= int(p.get("linecount", 0)) <= 20]
            poem = random.choice(candidates or r.json())
            lines = [ln.strip() for ln in poem.get("lines", []) if ln.strip()]
            excerpt = " ".join(" ".join(lines[:6]).split()[:50])
            author = poem.get("author", "Classic Poet")
            title = poem.get("title", "Selected Poems")
            q_str = requests.utils.quote(f"{title} {author}")
            return {
                "author": author,
                "book_title": title,
                "publisher": "Public Domain / Classic Poetry",
                "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}{q_str}",
                "text_en": excerpt,
            }
    except Exception:
        pass

    return random.choice(FALLBACK_EXCERPTS)
