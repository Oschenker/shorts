import base64
import json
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
from PIL import Image

from shorts.models import ProjectAsset

PROXYAPI_KEY = os.environ.get("LLM_API_KEY", "")
PROXYAPI_BASE_URL = os.environ.get("LLM_BASE_URL", "")

VIDEO_MODEL_PRESETS = {
    "seedance20mini": {
        "label": "💰 Seedance 2.0 Mini (Эконом / Арт)",
        "model_id": "bytedance/seedance-2.0-mini",
        "style_prefix": "Expressive portrait of the exact person from the reference image",
    },
    "heygen": {
        "label": "🎭 HeyGen Video-1 (Аватар)",
        "model_id": "heygen/heygen-video-1",
        "style_prefix": "Realistic talking avatar portrait of the exact person from the reference image",
    },
    "kling": {
        "label": "🎬 Kling 4.0 Flash (Реализм)",
        "model_id": "kwaivgi/kling-v4.0-flash",
        "style_prefix": "Photorealistic cinematic portrait of the exact person from the reference image",
    },
    "seedance25": {
        "label": "⚡ Seedance 2.5 Flash (Pro)",
        "model_id": "bytedance/seedance-2.5-flash",
        "style_prefix": "Ultra-realistic portrait of the exact person from the reference image",
    },
}

MAX_CHUNK_CHARS = 115
MAX_CHUNKS = 4

AMAZON_HOST = "https://amazon.com"
AMAZON_SEARCH_PATH = "/s?k="

POETRY_HOST = "https://poetrydb.org"
POETRY_RANDOM_PATH = "/random/5/title,author,lines,linecount"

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

FALLBACK_EXCERPTS = [
    {
        "author": "Edgar Allan Poe",
        "book_title": "A Dream Within a Dream",
        "publisher": "Public Domain / Classic Poetry",
        "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}Edgar+Allan+Poe+Poems",
        "text_en": (
            "Have you ever read Edgar Allan Poe? Listen to these lines. | "
            "Take this kiss upon the brow! And, in parting from you now, Thus much let me avow: "
            "You are not wrong, who deem That my days have been a dream. | "
            "You can buy this writer's books via the link in the description."
        ),
    },
    {
        "author": "F. Scott Fitzgerald",
        "book_title": "The Great Gatsby",
        "publisher": "Charles Scribner's Sons",
        "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}The+Great+Gatsby+Fitzgerald",
        "text_en": (
            "Listen to one of the most iconic lines in modern literature. | "
            "So we beat on, boats against the current, borne back ceaselessly into the past, "
            "under the pale evening lights where everything felt infinitely alive. | "
            "You can find this classic novel via the link in the description."
        ),
    },
]

COLOR_LOCK_RULE = (
    "Strictly lock and preserve the exact color grading, saturation, contrast, and lighting temperature "
    "of the reference image across every frame; do not shift colors, do not add sepia or warm tint"
)


DEFAULT_SCENE_DIRECTION = (
    "Medium portrait looking at the camera, warm natural voice, "
    "natural lip sync, authentic facial expression matching the text"
)

DIRECTOR_SYSTEM_RULES = (
    "CRITICAL RULES:\n"
    "1. Keep EVERY SINGLE WORD and punctuation mark from the user's text verbatim (do NOT alter, add, or delete any words).\n"
    "2. Group the text by meaning so that EVERY scene fits cleanly into a duration that is a multiple of 5 (strictly 5 or 10 seconds):\n"
    "   - 5-second scene: short conversational greeting, quick hook, call-to-action (~10-15 words), OR the final trailing scene when the remaining text is short (2-4s of speech, leaving any extra pause at the very end).\n"
    "   - 10-second scene: longer conversational block (~20-26 words) OR poetic/emotional lines with ellipses '...' and deep pauses (~12-16 words, leaving a brief natural pause at the end).\n"
    "3. For EACH scene, analyze its genre/intent and write a concise English 'direction' (15-25 words) describing camera framing, vocal tone, and exact facial expression:\n"
    "   - Greeting / Congratulations / Call-to-action -> warm, friendly voice, engaging gaze, natural warm smile.\n"
    "   - Poetry / Melancholic / Dramatic prose -> slight close-up, begins with a soft audible breath, speaks with natural human cadence, varied pitch, and intimate conversational warmth (like sharing a personal memory, NOT robotic reciting), inspired serious expression, strictly NO smiling.\n"
    "   - Dry facts / News / Business info -> steady medium shot, calm confident neutral voice, serious composed facial expression, NO smiling.\n"
    "Return ONLY JSON: {\"scenes\": [{\"text\": \"...\", \"duration\": 10, \"direction\": \"...\"}]}"
)


