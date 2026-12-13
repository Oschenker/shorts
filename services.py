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
VIDEO_MODEL = "bytedance/seedance-2.0-mini"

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

    if total_scenes >= 3 and scene_idx == 2:
        sec_per_word = 0.42
        pause_sec = text.count(",") * 0.20 + len(re.findall(r"[.!?…—]+", text)) * 0.35
        est = round(len(words) * sec_per_word + pause_sec)
        return min(12, max(6, int(est)))

    sec_per_word = 0.33
    pause_sec = text.count(",") * 0.12 + len(re.findall(r"[.!?…—]+", text)) * 0.20
    est = round(len(words) * sec_per_word + pause_sec)
    return min(12, max(5, int(est)))


def     split_script_to_scenes(raw_text: str) -> list[tuple[str, int]]:
    """
    Разбивает текст на 1–3 сцены и возвращает список (text_chunk, duration_sec):
    - При наличии '|' или '//' делит строго по разделителям пользователя.
    - Иначе через LLM делит по смыслу на 3 сцены, НЕ меняя ни одного слова автора,
      и рассчитывает точную длительность речи (5..12 с) под ритм каждой сцены.
    """
    text = raw_text.strip()
    if "|" in text or "//" in text:
        parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\||//", text) if p.strip()][:MAX_CHUNKS]
        return [(p, estimate_scene_duration(p, i + 1, len(parts))) for i, p in enumerate(parts)]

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
                                "You are a video timing director. Split the given English text into 2 to 4 logical spoken scenes. "
                                "Each scene MUST be under 15 words (max 115 characters) so the actor can speak slowly with natural pauses within 7-11 seconds. "
                                "CRITICAL RULE: Do NOT change, add, delete, or paraphrase ANY words or punctuation from the user's text."
                                "Keep the exact wording verbatim. "
                                "For each scene, estimate the exact spoken duration in integer seconds (between 5 and 12): "
                                "fast/casual speech ~2.6 words/sec, dramatic/poetic lines with pauses ~1.9 words/sec, plus 0.5s buffer. "
                                "Return ONLY a JSON object: {\"scenes\": [{\"text\": \"exact verbatim slice\", \"duration\": 6}]}"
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
                for idx, item in enumerate(raw_scenes[:MAX_CHUNKS], start=1):
                    sc_txt = re.sub(r"\s+", " ", str(item.get("text", ""))).strip()
                    if not sc_txt:
                        continue
                    dur = int(item.get("duration") or estimate_scene_duration(sc_txt, idx, len(raw_scenes)))
                    dur = min(12, max(5, dur))
                    result.append((sc_txt, dur))
                if result:
                    return result
        except Exception as err:
            print(f"[LLM SPLIT FALLBACK] {err}", flush=True)

    # Резервное деление на 1..3 части
    if len(clean) <= MAX_CHUNK_CHARS:
        return [(clean, estimate_scene_duration(clean, 1, 1))]
    words = clean.split()
    n = min(MAX_CHUNKS, max(2, math.ceil(len(clean) / MAX_CHUNK_CHARS)))
    per_part = math.ceil(len(words) / n)
    parts = [" ".join(words[i:i + per_part]) for i in range(0, len(words), per_part)][:MAX_CHUNKS]
    return [(p, estimate_scene_duration(p, i + 1, len(parts))) for i, p in enumerate(parts)]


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

def _generate_seedance_video(
    vid_asset: ProjectAsset,
    image_url: str,
    spoken_text: str,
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
        clean_speech = spoken_text.replace('"', "'").strip()
        if total_chunks > 1 and seg_index == 1:
            scene_prompt = (
                "Medium portrait of the woman from the reference image looking at the camera, "
                "speaking in a warm, friendly, natural young female voice with a clear neutral American accent, "
                f'saying the exact script once without repeating any words: "{clean_speech}". '
                "Smooth natural pacing without awkward pauses, natural lip sync, expressive gaze, "
                "crisp, clear articulation, clean silence after the final word, "
                "preserving the exact lighting and color palette of the reference image, no background music"
            )
        elif total_chunks > 1 and seg_index == 2:
            scene_prompt = (
                "Slight side angle medium close-up of the same woman from the reference image, "
                "speaking in a soft, soulful, melancholic young female voice with deep emotional nuance and a clear neutral American accent, "
                f'reading aloud the exact lines once without repeating any words: "{clean_speech}". '
                "Natural lip sync, serious and wistful facial expression throughout, strictly no smiling at all, "
                "crisp, clear articulation, clean silence after the final word, "
                "preserving the exact lighting and color palette of the reference image, no background music"
            )
        else:
            scene_prompt = (
                "Closer cinematic portrait of the same woman from the reference image looking directly at the camera, "
                "speaking in a warm, sincere, engaging young female voice with a clear neutral American accent, "
                f'saying the exact script once without repeating any words: "{clean_speech}". '
                "Natural lip sync, subtle warm smile at the end, "
                "crisp, clear articulation, clean silence after the final word, "
                "preserving the exact lighting and color palette of the reference image, no background music"
            )


        payload = {
            "model": VIDEO_MODEL,
            "prompt": scene_prompt,
            "resolution": "720p",
            "aspect_ratio": "9:16",
            "duration": duration_sec,
            "input_references": [
                {"type": "image_url", "image_url": {"url": image_url}},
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
    base_url = (site_base_url or getattr(settings, "SITE_BASE_URL", "https://oschenker.ru")).rstrip("/")
    script_parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
    if not script_parts:
        raise RuntimeError("В проекте нет сцен сценария.")

    total_chunks = len(script_parts)
    full_text_en = " ".join(a.text_chunk for a in script_parts)
    public_image_url = f"{base_url}{project.photo.image.url}"

    temp_files = []
    try:
        segment_videos = []

        for part in script_parts:
            idx = part.index
            dur_sec = estimate_scene_duration(part.text_chunk, scene_idx=idx, total_scenes=total_chunks)
            vid_part, _ = ProjectAsset.objects.get_or_create(
                project=project,
                asset_type="VIDEO_PART",
                index=idx,
                defaults={"text_chunk": part.text_chunk, "duration_sec": dur_sec},
            )

            with tempfile.NamedTemporaryFile(suffix=f"_sync{idx}.mp4", delete=False) as f_sync:
                seg_sync_path = f_sync.name
            temp_files.append(seg_sync_path)

            if vid_part.tg_file_id:
                download_asset_cb(vid_part.tg_file_id, seg_sync_path)
                segment_videos.append(seg_sync_path)
                continue

            with tempfile.NamedTemporaryFile(suffix=f"_raw{idx}.mp4", delete=False) as f_raw:
                seg_raw_path = f_raw.name
            temp_files.append(seg_raw_path)

            _generate_seedance_video(
                vid_asset=vid_part,
                image_url=public_image_url,
                spoken_text=part.text_chunk,
                duration_sec=dur_sec,
                raw_video_out=seg_raw_path,
                seg_index=idx,
                total_chunks=total_chunks,
            )

            res_seg = subprocess.run([
                "ffmpeg", "-y", "-threads", "1",
                "-i", seg_raw_path,
                "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                seg_sync_path,
            ], capture_output=True, text=True, check=False, timeout=120)
            if res_seg.returncode != 0:
                raise RuntimeError(f"FFmpeg segment {idx} error: {res_seg.stderr[-300:]}")

            vid_part.tg_file_id = upload_segment_cb(seg_sync_path, idx, total_chunks)
            vid_part.save(update_fields=["tg_file_id"])
            segment_videos.append(seg_sync_path)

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
