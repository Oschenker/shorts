import base64
import math
import os
import random
import re
import subprocess
import tempfile
import time

import requests
from django.conf import settings
from django.core.files.base import ContentFile

PROXYAPI_KEY = os.environ.get("LLM_API_KEY", "")
PROXYAPI_BASE_URL = os.environ.get("LLM_BASE_URL", "")
TTS_MODEL = "elevenlabs/eleven-v4"
# VIDEO_MODEL = "bytedance/seedance-2.5-flash"
VIDEO_MODEL = "bytedance/seedance-2.0-mini"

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

def _split_text_chunks(text: str, max_chunk_chars: int = 185, max_chunks: int = 2) -> list[str]:
    clean = " ".join(text.split())
    chunks = []
    while clean and len(chunks) < max_chunks:
        if len(clean) <= max_chunk_chars:
            chunks.append(clean)
            break
        part = clean[:max_chunk_chars]
        cut = -1
        for sep in (". ", "! ", "? ", "; ", ", "):
            idx = part.rfind(sep)
            if idx >= 60:
                cut = idx + 1
                break
        if cut == -1:
            cut = part.rfind(" ")
            if cut == -1:
                cut = max_chunk_chars
        chunks.append(clean[:cut].strip())
        clean = clean[cut:].strip()
    return chunks


def _tts_sync(text: str, audio_out: str, voice_id: str = "sarah"):

    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    resp = requests.post(
        f"{PROXYAPI_BASE_URL}audio/speech",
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
    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("ProxyAPI VIDEO error - не заданы LLM_API_KEY или LLM_BASE_URL")

    # target_duration = min(30, max(5, int(math.ceil(duration_sec / 5.0) * 5)))
    target_duration = min(15, max(5, round(duration_sec)))
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {PROXYAPI_KEY}",
    }
    payload = {
        "model": VIDEO_MODEL,
        "generate_audio": False,
        "prompt": (
            "The young woman from the reference image speaks emotionally and naturally "
            "in sync with the audio track, soft warm lighting, cinematic shallow depth of field, "
            "cozy blurred background with subtle warm bokeh lights, natural eye contact and breathing, "
            "closes her mouth gently and smiles softly at the very end when finishing speaking"
        ),
        "resolution": "720p",
        "aspect_ratio": "9:16",
        "duration": target_duration,
        "input_references": [
            {"type": "image_url", "image_url": {"url": image_url}},
            {"type": "audio_url", "audio_url": {"url": audio_url}},
        ],
    }

    resp = requests.post(f"{PROXYAPI_BASE_URL}videos", headers=headers, json=payload, timeout=30)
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


def stylize_photo_to_3d(image_path: str) -> bytes:
    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    with open(image_path, "rb") as img_file:
        resp = requests.post(
            f"{PROXYAPI_BASE_URL}images/edits",
            headers={"Authorization": f"Bearer {PROXYAPI_KEY}"},
            files={"image": ("portrait.jpg", img_file, "image/jpeg")},
            data={
                "model": "openai/gpt-image-2.6-flare",
                "prompt": (
                    "Stylized 3D animated character portrait inspired by this person, "
                    "semi-realistic Pixar and stylized digital illustration style, "
                    "preserving hair, facial features, expression and clothing, "
                    "soft cinematic studio lighting, warm bokeh background, vertical 9:16 portrait, "
                    "clearly stylized digital art, not a photograph"
                ),
                "size": "1024x1536",
            },
            timeout=120,
        )

    if resp.status_code != 200:
        raise RuntimeError(f"ProxyAPI Image error {resp.status_code} [{resp.url}]: {resp.text[:300]}")

    data = resp.json()
    item = data["data"][0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        return requests.get(item["url"], timeout=60).content
    raise RuntimeError(f"Unexpected image response format: {data}")



def _get_media_duration(file_path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", file_path,
    ]).decode().strip()
    return float(out)


