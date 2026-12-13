import base64
import math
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

from shorts.models import ProjectAsset

PROXYAPI_KEY = os.environ.get("LLM_API_KEY", "")
PROXYAPI_BASE_URL = os.environ.get("LLM_BASE_URL", "")
TTS_MODEL = "elevenlabs/eleven-v4"
VIDEO_MODEL = "bytedance/seedance-2.0-mini"

MAX_CHUNK_CHARS = 135
MAX_CHUNKS = 3
MAX_TOTAL_CHARS = MAX_CHUNK_CHARS * MAX_CHUNKS  # ~405 символов (3 сцены по 8–12 сек)

AMAZON_HOST = "https://amazon.com"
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

ART_STYLE_PRESETS = {
    "original": {
        "label": "🌫 Как в исходнике (Moody)",
        "prompt": (
            "strictly preserving the exact original lighting, cool muted gray color palette, "
            "shadows, clothing and moody atmosphere of the source image"
        ),
    },
    "cinematic": {
        "label": "🎬 Тёплый кинематик (3D)",
        "prompt": (
            "stylized 3D animated character aesthetic, soft warm cinematic studio lighting, "
            "shallow depth of field, subtle bokeh lights in background"
        ),
    },
    "arcane": {
        "label": "🖌 Графический роман (Arcane)",
        "prompt": (
            "hand-painted stylized digital art in the style of a modern graphic novel and Arcane animation, "
            "expressive painterly brushwork, dramatic rim lighting, rich textures"
        ),
    },
    "bw": {
        "label": "🖤 Чёрно-белый нуар (B&W)",
        "prompt": (
            "dramatic black and white monochrome graphic novel portrait, deep expressive shadows, "
            "high contrast, fine artistic ink and charcoal shading, timeless noir atmosphere"
        ),
    },
    "oil": {
        "label": "🖼 Классическая живопись (Oil)",
        "prompt": (
            "fine art classical oil painting portrait, visible canvas and brush strokes, "
            "soft Rembrandt studio lighting, rich muted tones"
        ),
    },
}