def rebalance_scenes_for_kling(full_text: str) -> list[tuple[str, int, str]]:
    """Перераспределяет текст строго под 5с или 10с слоты Kling с режиссурой эмоций."""
    clean = " ".join(full_text.split())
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
                                "You are a video director adapting a script for a model that ONLY supports 5-second or 10-second clips.\n"
                                "Split the given English text by MEANING into scenes where EACH scene has duration strictly 5 or 10 seconds.\n"
                                + DIRECTOR_SYSTEM_RULES
                            ),
                        },
                        {"role": "user", "content": clean},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.1,
                },
                timeout=30,
            )
            if resp.status_code == 200:
                data = json.loads(resp.json()["choices"][0]["message"]["content"])
                res = []
                for item in data.get("scenes") or []:
                    sc_txt = re.sub(r"\s+", " ", str(item.get("text", ""))).strip()
                    if not sc_txt:
                        continue
                    sc_dir = re.sub(r"\s+", " ", str(item.get("direction", ""))).strip() or DEFAULT_SCENE_DIRECTION
                    dur = int(item.get("duration") or 10)
                    res.append((sc_txt, dur, sc_dir))
                if res:
                    return res
        except Exception as err:
            print(f"[KLING REBALANCE FALLBACK] {err}", flush=True)

    return split_script_to_scenes(full_text)


def split_script_to_scenes(raw_text: str) -> list[tuple[str, int, str]]:
    text = raw_text.strip()
    has_manual_sep = "|" in text or "//" in text
    clean = " ".join(text.split())

    if PROXYAPI_KEY and PROXYAPI_BASE_URL:
        sep_hint = (
            "The user already placed '|' or '//' separators — keep those exact scene boundaries, "
            if has_manual_sep
            else "Group the given English text by MEANING into coherent spoken scenes (preferring 5s or 10s durations whenever natural by meaning). "
        )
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
                                f"You are a video director. {sep_hint}\n"
                                "NEVER create tiny 1-sentence scenes shorter than 12 words (like 'Hi, I'm Mary.' alone) — "
                                "merge consecutive short sentences into one unified scene.\n"
                                + DIRECTOR_SYSTEM_RULES
                            ),
                        },
                        {"role": "user", "content": clean},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.1,
                },
                timeout=30,
            )
            if resp.status_code == 200:
                data = json.loads(resp.json()["choices"][0]["message"]["content"])
                raw_scenes = data.get("scenes") or []
                result = []
                for idx, item in enumerate(raw_scenes, start=1):
                    if isinstance(item, dict):
                        sc_txt = re.sub(r"\s+", " ", str(item.get("text", ""))).strip()
                        sc_dir = re.sub(r"\s+", " ", str(item.get("direction", ""))).strip() or DEFAULT_SCENE_DIRECTION
                        dur = int(item.get("duration") or 10)
                    else:
                        sc_txt = re.sub(r"\s+", " ", str(item)).strip()
                        sc_dir = DEFAULT_SCENE_DIRECTION
                        dur = 10
                    if not sc_txt:
                        continue
                    result.append((sc_txt, dur, sc_dir))
                if result:
                    return result
        except Exception as err:
            print(f"[LLM SPLIT FALLBACK] {err}", flush=True)

    if has_manual_sep:
        parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\||//", text) if p.strip()]
        return [
            (p, estimate_scene_duration(p, scene_idx=i, total_scenes=len(parts)), DEFAULT_SCENE_DIRECTION)
            for i, p in enumerate(parts, start=1)
        ]
    return [(clean, estimate_scene_duration(clean, scene_idx=1, total_scenes=1), DEFAULT_SCENE_DIRECTION)]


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
                    data={
                        "model": "openai/whisper-1",
                        "response_format": "verbose_json",
                        "language": "en",
                        "prompt": fallback_text[:500],
                    },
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


