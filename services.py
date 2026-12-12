import base64
import os
import random
import re
import subprocess
import tempfile
import time
from io import BytesIO

import requests
from django.conf import settings
from django.core.files.base import ContentFile
from PIL import Image

from shorts.models import BookAudioSegment, VideoSegment

PROXYAPI_KEY = os.environ.get("LLM_API_KEY", "")
PROXYAPI_BASE_URL = os.environ.get("LLM_BASE_URL", "")
TTS_MODEL = "elevenlabs/eleven-v4"
# VIDEO_MODEL = "bytedance/seedance-2.5-flash"
VIDEO_MODEL = "bytedance/seedance-2.0-mini"

MAX_CHUNK_CHARS = 180
MAX_CHUNKS = 2
MAX_TOTAL_CHARS = MAX_CHUNK_CHARS * MAX_CHUNKS  # 420 символов (~28–30 сек)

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


def _build_srt_whisper(media_path: str, fallback_text: str, duration: float, srt_out: str):
    if PROXYAPI_KEY and PROXYAPI_BASE_URL:
        tmp_mp3 = srt_out + ".mp3"
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", media_path, "-vn", "-acodec", "libmp3lame", "-b:a", "64k", tmp_mp3],
                capture_output=True,
                check=True,
            )
            with open(tmp_mp3, "rb") as af:
                resp = requests.post(
                    f"{PROXYAPI_BASE_URL}audio/transcriptions",
                    headers={"Authorization": f"Bearer {PROXYAPI_KEY}"},
                    files={"file": ("audio.mp3", af, "audio/mpeg")},
                    data={"model": "openai/whisper-1", "response_format": "srt", "language": "en"},
                    timeout=60,
                )
            if resp.status_code == 200 and resp.text.strip():
                with open(srt_out, "w", encoding="utf-8") as f:
                    f.write(resp.text)
                return
        except Exception as err:
            print(f"[WHISPER FALLBACK] {err}", flush=True)
        finally:
            if os.path.exists(tmp_mp3):
                os.remove(tmp_mp3)

    _build_srt(fallback_text, duration, srt_out)


def compress_text_via_llm(long_text: str, max_chars: int = 340) -> str:
    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    resp = requests.post(
        f"{PROXYAPI_BASE_URL}chat/completions",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {PROXYAPI_KEY}",
        },
        json={
            "model": "openai/gpt-4o-mini",
            "messages": [
                {
                    "role": "system",
                    "content": (
                        f"You are a video script editor. Shorten the user's English book excerpt to strictly "
                        f"under {max_chars} characters so it fits a 30-second voiceover. "
                        f"Keep the opening hook, the most vivid emotional lines, and preserve the exact "
                        f"call-to-action sentence at the very end. Avoid choppy 1-word sentences. "
                        f"Return ONLY the shortened English text without quotes or comments."
                    ),
                },
                {"role": "user", "content": long_text},
            ],
            "temperature": 0.4,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"LLM compress error {resp.status_code}: {resp.text[:200]}")

    return resp.json()["choices"][0]["message"]["content"].strip()


