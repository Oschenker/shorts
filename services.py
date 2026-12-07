import math
import os
import random
import re
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.files.base import ContentFile
from gtts import gTTS

PROXYAPI_KEY = os.environ.get("LLM_API_KEY", "")
PROXYAPI_BASE_URL = os.environ.get("LLM_BASE_URL", "")
TTS_MODEL = "elevenlabs/eleven-v4"
VIDEO_MODEL = "bytedance/seedance-2.5-flash"    

_parts = urlsplit(PROXYAPI_BASE_URL)
PROXYAPI_HOST = f"{_parts.scheme}://{_parts.netloc}" if _parts.netloc else ""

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


def _tts_sync(text: str, audio_out: str, voice_id: str = "rachel"):

    if not PROXYAPI_KEY:
        tts = gTTS(text=text, lang="en", tld="com", slow=False)
        tts.save(audio_out)
        return

    resp = requests.post(
        f"{PROXYAPI_BASE_URL}/audio/speech",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {PROXYAPI_KEY}",
        },
        json={
            "model": TTS_MODEL,
            "voice": voice_id,
            "input": text,
        },
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"ProxyAPI TTS error {resp.status_code} [{resp.url}]: {resp.text[:300]}")

    with open(audio_out, "wb") as f:
        f.write(resp.content)


def _generate_seedance_video(
    image_url: str,
    audio_url: str,
    duration_sec: float,
    raw_video_out: str,
):
    if not PROXYAPI_KEY or not PROXYAPI_HOST:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    target_duration = min(30, max(5, int(math.ceil(duration_sec / 5.0) * 5)))
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {PROXYAPI_KEY}",
    }
    payload = {
        "model": VIDEO_MODEL,
        "prompt": (
            "The young woman from the reference image speaks emotionally and naturally "
            "in sync with the audio track, soft warm lighting, cinematic shallow depth of field, "
            "cozy blurred background with subtle warm bokeh lights, natural eye contact and breathing"
        ),
        "resolution": "720p",
        "aspect_ratio": "9:16",
        "duration": target_duration,
        "input_references": [
            {"type": "image_url", "image_url": {"url": image_url}},
            {"type": "audio_url", "audio_url": {"url": audio_url}},
        ],
    }

    resp = requests.post(f"{PROXYAPI_HOST}/v1/videos", headers=headers, json=payload, timeout=30)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"ProxyAPI Video start error {resp.status_code} [{resp.url}]: {resp.text[:300]}")

    job = resp.json()
    polling_url = job.get("polling_url")
    if not polling_url:
        raise RuntimeError(f"ProxyAPI Video missing polling_url: {job}")

    deadline = time.time() + 300
    while time.time() < deadline:
        time.sleep(5)
        st_resp = requests.get(polling_url, headers=headers, timeout=20)
        if not st_resp.ok:
            continue
        data = st_resp.json()
        status = data.get("status")
        if status == "completed":
            break
        if status in ("failed", "error"):
            raise RuntimeError(f"ProxyAPI Video failed: {data}")
    else:
        raise TimeoutError(f"ProxyAPI Video generation timed out: {polling_url}")

    unsigned_urls = data.get("unsigned_urls") or []
    if not unsigned_urls:
        raise RuntimeError(f"ProxyAPI Video missing unsigned_urls: {data}")

    content_resp = requests.get(unsigned_urls[0], headers=headers, timeout=120)
    if not content_resp.ok:
        raise RuntimeError(f"ProxyAPI Video download error {content_resp.status_code} [{unsigned_urls[0]}]")

    with open(raw_video_out, "wb") as f:
        f.write(content_resp.content)


def render_pipeline_video(
    gen_video,
    site_base_url: str = settings.SITE_BASE_URL.rstrip("/"),
    voice_id: str = "rachel",
) -> str:
    """Генерирует озвучку и видео по записям HeroPhoto/BookText, сохраняя пути в GeneratedVideo."""
    base_url = site_base_url.rstrip("/")
    text_en = gen_video.book.text_en

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp_audio:
        tmp_audio_path = tmp_audio.name
    with tempfile.NamedTemporaryFile(suffix=".srt", delete=False) as tmp_srt:
        tmp_srt_path = tmp_srt.name
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp_raw_video:
        tmp_raw_video_path = tmp_raw_video.name
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp_out_video:
        tmp_out_video_path = tmp_out_video.name

    try:
        # 1. Озвучка -> сохраняем в MEDIA_ROOT и фиксируем путь в GeneratedVideo.audio_file
        _tts_sync(text_en, tmp_audio_path, voice_id=voice_id)
        with open(tmp_audio_path, "rb") as f:
            gen_video.audio_file.save(f"voice_{gen_video.pk}.mp3", ContentFile(f.read()), save=True)

        # 2. Длительность и субтитры
        dur_cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", gen_video.audio_file.path,
        ]
        duration = float(subprocess.check_output(dur_cmd).decode().strip())
        _build_srt(text_en, duration, tmp_srt_path)
        srt_escaped = tmp_srt_path.replace("\\", "/").replace(":", "\\:")

        # 3. Генерация видео по публичным URL из БД (или локальный фолбэк)
        if PROXYAPI_KEY:
            public_image_url = f"{base_url}{gen_video.photo.image.url}"
            public_audio_url = f"{base_url}{gen_video.audio_file.url}"

            _generate_seedance_video(
                image_url=public_image_url,
                audio_url=public_audio_url,
                duration_sec=duration,
                raw_video_out=tmp_raw_video_path,
            )
            cmd = [
                "ffmpeg", "-y", "-threads", "1",
                "-i", tmp_raw_video_path,
                "-i", gen_video.audio_file.path,
                "-vf", (
                    f"scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,"
                    f"subtitles={srt_escaped}:force_style='FontSize=15,PrimaryColour=&H00FFFFFF,"
                    f"OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=55'"
                ),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-shortest", tmp_out_video_path,
            ]
        else:
            filters = [
                "scale=792:1408:force_original_aspect_ratio=increase,crop=792:1408",
                "crop=720:1280:'36+24*sin(t*0.7)':'64+40*cos(t*0.5)'",
                "eq=contrast=1.07:saturation=1.15:brightness='0.025*sin(t*2.8)':eval=frame",
                "colorbalance=rs=0.04:gs=0.01:bs=-0.03",
                "vignette=PI/4",
                f"subtitles={srt_escaped}:force_style='FontSize=15,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=55'",
            ]
            cmd = [
                "ffmpeg", "-y", "-threads", "1",
                "-loop", "1", "-framerate", "24", "-i", gen_video.photo.image.path,
                "-i", gen_video.audio_file.path,
                "-vf", ",".join(filters),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-shortest", tmp_out_video_path,
            ]

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {res.stderr[-400:]}")

        # 4. Сохраняем готовое видео в GeneratedVideo.video_file
        with open(tmp_out_video_path, "rb") as f:
            gen_video.video_file.save(f"reel_{gen_video.pk}.mp4", ContentFile(f.read()), save=True)

        return gen_video.video_file.path
    finally:
        for p in (tmp_audio_path, tmp_srt_path, tmp_raw_video_path, tmp_out_video_path):
            if os.path.exists(p):
                os.remove(p)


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