def estimate_scene_duration(text: str, scene_idx: int = 1, total_scenes: int = 1) -> int:
    words = re.findall(r"\S+", text)
    if not words:
        return 5

    # Для художественных сцен в середине (1 < scene_idx < total_scenes) даём более размеренный темп
    if total_scenes > 2 and 1 < scene_idx < total_scenes:
        sec_per_word = 0.55
        pause_sec = text.count(",") * 0.30 + len(re.findall(r"[.!?…—]+", text)) * 0.45
        est = round(len(words) * sec_per_word + pause_sec)
        return min(13, max(10, int(est)))

    # Для разговорного интро (1) и призыва (last) — плотный естественный ритм без пустых хвостов
    sec_per_word = 0.34
    pause_sec = text.count(",") * 0.12 + len(re.findall(r"[.!?…—]+", text)) * 0.20
    est = round(len(words) * sec_per_word + pause_sec)
    return min(12, max(5, int(est)))


def _detect_speech_end(media_path: str, total_duration: float, tail_pad: float = 0.45) -> float:
    """Находит момент окончания речи и возвращает длительность с небольшим запасом (0.45с), чтобы отрезать лишнюю тишину в конце."""
    try:
        res = subprocess.run(
            ["ffmpeg", "-i", media_path, "-af", "silencedetect=noise=-35dB:d=0.6", "-f", "null", "-"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", res.stderr)]
        ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", res.stderr)]
        # Если в самом конце ролика есть тишина (silence_start позже последнего silence_end)
        if starts and (not ends or starts[-1] > ends[-1]):
            trimmed = starts[-1] + tail_pad
            if 2.0 < trimmed < total_duration - 0.3:
                return round(trimmed, 2)
    except Exception as err:
        print(f"[SILENCE DETECT FALLBACK] {err}", flush=True)
    return total_duration


def _get_media_duration(file_path: str) -> float:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", file_path,
    ]).decode().strip()
    return float(out)