def _split_text_chunks(text: str, max_chunk_chars: int = MAX_CHUNK_CHARS, max_chunks: int = MAX_CHUNKS) -> list[str]:
    clean = " ".join(text.split())
    if len(clean) <= max_chunk_chars:
        return [clean]

    mid = len(clean) // 2
    cut = -1
    # Ищем точку, восклицательный/вопросительный знак или запятую максимально близко к середине текста
    for sep in (". ", "! ", "? ", ", "):
        idx = clean.rfind(sep, 0, min(len(clean), max_chunk_chars))
        if idx >= mid - 50:
            cut = idx + 1
            break

    if cut == -1:
        cut = clean.rfind(" ", 0, max_chunk_chars)
        if cut == -1:
            cut = max_chunk_chars

    first = clean[:cut].strip()
    second = clean[cut:].strip()
    return [first, second] if second else [first]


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
    seg: VideoSegment,
    image_url: str,
    audio_url: str,
    duration_sec: float,
    raw_video_out: str,
    seg_index: int = 1,
    total_chunks: int = 1,
):
    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {PROXYAPI_KEY}",
    }

    if not seg.polling_url:
        target_duration = min(15, max(5, round(duration_sec)))

        if total_chunks > 1 and seg_index == 1:
            # Сцена 1: в конце задумчиво отводит взгляд в сторону (монтажная пауза)
            scene_prompt = (
                "Medium portrait of the stylized young woman from the reference image speaking emotionally "
                "and thoughtfully in sync with the audio track, serious expressive facial expressions, "
                "soft warm studio lighting, shallow depth of field, warm bokeh background. "
                "At the very end after finishing speaking, she gently closes her mouth and looks thoughtfully "
                "away to the side as if lost in deep emotion, no smiling, no background music"
            )
        elif total_chunks > 1 and seg_index > 1:
            # Сцена 2: смена ракурса/крупности (как будто камера переключилась на другой угол)
            scene_prompt = (
                "Closer cinematic angle slightly from the side of the same stylized young woman from the reference image, "
                "continuing her emotional storytelling in sync with the audio track, deep engaged gaze, "
                "soft warm studio lighting, blurred bokeh lights, natural subtle breathing. "
                "At the very end after finishing speaking, she closes her mouth and holds a calm confident gaze "
                "at the camera, no background music"
            )
        else:
            # Одиночный ролик (до 15 сек)
            scene_prompt = (
                "The stylized young woman from the reference image speaks emotionally and naturally "
                "in sync with the audio track, expressive serious gaze, soft warm studio lighting, "
                "shallow depth of field, warm bokeh background. At the very end after finishing speaking, "
                "she closes her mouth gently and looks thoughtfully at the camera, no background music"
            )

        payload = {
            "model": VIDEO_MODEL,
            "prompt": scene_prompt,
            "resolution": "720p",
            "aspect_ratio": "9:16",
            "duration": target_duration,
            "input_references": [
                {"type": "image_url", "image_url": {"url": image_url}},
                {"type": "audio_url", "audio_url": {"url": audio_url}},
            ],
        }


        resp = requests.post(f"{PROXYAPI_BASE_URL}videos", headers=headers, json=payload, timeout=120)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"ProxyAPI Video start error {resp.status_code} [{resp.url}]: {resp.text[:300]}")

        job = resp.json()
        polling_url = job.get("polling_url")
        if not polling_url:
            raise RuntimeError(f"ProxyAPI Video missing polling_url: {job}")

        seg.external_job_id = job.get("id", "")
        seg.polling_url = polling_url
        seg.save(update_fields=["external_job_id", "polling_url"])

    deadline = time.time() + 300
    while time.time() < deadline:
        time.sleep(5)
        st_resp = requests.get(seg.polling_url, headers=headers, timeout=60)
        if not st_resp.ok:
            continue
        data = st_resp.json()
        status = data.get("status")
        if status == "completed":
            break
        if status in ("failed", "error"):
            seg.polling_url = ""
            seg.external_job_id = ""
            seg.save(update_fields=["polling_url", "external_job_id"])
            raise RuntimeError(f"ProxyAPI Video failed: {data}")
    else:
        raise TimeoutError(f"ProxyAPI Video generation timed out: {seg.polling_url}")

    unsigned_urls = data.get("unsigned_urls") or []
    if not unsigned_urls:
        raise RuntimeError(f"ProxyAPI Video missing unsigned_urls: {data}")

    content_resp = requests.get(unsigned_urls[0], headers=headers, timeout=120)
    if not content_resp.ok:
        raise RuntimeError(f"ProxyAPI Video download error {content_resp.status_code} [{unsigned_urls[0]}]")

    with open(raw_video_out, "wb") as f:
        f.write(content_resp.content)

def _compress_to_jpeg(raw_bytes: bytes, max_size: tuple[int, int] = (720, 1280)) -> bytes:
    img = Image.open(BytesIO(raw_bytes)).convert("RGB")
    img.thumbnail(max_size, Image.Resampling.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()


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
        return _compress_to_jpeg(base64.b64decode(item["b64_json"]))
    if item.get("url"):
        return _compress_to_jpeg(requests.get(item["url"], timeout=60).content)
    raise RuntimeError(f"Unexpected image response format: {data}")


def _get_media_duration(file_path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", file_path,
    ]).decode().strip()
    return float(out)