def stylize_photo_to_3d(image_path: str, style_key: str = "original") -> bytes:
    """Превращает портрет в стилизованный арт выбранного стиля (проходит анти-дипфейк фильтр, JPEG ~150 КБ)."""
    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    preset = ART_STYLE_PRESETS.get(style_key, ART_STYLE_PRESETS["original"])
    prompt = (
        f"Semi-realistic stylized digital illustration portrait of this person, "
        f"mature facial proportions, painterly brushwork texture, detailed expressive eyes and hair, "
        f"{preset['prompt']}, vertical 9:16 portrait, clearly artistic digital illustration, not a photograph"
    )

    with open(image_path, "rb") as img_file:
        resp = requests.post(
            f"{PROXYAPI_BASE_URL}images/edits",
            headers={"Authorization": f"Bearer {PROXYAPI_KEY}"},
            files={"image": ("portrait.jpg", img_file, "image/jpeg")},
            data={
                "model": "openai/gpt-image-2.6-flare",
                "prompt": prompt,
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
                    data={"model": "openai/whisper-1", "response_format": "verbose_json", "language": "en"},
                    timeout=60,
                )
            if resp.status_code == 200:
                segs = resp.json().get("segments") or []
                if segs:
                    srt_lines = []
                    idx = 1
                    for s in segs:
                        t1, t2 = float(s["start"]), float(s["end"])
                        words = s["text"].strip().split()
                        chunks = [" ".join(words[i:i + 5]) for i in range(0, len(words), 5)]
                        step = (t2 - t1) / max(1, len(chunks))
                        for j, ch in enumerate(chunks):
                            srt_lines.append(
                                f"{idx}\n{_fmt_srt_time(t1 + j * step)} --> {_fmt_srt_time(t1 + (j + 1) * step)}\n{ch}\n"
                            )
                            idx += 1
                    with open(srt_out, "w", encoding="utf-8") as f:
                        f.write("\n".join(srt_lines))
                    return
        except Exception as err:
            print(f"[WHISPER FALLBACK] {err}", flush=True)
        finally:
            if os.path.exists(tmp_mp3):
                os.remove(tmp_mp3)

    _build_srt(fallback_text, duration, srt_out)


def split_script_to_scenes(raw_text: str) -> list[str]:
    """Разбивает текст на 1–3 сцены: вручную по '|' или '//' или по смыслу через LLM."""
    text = raw_text.strip()
    if "|" in text or "//" in text:
        parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\||//", text) if p.strip()]
        return parts[:MAX_CHUNKS]

    clean = " ".join(text.split())
    if PROXYAPI_KEY and PROXYAPI_BASE_URL:
        try:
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
                                "You are a short-form video script editor. Split the English text into 3 logical scenes "
                                "(Scene 1: Intro/Hook, Scene 2: Main emotional excerpt, Scene 3: Closing/Call-to-action). "
                                f"Each scene MUST be strictly under {MAX_CHUNK_CHARS} characters (so each takes 6-12 seconds of speech). "
                                "If the input text is too long, condense the middle while keeping the opening hook and the exact closing CTA. "
                                "Separate the 3 scenes ONLY with the pipe symbol '|'. Return nothing else."
                            ),
                        },
                        {"role": "user", "content": clean},
                    ],
                    "temperature": 0.3,
                },
                timeout=30,
            )
            if resp.status_code == 200:
                ai_out = resp.json()["choices"][0]["message"]["content"].strip()
                parts = [re.sub(r"\s+", " ", p).strip() for p in ai_out.split("|") if p.strip()]
                if 1 <= len(parts) <= MAX_CHUNKS and all(len(p) <= MAX_CHUNK_CHARS + 20 for p in parts):
                    return parts
        except Exception as err:
            print(f"[LLM SPLIT FALLBACK] {err}", flush=True)

    # Резервное деление на 3 равные части по пробелам/знакам препинания
    if len(clean) <= MAX_CHUNK_CHARS:
        return [clean]
    words = clean.split()
    n = min(MAX_CHUNKS, max(2, math.ceil(len(clean) / MAX_CHUNK_CHARS)))
    per_part = math.ceil(len(words) / n)
    return [" ".join(words[i:i + per_part]) for i in range(0, len(words), per_part)][:MAX_CHUNKS]


def _get_media_duration(file_path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", file_path,
    ]).decode().strip()
    return float(out)


def generate_padded_tts(text: str, out_mp3_path: str, voice_id: str = "sarah") -> int:
    """Генерирует MP3 через ElevenLabs и дополняет тишиной (apad) ровно до целой секунды (5..15с)."""
    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    with tempfile.NamedTemporaryFile(suffix="_raw.mp3", delete=False) as f_raw:
        raw_mp3 = f_raw.name

    try:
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

        with open(raw_mp3, "wb") as f:
            f.write(resp.content)

        raw_dur = _get_media_duration(raw_mp3)
        target_sec = min(15, max(5, math.ceil(raw_dur)))

        res = subprocess.run([
            "ffmpeg", "-y", "-i", raw_mp3,
            "-af", "apad", "-t", str(target_sec),
            "-c:a", "libmp3lame", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            out_mp3_path,
        ], capture_output=True, text=True, check=False, timeout=60)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg apad error: {res.stderr[-250:]}")

        return target_sec
    finally:
        if os.path.exists(raw_mp3):
            os.remove(raw_mp3)