def _compress_to_jpeg(raw_bytes: bytes, max_size: tuple[int, int] = (720, 1280)) -> bytes:
    img = Image.open(BytesIO(raw_bytes)).convert("RGB")
    img.thumbnail(max_size, Image.Resampling.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()

def _is_grayscale_image(image_path: str) -> bool:
    try:
        img = Image.open(image_path).convert("RGB").resize((64, 64))
        r, g, b = img.split()
        diff_rg = sum(abs(a - c) for a, c in zip(r.getdata(), g.getdata())) / 4096
        diff_gb = sum(abs(a - c) for a, c in zip(g.getdata(), b.getdata())) / 4096
        return (diff_rg + diff_gb) < 8.0
    except Exception:
        return False


def stylize_photo_to_3d(image_path: str, style_key: str = "original") -> bytes:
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


def _start_video_job(
    vid_asset: ProjectAsset,
    image_url: str,
    spoken_text: str,
    duration_sec: int,
    direction: str,
    model_key: str,
    headers: dict,
    is_grayscale: bool = False,
):
    if vid_asset.polling_url:
        return

    preset = VIDEO_MODEL_PRESETS.get(model_key, VIDEO_MODEL_PRESETS["seedance20mini"])
    model_id = preset["model_id"]
    prefix = preset["style_prefix"]

    target_duration = int(duration_sec)
    if model_key == "kling":
        target_duration = 5 if target_duration <= 7 else 10

    clean_speech = spoken_text.replace('"', "'").strip()
    dir_text = direction.strip() or DEFAULT_SCENE_DIRECTION
    color_rule = (
        "STRICTLY MONOCHROME BLACK-AND-WHITE GRAYSCALE ONLY, ZERO COLOR, NO SEPIA, NO WARM TINT"
        if is_grayscale
        else COLOR_LOCK_RULE
    )
    scene_prompt = (
        f"{prefix}. {dir_text}. "
        f'Speaks the exact script once without repeating any words: "{clean_speech}". '
        f"Natural lip sync, crisp clear articulation, clean silence after the final word, {color_rule}, no background music"
    )

    payload = {
        "model": model_id,
        "prompt": scene_prompt,
        "resolution": "768p" if model_key == "heygen" else "720p",
        "aspect_ratio": "9:16",
        "duration": target_duration,
        "input_references": [
            {"type": "image_url", "image_url": {"url": image_url}},
        ],
    }

    resp = requests.post(f"{PROXYAPI_BASE_URL}videos", headers=headers, json=payload, timeout=120)
    if resp.status_code not in (200, 201, 202):
        raise RuntimeError(f"ProxyAPI Video start error {resp.status_code} [{resp.url}]: {resp.text[:300]}")

    job = resp.json()
    polling_url = job.get("polling_url")
    if not polling_url:
        raise RuntimeError(f"ProxyAPI Video missing polling_url: {job}")

    vid_asset.external_job_id = job.get("id", "")
    vid_asset.polling_url = polling_url
    vid_asset.save(update_fields=["external_job_id", "polling_url"])


def render_project_video(
    project,
    upload_segment_cb,
    download_asset_cb,
    site_base_url: str | None = None,
    model_key: str = "seedance20mini",
) -> str:
    if not PROXYAPI_KEY or not PROXYAPI_BASE_URL:
        raise RuntimeError("Не заданы LLM_API_KEY или LLM_BASE_URL")

    base_url = (site_base_url or getattr(settings, "SITE_BASE_URL", "https://oschenker.ru")).rstrip("/")
    script_parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
    if not script_parts:
        raise RuntimeError("В проекте нет сцен сценария.")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {PROXYAPI_KEY}",
    }
    total_chunks = len(script_parts)
    full_text_en = " ".join(a.text_chunk for a in script_parts)
    public_image_url = f"{base_url}{project.photo.image.url}"
    is_gray = _is_grayscale_image(project.photo.image.path)
    vf_base = "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280" + (",hue=s=0" if is_gray else "")

    temp_files = []
    try:
        scene_jobs = []
        pending = {}  # idx -> (vid_part, seg_raw_path)

        # 1. Подготавливаем активы и сразу запускаем все недостающие задачи подряд
        for part in script_parts:
            idx = part.index
            dur_sec = part.duration_sec or estimate_scene_duration(
                part.text_chunk, scene_idx=idx, total_scenes=total_chunks
            )

            vid_part, _ = ProjectAsset.objects.get_or_create(
                project=project,
                asset_type="VIDEO_PART",
                index=idx,
                direction=model_key,
                defaults={"text_chunk": part.text_chunk, "duration_sec": dur_sec},
            )
            if not vid_part.tg_file_id and not vid_part.polling_url:
                vid_part.text_chunk = part.text_chunk
                vid_part.duration_sec = dur_sec
                vid_part.save(update_fields=["text_chunk", "duration_sec"])


            with tempfile.NamedTemporaryFile(suffix=f"_sync{idx}.mp4", delete=False) as f_sync:
                seg_sync_path = f_sync.name
            temp_files.append(seg_sync_path)
            scene_jobs.append((idx, part, vid_part, seg_sync_path))

            if vid_part.tg_file_id:
                download_asset_cb(vid_part.tg_file_id, seg_sync_path)
                continue

            with tempfile.NamedTemporaryFile(suffix=f"_raw{idx}.mp4", delete=False) as f_raw:
                seg_raw_path = f_raw.name
            temp_files.append(seg_raw_path)

            _start_video_job(
                vid_asset=vid_part,
                image_url=public_image_url,
                spoken_text=part.text_chunk,
                duration_sec=dur_sec,
                direction=part.direction,
                model_key=model_key,
                headers=headers,
                is_grayscale=is_gray,
            )

            pending[idx] = (vid_part, seg_raw_path)

        # 2. Единый цикл опроса всех запущенных задач в одном фоновом потоке
        deadline = time.time() + 360
        while pending:
            if time.time() >= deadline:
                raise TimeoutError(f"Превышено время ожидания генерации сцен: {list(pending.keys())}")

            time.sleep(5)
            for idx in list(pending.keys()):
                vid_part, seg_raw_path = pending[idx]
                st_resp = requests.get(vid_part.polling_url, headers=headers, timeout=60)
                if not st_resp.ok:
                    continue

                data = st_resp.json()
                status = data.get("status")
                if status in ("failed", "error"):
                    vid_part.polling_url = ""
                    vid_part.external_job_id = ""
                    vid_part.save(update_fields=["polling_url", "external_job_id"])
                    raise RuntimeError(f"ProxyAPI Video (сцена {idx}) failed: {data}")

                if status == "completed":
                    unsigned_urls = data.get("unsigned_urls") or []
                    if not unsigned_urls:
                        raise RuntimeError(f"ProxyAPI Video (сцена {idx}) missing unsigned_urls: {data}")

                    content_resp = requests.get(unsigned_urls[0], headers=headers, timeout=120)
                    if not content_resp.ok:
                        raise RuntimeError(f"ProxyAPI Video download error {content_resp.status_code}")

                    with open(seg_raw_path, "wb") as f:
                        f.write(content_resp.content)
                    del pending[idx]

        # 3. Кодирование сегментов (с защитой на случай если модель вернула видео без аудиопотока) и загрузка в ТГ
        raw_map = {idx: r_path for idx, _, _, _ in scene_jobs for r_path in temp_files if r_path.endswith(f"_raw{idx}.mp4")}
        segment_videos = []
        for idx, part, vid_part, seg_sync_path in scene_jobs:
            if not vid_part.tg_file_id:
                seg_raw_path = raw_map[idx]
                has_audio = bool(subprocess.check_output([
                    "ffprobe", "-v", "error", "-select_streams", "a",
                    "-show_entries", "stream=index", "-of", "csv=p=0", seg_raw_path,
                ]).decode().strip())

                if has_audio:
                    cmd = [
                        "ffmpeg", "-y", "-threads", "1", "-i", seg_raw_path,
                        "-vf", vf_base,
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                        seg_sync_path,
                    ]
                else:
                    cmd = [
                        "ffmpeg", "-y", "-threads", "1", "-i", seg_raw_path,
                        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                        "-vf", vf_base,
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k", "-shortest",
                        seg_sync_path,
                    ]

                res_seg = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)

                if res_seg.returncode != 0:
                    raise RuntimeError(f"FFmpeg segment {idx} error: {res_seg.stderr[-300:]}")

                vid_part.tg_file_id = upload_segment_cb(seg_sync_path, idx, total_chunks)
                vid_part.save(update_fields=["tg_file_id"])
            segment_videos.append(seg_sync_path)

        # далее склейка concat и субтитры Whisper остаются без изменений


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

        raw_duration = _get_media_duration(merged_video_path)
        total_duration = _detect_speech_end(merged_video_path, raw_duration)
        _build_srt_whisper(merged_video_path, full_text_en, total_duration, srt_path)
        srt_escaped = srt_path.replace("\\", "/").replace(":", "\\:")

        res_final = subprocess.run([
            "ffmpeg", "-y", "-threads", "1",
            "-i", merged_video_path,
            "-t", str(total_duration),
            "-vf", (
                f"subtitles={srt_escaped}:force_style='FontSize=12,PrimaryColour=&H00FFFFFF,"
                f"OutlineColour=&H00000000,BorderStyle=1,Outline=1.5,Alignment=2,MarginV=22'"
            ),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
            final_video_path,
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
            excerpt = " ".join(" ".join(lines[:6]).split()[:45])
            author = poem.get("author", "Classic Poet")
            title = poem.get("title", "Selected Poems")
            q_str = requests.utils.quote(f"{title} {author}")
            return {
                "author": author,
                "book_title": title,
                "publisher": "Public Domain / Classic Poetry",
                "amazon_url": f"{AMAZON_HOST}{AMAZON_SEARCH_PATH}{q_str}",
                "text_en": f"Listen to these lines by {author}. | {excerpt} | Find more poems via the link in the description.",
            }
    except Exception:
        pass

    return random.choice(FALLBACK_EXCERPTS)