def render_pipeline_video(
    gen_video,
    upload_segment_cb,
    download_segment_cb,
    upload_audio_cb=None,
    site_base_url: str | None = None,
    voice_id: str = "sarah",
) -> str:
    """Собирает 15–30с ролик по сегментам с сохранением всех промежуточных активов в БД и Telegram."""
    base_url = (site_base_url or getattr(settings, "SITE_BASE_URL", "https://oschenker.ru")).rstrip("/")
    chunks = _split_text_chunks(gen_video.book.text_en)
    total_chunks = len(chunks)
    full_text_en = " ".join(chunks)

    temp_files = []
    try:
        public_image_url = f"{base_url}{gen_video.photo.image.url}"
        segment_videos = []

        for idx, chunk_text in enumerate(chunks, start=1):
            audio_seg, _ = BookAudioSegment.objects.get_or_create(
                book=gen_video.book,
                index=idx,
                defaults={"text_chunk": chunk_text},
            )

            # Шаг 1: Озвучка сегмента (берём из кэша BookAudioSegment или генерируем один раз)
            if not audio_seg.audio_file or not os.path.exists(audio_seg.audio_file.path):
                with tempfile.NamedTemporaryFile(suffix=f"_s{idx}.mp3", delete=False) as f_aud:
                    tmp_aud_path = f_aud.name
                temp_files.append(tmp_aud_path)

                _tts_sync(audio_seg.text_chunk, tmp_aud_path, voice_id=voice_id)
                with open(tmp_aud_path, "rb") as f:
                    audio_seg.audio_file.save(f"book_{gen_video.book.pk}_s{idx}.mp3", ContentFile(f.read()), save=True)

            if upload_audio_cb and not audio_seg.audio_tg_file_id:
                audio_seg.audio_tg_file_id = upload_audio_cb(audio_seg.audio_file.path, idx, total_chunks)
                audio_seg.save(update_fields=["audio_tg_file_id"])

            seg, _ = VideoSegment.objects.get_or_create(
                video=gen_video,
                index=idx,
                defaults={"audio_segment": audio_seg},
            )

            with tempfile.NamedTemporaryFile(suffix=f"_sync{idx}.mp4", delete=False) as f_sync:
                seg_sync_path = f_sync.name
            temp_files.append(seg_sync_path)

            # Если видеосегмент уже в облаке Telegram — скачиваем его оттуда
            if seg.segment_tg_file_id:
                download_segment_cb(seg.segment_tg_file_id, seg_sync_path)
                segment_videos.append(seg_sync_path)
                continue

            seg_dur = _get_media_duration(audio_seg.audio_file.path)
            public_seg_audio_url = f"{base_url}{audio_seg.audio_file.url}"

            # Шаг 2: Генерация видеосегмента
            with tempfile.NamedTemporaryFile(suffix=f"_raw{idx}.mp4", delete=False) as f_raw:
                seg_raw_path = f_raw.name
            temp_files.append(seg_raw_path)

            for attempt in range(2):
                try:
                    _generate_seedance_video(
                        seg=seg,
                        image_url=public_image_url,
                        audio_url=public_seg_audio_url,
                        duration_sec=seg_dur,
                        raw_video_out=seg_raw_path,
                        seg_index=idx,
                        total_chunks=total_chunks,
                    )
                    break
                except RuntimeError as err:
                    if "copyright restrictions" in str(err) and attempt == 0:
                        time.sleep(2)
                        continue
                    raise

            # Шаг 3: Сведение видеосегмента с аудиодорожкой и загрузка в Telegram
            res_seg = subprocess.run([
                "ffmpeg", "-y", "-threads", "1",
                "-i", seg_raw_path,
                "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                seg_sync_path,
            ], capture_output=True, text=True, check=False)

            if res_seg.returncode != 0:
                raise RuntimeError(f"FFmpeg segment {idx} error: {res_seg.stderr[-300:]}")

            tg_seg_id = upload_segment_cb(seg_sync_path, idx, total_chunks)
            seg.segment_tg_file_id = tg_seg_id
            seg.save(update_fields=["segment_tg_file_id"])
            segment_videos.append(seg_sync_path)

        # Шаг 4: Склейка всех сегментов и наложение общих субтитров
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f_merged:
            merged_video_path = f_merged.name
        with tempfile.NamedTemporaryFile(suffix=".srt", delete=False) as f_srt:
            srt_path = f_srt.name
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f_out:
            final_video_path = f_out.name
        temp_files.extend([merged_video_path, srt_path])

        if len(segment_videos) == 1:
            merged_video_path = segment_videos[0]
        else:
            res_cat = subprocess.run([
                "ffmpeg", "-y", "-threads", "1",
                "-i", segment_videos[0], "-i", segment_videos[1],
                "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[outv][outa]",
                "-map", "[outv]", "-map", "[outa]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                merged_video_path,
            ], capture_output=True, text=True, check=False)
            if res_cat.returncode != 0:
                raise RuntimeError(f"FFmpeg concat error: {res_cat.stderr[-300:]}")

        total_duration = _get_media_duration(merged_video_path)
        _build_srt_whisper(merged_video_path, full_text_en, total_duration, srt_path)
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

        return final_video_path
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