def _compress_to_jpeg(raw_bytes: bytes, max_size: tuple[int, int] = (720, 1280)) -> bytes:
    img = Image.open(BytesIO(raw_bytes)).convert("RGB")
    img.thumbnail(max_size, Image.Resampling.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()


def _generate_seedance_video(
    vid_asset: ProjectAsset,
    image_url: str,
    audio_url: str,
    duration_sec: int,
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

    if not vid_asset.polling_url:
        if total_chunks > 1 and seg_index == 1:
            scene_prompt = (
                "Medium portrait of the woman from the reference image speaking emotionally "
                "and naturally in sync with the audio track throughout the entire video, "
                "expressive gaze, soft warm studio lighting, shallow depth of field, warm bokeh background, no background music"
            )
        elif total_chunks > 1 and seg_index == 2:
            scene_prompt = (
                "Slight side angle medium close-up of the same woman from the reference image, "
                "continuing her emotional storytelling in sync with the audio track throughout the entire video, "
                "deep thoughtful expression, soft warm studio lighting, blurred bokeh lights, no background music"
            )
        else:
            scene_prompt = (
                "Closer cinematic portrait of the same woman from the reference image looking directly at the camera, "
                "speaking warmly and persuasively in sync with the audio track throughout the entire video, "
                "soft warm studio lighting, shallow depth of field, warm bokeh background, no background music"
            )

        payload = {
            "model": VIDEO_MODEL,
            "prompt": scene_prompt,
            "resolution": "720p",
            "aspect_ratio": "9:16",
            "duration": duration_sec,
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

        vid_asset.external_job_id = job.get("id", "")
        vid_asset.polling_url = polling_url
        vid_asset.save(update_fields=["external_job_id", "polling_url"])

    deadline = time.time() + 300
    while time.time() < deadline:
        time.sleep(5)
        st_resp = requests.get(vid_asset.polling_url, headers=headers, timeout=60)
        if not st_resp.ok:
            continue
        data = st_resp.json()
        status = data.get("status")
        if status == "completed":
            break
        if status in ("failed", "error"):
            vid_asset.polling_url = ""
            vid_asset.external_job_id = ""
            vid_asset.save(update_fields=["polling_url", "external_job_id"])
            raise RuntimeError(f"ProxyAPI Video failed: {data}")
    else:
        raise TimeoutError(f"ProxyAPI Video generation timed out: {vid_asset.polling_url}")

    unsigned_urls = data.get("unsigned_urls") or []
    if not unsigned_urls:
        raise RuntimeError(f"ProxyAPI Video missing unsigned_urls: {data}")

    content_resp = requests.get(unsigned_urls[0], headers=headers, timeout=120)
    if not content_resp.ok:
        raise RuntimeError(f"ProxyAPI Video download error {content_resp.status_code} [{unsigned_urls[0]}]")

    with open(raw_video_out, "wb") as f:
        f.write(content_resp.content)


def render_project_video(
    project,
    upload_segment_cb,
    download_asset_cb,
    site_base_url: str | None = None,
) -> str:
    """Рендерит сцены с выровненным аудио, накладывает эталонный звук ElevenLabs и Whisper-титры."""
    base_url = (site_base_url or getattr(settings, "SITE_BASE_URL", "https://oschenker.ru")).rstrip("/")
    audio_parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
    if not audio_parts:
        raise RuntimeError("В проекте нет озвученных сцен.")

    total_chunks = len(audio_parts)
    full_text_en = " ".join(a.text_chunk for a in audio_parts)
    public_image_url = f"{base_url}{project.photo.image.url}"

    temp_files = []
    try:
        segment_videos = []

        for audio_part in audio_parts:
            idx = audio_part.index
            vid_part, _ = ProjectAsset.objects.get_or_create(
                project=project,
                asset_type="VIDEO_PART",
                index=idx,
                defaults={"duration_sec": audio_part.duration_sec},
            )

            with tempfile.NamedTemporaryFile(suffix=f"_sync{idx}.mp4", delete=False) as f_sync:
                seg_sync_path = f_sync.name
            temp_files.append(seg_sync_path)

            if vid_part.tg_file_id:
                download_asset_cb(vid_part.tg_file_id, seg_sync_path)
                segment_videos.append(seg_sync_path)
                continue

            if not audio_part.local_file or not os.path.exists(audio_part.local_file.path):
                if audio_part.tg_file_id:
                    with tempfile.NamedTemporaryFile(suffix=f"_dl{idx}.mp3", delete=False) as f_dl:
                        dl_mp3 = f_dl.name
                    temp_files.append(dl_mp3)
                    download_asset_cb(audio_part.tg_file_id, dl_mp3)
                    with open(dl_mp3, "rb") as f:
                        audio_part.local_file.save(f"proj_{project.pk}_a{idx}.mp3", ContentFile(f.read()), save=True)
                else:
                    raise RuntimeError(f"Отсутствует файл озвучки для части {idx}")

            public_seg_audio_url = f"{base_url}{audio_part.local_file.url}"

            with tempfile.NamedTemporaryFile(suffix=f"_raw{idx}.mp4", delete=False) as f_raw:
                seg_raw_path = f_raw.name
            temp_files.append(seg_raw_path)

            _generate_seedance_video(
                vid_asset=vid_part,
                image_url=public_image_url,
                audio_url=public_seg_audio_url,
                duration_sec=audio_part.duration_sec,
                raw_video_out=seg_raw_path,
                seg_index=idx,
                total_chunks=total_chunks,
            )

            # Берём видеоряд от Seedance (0:v:0) и эталонную озвучку ElevenLabs (1:a:0)
            res_seg = subprocess.run([
                "ffmpeg", "-y", "-threads", "1",
                "-i", seg_raw_path, "-i", audio_part.local_file.path,
                "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-shortest",
                seg_sync_path,
            ], capture_output=True, text=True, check=False, timeout=120)
            if res_seg.returncode != 0:
                raise RuntimeError(f"FFmpeg segment {idx} error: {res_seg.stderr[-300:]}")

            vid_part.tg_file_id = upload_segment_cb(seg_sync_path, idx, total_chunks)
            vid_part.save(update_fields=["tg_file_id"])
            segment_videos.append(seg_sync_path)

        # Склейка всех сцен (1..3) и наложение Whisper-субтитров внизу экрана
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
            inputs = []
            filter_parts = []
            for i, sv in enumerate(segment_videos):
                inputs.extend(["-i", sv])
                filter_parts.append(f"[{i}:v][{i}:a]")
            filter_str = f"{''.join(filter_parts)}concat=n={len(segment_videos)}:v=1:a=1[outv][outa]"

            res_cat = subprocess.run([
                "ffmpeg", "-y", "-threads", "1", *inputs,
                "-filter_complex", filter_str,
                "-map", "[outv]", "-map", "[outa]",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                merged_video_path,
            ], capture_output=True, text=True, check=False, timeout=120)
            if res_cat.returncode != 0:
                raise RuntimeError(f"FFmpeg concat error: {res_cat.stderr[-300:]}")

        total_duration = _get_media_duration(merged_video_path)
        _build_srt_whisper(merged_video_path, full_text_en, total_duration, srt_path)
        srt_escaped = srt_path.replace("\\", "/").replace(":", "\\:")

        res_final = subprocess.run([
            "ffmpeg", "-y", "-threads", "1",
            "-i", merged_video_path,
            "-vf", (
                f"subtitles={srt_escaped}:force_style='FontSize=12,PrimaryColour=&H00FFFFFF,"
                f"OutlineColour=&H00000000,BorderStyle=1,Outline=1.5,Alignment=2,MarginV=22'"
            ),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
            "-c:a", "copy", final_video_path,
        ], capture_output=True, text=True, check=False, timeout=120)
        if res_final.returncode != 0:
            raise RuntimeError(f"FFmpeg subtitles error: {res_final.stderr[-300:]}")

        return final_video_path
    finally:
        for p in temp_files:
            if os.path.exists(p):
                os.remove(p)


def get_random_emotional_excerpt() -> dict:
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