def render_pipeline_video(
    gen_video,
    site_base_url: str | None = None,
    voice_id: str = "sarah",
) -> str:
    """Генерирует озвучку и видео (1 сегмент до 15с или склейка 2 сегментов до 30с), сохраняя в БД."""
    base_url = (site_base_url or getattr(settings, "SITE_BASE_URL", "https://oschenker.ru")).rstrip("/")
    book = gen_video.book
    chunks = _split_text_chunks(book.text_en, max_chunk_chars=185, max_chunks=2)
    full_text_en = " ".join(chunks)

    temp_files = []
    try:
        public_image_url = f"{base_url}{gen_video.photo.image.url}"
        segment_videos = []
        segment_audios = []

        for idx, chunk_text in enumerate(chunks, start=1):
            with tempfile.NamedTemporaryFile(suffix=f"_s{idx}.mp3", delete=False) as f_aud:
                seg_aud_path = f_aud.name
            with tempfile.NamedTemporaryFile(suffix=f"_raw{idx}.mp4", delete=False) as f_raw:
                seg_raw_path = f_raw.name
            with tempfile.NamedTemporaryFile(suffix=f"_sync{idx}.mp4", delete=False) as f_sync:
                seg_sync_path = f_sync.name
            temp_files.extend([seg_aud_path, seg_raw_path, seg_sync_path])

            # 1. Озвучиваем сегмент
            _tts_sync(chunk_text, seg_aud_path, voice_id=voice_id)
            seg_dur = _get_media_duration(seg_aud_path)

            # Временно сохраняем аудио сегмента в gen_video.audio_file, чтобы отдать публичный URL в Seedance
            with open(seg_aud_path, "rb") as f:
                gen_video.audio_file.save(f"seg_{gen_video.pk}_{idx}.mp3", ContentFile(f.read()), save=True)
            public_seg_audio_url = f"{base_url}{gen_video.audio_file.url}"

            # 2. Генерируем видеосегмент (с 1 повтором при ложном copyright-фильтре)
            for attempt in range(2):
                try:
                    _generate_seedance_video(
                        image_url=public_image_url,
                        audio_url=public_seg_audio_url,
                        duration_sec=seg_dur,
                        raw_video_out=seg_raw_path,
                    )
                    break
                except RuntimeError as err:
                    if "copyright restrictions" in str(err) and attempt == 0:
                        time.sleep(2)
                        continue
                    raise

            # 3. Подгоняем сегмент ровно под длину его аудио и единое разрешение 720x1280
            res_seg = subprocess.run([
                "ffmpeg", "-y", "-threads", "1",
                "-i", seg_raw_path, "-i", seg_aud_path,
                "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-shortest", seg_sync_path,
            ], capture_output=True, text=True, check=False)
            if res_seg.returncode != 0:
                raise RuntimeError(f"FFmpeg segment {idx} error: {res_seg.stderr[-300:]}")

            segment_videos.append(seg_sync_path)
            segment_audios.append(seg_aud_path)

        # 4. Склеиваем сегменты (если их 2) и сохраняем итоговый общий MP3 в BookText
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f_merged:
            merged_video_path = f_merged.name
        with tempfile.NamedTemporaryFile(suffix=".srt", delete=False) as f_srt:
            srt_path = f_srt.name
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f_out:
            final_video_path = f_out.name
        temp_files.extend([merged_video_path, srt_path, final_video_path])

        if len(segment_videos) == 1:
            merged_video_path = segment_videos[0]
        else:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f_list:
                concat_list_path = f_list.name
                for sv in segment_videos:
                    f_list.write(f"file '{sv}'\n")
            temp_files.append(concat_list_path)

            res_cat = subprocess.run([
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list_path,
                "-c", "copy", merged_video_path,
            ], capture_output=True, text=True, check=False)
            if res_cat.returncode != 0:
                raise RuntimeError(f"FFmpeg concat error: {res_cat.stderr[-300:]}")

        # 5. Накладываем общие субтитры поверх склеенного ролика
        total_duration = _get_media_duration(merged_video_path)
        _build_srt(full_text_en, total_duration, srt_path)
        srt_escaped = srt_path.replace("\\", "/").replace(":", "\\:")

        res_final = subprocess.run([
            "ffmpeg", "-y", "-threads", "1",
            "-i", merged_video_path,
            "-vf", (
                f"subtitles={srt_escaped}:force_style='FontSize=15,PrimaryColour=&H00FFFFFF,"
                f"OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=55'"
            ),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
            "-c:a", "copy", final_video_path,
        ], capture_output=True, text=True, check=False)
        if res_final.returncode != 0:
            raise RuntimeError(f"FFmpeg subtitles error: {res_final.stderr[-300:]}")

        # 6. Сохраняем финальный MP4 в GeneratedVideo.video_file
        with open(final_video_path, "rb") as f:
            gen_video.video_file.save(f"reel_{gen_video.pk}.mp4", ContentFile(f.read()), save=True)

        return gen_video.video_file.path
    finally:
        for p in temp_files:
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
