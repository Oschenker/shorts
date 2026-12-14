import html
import json
import os
import traceback
from datetime import timedelta

import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from shorts.models import BookText, GeneratedVideo, HeroPhoto, ProjectAsset, TgUser
from shorts.services import (
    ART_STYLE_PRESETS,
    VIDEO_MODEL_PRESETS,
    estimate_scene_duration,
    get_random_emotional_excerpt,
    rebalance_scenes_for_kling,
    render_project_video,
    split_script_to_scenes,
    stylize_photo_to_3d,
)

BOT_TOKEN = getattr(settings, "OSCHENKER_BOT_TOKEN", os.getenv("TG_BOT_TOKEN", ""))
SITE_DOMAIN = getattr(settings, "SITE_BASE_URL", "https://oschenker.ru").rstrip("/")
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

SESSION = requests.Session()

def tg_post(method: str, payload: dict):
    try:
        r = SESSION.post(f"{API_BASE}/{method}", json=payload, timeout=15)
        if not r.ok:
            print(f"TG API Error [{method}]: {r.status_code} {r.text}", flush=True)
    except Exception as e:
        print(f"TG Request Exception [{method}]: {e}", flush=True)

def get_or_create_user(chat_id: int, tg_from: dict) -> TgUser:
    user, _ = TgUser.objects.get_or_create(
        chat_id=chat_id,
        defaults={
            "username": tg_from.get("username", ""),
            "first_name": tg_from.get("first_name", ""),
        },
    )
    return user

def send_main_menu(user: TgUser, prefix: str = ""):
    user.state = "IDLE"
    user.save(update_fields=["state", "updated_at"])

    if user.has_active_subscription():
        sub_line = f"💎 Подписка активна до <b>{user.paid_until:%d.%m.%Y}</b>"
    else:
        left = user.get_free_generations_left()
        sub_line = f"🎁 Бесплатных генераций: <b>{left} из {user.FREE_GENERATIONS_LIMIT}</b>"

    text = (f"{prefix}\n\n" if prefix else "") + (
        f"🎬 <b>Контент-завод Shorts / Reels</b>\n"
        f"{sub_line}\n\n"
        f"Выберите действие:"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "🆕 Новый проект", "callback_data": "proj:new"}],
            [{"text": "📂 Мои проекты", "callback_data": "proj:list"}],
        ]
    }
    tg_post("sendMessage", {"chat_id": user.chat_id, "text": text, "parse_mode": "HTML", "reply_markup": kb})

def show_project_step(user: TgUser, project: GeneratedVideo):
    """4-шаговый мастер: 1_TEXT -> 3_HERO -> 4_ART -> 5_VIDEO (совместимо со старыми кодами шагов в БД)."""
    step = project.current_step
    pid = project.id

    if step in ("1_TEXT", "2_AUDIO"):
        parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
        if not parts and project.book:
            scenes = split_script_to_scenes(project.book.text_en)
            for idx, (sc_text, dur_sec, sc_dir) in enumerate(scenes, start=1):
                ProjectAsset.objects.create(
                    project=project,
                    asset_type="AUDIO_PART",
                    index=idx,
                    text_chunk=sc_text,
                    duration_sec=dur_sec,
                    direction=sc_dir,
                )

            parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))

        if not parts:
            user.state = f"WAIT_TEXT:{pid}"
            user.save(update_fields=["state", "updated_at"])
            kb = {
                "inline_keyboard": [
                    [{"text": "📚 Выбрать из базы текстов", "callback_data": f"proj:{pid}:list_texts"}],
                    [{"text": "🎲 Случайный отрывок", "callback_data": f"proj:{pid}:rand_text"}],
                    [{"text": "⬅️ В главное меню", "callback_data": "menu:main"}],
                ]
            }
            tg_post("sendMessage", {
                "chat_id": user.chat_id,
                "text": (
                    f"<b>Шаг 1 из 4 — Сценарий (Проект #{pid})</b>\n\n"
                    f"Отправьте английский текст в чат или выберите из базы.\n"
                    f"💡 <i>Можете поставить символ <code>|</code> в местах смысловых пауз (до 3 сцен: Интро | Отрывок | Призыв), "
                    f"либо ИИ разобьёт текст сам.</i>"
                ),
                "parse_mode": "HTML",
                "reply_markup": kb,
            })
        else:
            total_sec = sum(
                a.duration_sec or estimate_scene_duration(a.text_chunk, scene_idx=a.index, total_scenes=len(parts))
                for a in parts
            )

            scenes_txt = "\n\n".join(
                f"<b>Сцена {a.index}</b> (~{a.duration_sec or estimate_scene_duration(a.text_chunk, scene_idx=a.index, total_scenes=len(parts))}с):\n"
                f"<i>«{a.text_chunk}»</i>\n"
                f"🎭 <code>{html.escape(a.direction)}</code>"
                for a in parts
            )

            kb = {
                "inline_keyboard": [
                    [{"text": "✅ Утвердить сценарий и выбрать героя ➡️", "callback_data": f"proj:{pid}:goto:3_HERO"}],
                    [{"text": "✏️ Изменить / разбить текст заново", "callback_data": f"proj:{pid}:edit_text"}],
                    [{"text": "⬅️ В главное меню", "callback_data": "menu:main"}],
                ]
            }
            tg_post("sendMessage", {
                "chat_id": user.chat_id,
                "text": f"<b>Шаг 1 из 4 — Проверка сценария (Проект #{pid}, ~{total_sec}с)</b>\n\n{scenes_txt}",
                "parse_mode": "HTML",
                "reply_markup": kb,
            })

    elif step == "3_HERO":
        user.state = f"WAIT_HERO:{pid}"
        user.save(update_fields=["state", "updated_at"])
        kb = {
            "inline_keyboard": [
                [{"text": "🖼 Выбрать из галереи (с превью)", "switch_inline_query_current_chat": "heroes"}],
                [{"text": "⬆️ Загрузить новое фото", "callback_data": f"proj:{pid}:upload_hero"}],
                [{"text": "⬅️ Назад к сценарию", "callback_data": f"proj:{pid}:goto:1_TEXT"}],
            ]
        }
        tg_post("sendMessage", {
            "chat_id": user.chat_id,
            "text": f"<b>Шаг 2 из 4 — Выбор персонажа (Проект #{pid})</b>\n\nОткройте галерею с превью или отправьте новое фото:",
            "parse_mode": "HTML",
            "reply_markup": kb,
        })

    elif step == "4_ART":
        h = project.photo
        if not h:
            project.current_step = "3_HERO"
            project.save(update_fields=["current_step"])
            show_project_step(user, project)
            return

        style_btns = [
            [{"text": cfg["label"], "callback_data": f"proj:{pid}:make_art:{s_key}"}]
            for s_key, cfg in ART_STYLE_PRESETS.items()
        ]
        kb = {
            "inline_keyboard": [
                *style_btns,
                [{"text": "➡️ Оставить текущее изображение", "callback_data": f"proj:{pid}:goto:5_VIDEO"}],
                [{"text": "⬅️ Назад к выбору героя", "callback_data": f"proj:{pid}:goto:3_HERO"}],
            ]
        }
        with open(h.image.path, "rb") as img_f:
            SESSION.post(
                f"{API_BASE}/sendPhoto",
                data={
                    "chat_id": user.chat_id,
                    "caption": (
                        f"<b>Шаг 3 из 4 — Стилизация героя (Проект #{pid})</b>\n\n"
                        f"Текущий персонаж: <b>{h.title}</b>\n"
                        f"Выберите стиль художественной обработки (защита от фильтра дипфейков):"
                    ),
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(kb),
                },
                files={"photo": img_f},
                timeout=30,
            )

    elif step == "5_VIDEO":
        h = project.photo
        parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
        total_sec = sum(
            a.duration_sec or estimate_scene_duration(a.text_chunk, scene_idx=a.index, total_scenes=len(parts))
            for a in parts
        )
        scenes_preview = "\n".join(
            f"• <b>Сцена {a.index} (~{a.duration_sec or estimate_scene_duration(a.text_chunk, scene_idx=a.index, total_scenes=len(parts))}с):</b> <i>{a.text_chunk}</i>"
            for a in parts
        )

        model_btns = [
            [{"text": cfg["label"], "callback_data": f"proj:{pid}:render:{m_key}"}]
            for m_key, cfg in VIDEO_MODEL_PRESETS.items()
        ]
        kb = {
            "inline_keyboard": [
                *model_btns,
                [{"text": "⬅️ Назад к стилизации", "callback_data": f"proj:{pid}:goto:4_ART"}],
                [{"text": "⬅️ В главное меню", "callback_data": "menu:main"}],
            ]
        }

        with open(h.image.path, "rb") as img_f:
            SESSION.post(
                f"{API_BASE}/sendPhoto",
                data={
                    "chat_id": user.chat_id,
                    "caption": (
                        f"<b>Шаг 4 из 4 — Финальная сборка (Проект #{pid})</b>\n\n"
                        f"🖼 <b>Герой:</b> {h.title}\n"
                        f"⏱ <b>Длительность:</b> ~{total_sec} сек ({len(parts)} сцены, прямая озвучка Seedance)\n\n"
                        f"{scenes_preview}"
                    ),
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(kb),
                },
                files={"photo": img_f},
                timeout=30,
            )

def _run_project_render(user_id: int, project_id: int, model_key: str = "seedance20mini"):
    final_video_path = None
    project = None
    try:
        user = TgUser.objects.get(id=user_id)
        if not user.can_generate_video():
            tg_post("sendMessage", {
                "chat_id": user.chat_id,
                "text": f"⛔ Лимит в {user.FREE_GENERATIONS_LIMIT} бесплатные генерации исчерпан.",
            })
            return

        with transaction.atomic():
            active_cut = timezone.now() - timedelta(minutes=6)
            if GeneratedVideo.objects.select_for_update().filter(
                user=user, status="PROCESSING", updated_at__gte=active_cut
            ).exists():
                tg_post("sendMessage", {
                    "chat_id": user.chat_id,
                    "text": "⏳ Рендер уже запущен, дождитесь завершения текущего процесса!",
                })
                return

            project = GeneratedVideo.objects.get(id=project_id, user=user)

            if model_key == "kling":
                parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
                if any(p.duration_sec not in (5, 10) for p in parts):
                    full_txt = project.book.text_en if project.book else " ".join(p.text_chunk for p in parts)
                    rebalanced = rebalance_scenes_for_kling(full_txt)
                    project.assets.all().delete()
                    for idx, (sc_txt, dur, sc_dir) in enumerate(rebalanced, start=1):
                        ProjectAsset.objects.create(
                            project=project,
                            asset_type="AUDIO_PART",
                            index=idx,
                            text_chunk=sc_txt,
                            duration_sec=dur,
                            direction=sc_dir,
                        )

                    tg_post("sendMessage", {
                        "chat_id": user.chat_id,
                        "text": f"✂️ Сценарий адаптирован под 5с/10с слоты Kling ({len(rebalanced)} сцены).",
                    })

            project.status = "PROCESSING"
            project.error_message = ""
            project.save(update_fields=["status", "error_message", "updated_at"])

        tg_post("sendMessage", {"chat_id": user.chat_id, "text": "⚙️ Запущен рендер сцен (~45–90 сек)..."})

        def upload_segment_cb(local_path: str, idx: int, total: int) -> str:
            with open(local_path, "rb") as vf:
                r = SESSION.post(
                    f"{API_BASE}/sendVideo",
                    data={
                        "chat_id": user.chat_id,
                        "caption": f"🎞 <b>Сцена {idx}/{total} готова</b>",
                        "parse_mode": "HTML",
                    },
                    files={"video": vf},
                    timeout=90,
                )
            if not r.ok:
                raise RuntimeError(f"Telegram segment upload error {r.status_code}: {r.text}")
            return r.json()["result"]["video"]["file_id"]

        def download_asset_cb(file_id: str, dest_path: str):
            f_info = SESSION.get(f"{API_BASE}/getFile", params={"file_id": file_id}, timeout=20).json()
            file_bytes = SESSION.get(f"{FILE_BASE}/{f_info['result']['file_path']}", timeout=60).content
            with open(dest_path, "wb") as out:
                out.write(file_bytes)

        final_video_path = render_project_video(
            project=project,
            upload_segment_cb=upload_segment_cb,
            download_asset_cb=download_asset_cb,
            site_base_url=SITE_DOMAIN,
            model_key=model_key,
        )

        caption = f"✅ <b>Финальный ролик готов!</b> (Проект #{project.id})"
        with open(final_video_path, "rb") as vf:
            raw_resp = SESSION.post(
                f"{API_BASE}/sendVideo",
                data={"chat_id": user.chat_id, "caption": caption, "parse_mode": "HTML"},
                files={"video": vf},
                timeout=90,
            )
        if not raw_resp.ok:
            raise RuntimeError(f"Telegram sendVideo error {raw_resp.status_code}: {raw_resp.text}")

        tg_file_id = raw_resp.json().get("result", {}).get("video", {}).get("file_id", "")
        ProjectAsset.objects.update_or_create(
            project=project,
            asset_type="FINAL_VIDEO",
            index=0,
            defaults={"tg_file_id": tg_file_id},
        )
        project.status = "DONE"
        project.error_message = ""
        project.save(update_fields=["status", "error_message", "updated_at"])

    except BaseException as e:
        tb_str = traceback.format_exc()
        print(tb_str, flush=True)

        if project is not None:
            project.status = "ERROR"
            project.error_message = f"{e}\n\n{tb_str}"[:3000]
            project.save(update_fields=["status", "error_message", "updated_at"])

        if isinstance(e, (SystemExit, KeyboardInterrupt)):
            raise

        if u := TgUser.objects.filter(id=user_id).first():
            err_text = str(e)
            if "may contain real person" in err_text:
                user_msg = (
                    "⚠️ <b>Сработал фильтр реального лица</b>\n\n"
                    "Вернитесь на Шаг 3 и выберите другой стиль арта."
                )
            else:
                safe_err = html.escape(err_text[:800])
                user_msg = (
                    f"❌ Ошибка рендера:\n<pre>{safe_err}</pre>\n\n"
                    f"💡 <i>Готовые сцены сохранены в проекте — нажмите «Запустить рендер» ещё раз для продолжения.</i>"
                )
            tg_post("sendMessage", {"chat_id": u.chat_id, "text": user_msg, "parse_mode": "HTML"})

    finally:
        if final_video_path and os.path.exists(final_video_path):
            os.remove(final_video_path)

def handle_start(message: dict):
    chat_id = message["chat"]["id"]
    user = get_or_create_user(chat_id, message.get("from", {}))
    send_main_menu(user)

def handle_photo(message: dict, photo_obj: dict):
    chat_id = message["chat"]["id"]
    user = get_or_create_user(chat_id, message.get("from", {}))

    if not (user.state.startswith("WAIT_PHOTO:") or user.state.startswith("WAIT_HERO:")):
        tg_post("sendMessage", {
            "chat_id": chat_id,
            "text": "Чтобы загрузить героя, откройте проект и перейдите на Шаг 2 (Выбор персонажа).",
        })
        return

    proj_id = int(user.state.split(":")[1])
    project = GeneratedVideo.objects.filter(id=proj_id, user=user).first()
    if not project:
        send_main_menu(user)
        return

    file_id = photo_obj["file_id"]
    f_info = SESSION.get(f"{API_BASE}/getFile", params={"file_id": file_id}, timeout=15).json()
    file_path = f_info["result"]["file_path"]
    img_bytes = SESSION.get(f"{FILE_BASE}/{file_path}", timeout=30).content

    hero = HeroPhoto(user=user, title=f"Фото #{HeroPhoto.objects.count() + 1}")
    hero.image.save(f"hero_{chat_id}_{photo_obj['file_unique_id']}.jpg", ContentFile(img_bytes), save=True)

    user.state = "IDLE"
    user.save(update_fields=["state", "updated_at"])

    project.photo = hero
    project.current_step = "4_ART"
    project.save(update_fields=["photo", "current_step", "updated_at"])
    show_project_step(user, project)

def handle_text(message: dict, text: str):
    chat_id = message["chat"]["id"]
    user = get_or_create_user(chat_id, message.get("from", {}))
    clean_text = text.strip()

    if clean_text.startswith("/pick_hero_"):
        hero_id = int(clean_text.replace("/pick_hero_", "").strip())
        hero = HeroPhoto.objects.filter(id=hero_id).first()
        if user.state.startswith("WAIT_HERO:"):
            proj_id = int(user.state.split(":")[1])
            project = GeneratedVideo.objects.filter(id=proj_id, user=user).first()
        else:
            project = GeneratedVideo.objects.filter(user=user).order_by("-updated_at").first()

        if hero and project:
            user.state = "IDLE"
            user.save(update_fields=["state", "updated_at"])
            project.photo = hero
            project.assets.filter(asset_type__in=["VIDEO_PART", "FINAL_VIDEO"]).delete()
            project.current_step = "4_ART"
            project.save(update_fields=["photo", "current_step", "updated_at"])
            show_project_step(user, project)
        return

    if user.state.startswith("WAIT_TEXT:"):
        proj_id = int(user.state.split(":")[1])
        project = GeneratedVideo.objects.filter(id=proj_id, user=user).first()
        if not project:
            send_main_menu(user)
            return

        tg_post("sendMessage", {"chat_id": chat_id, "text": "🧠 Разбиваю сценарий на смысловые сцены..."})
        scenes = split_script_to_scenes(clean_text)

        book = BookText.objects.create(
            author="Custom Author",
            book_title=f"Сценарий #{BookText.objects.count() + 1}",
            text_en=clean_text,
        )
        project.book = book
        project.title = f"Проект #{project.id} ({clean_text[:24]}...)"
        project.assets.all().delete()
        for idx, (sc_text, dur_sec, sc_dir) in enumerate(scenes, start=1):
            ProjectAsset.objects.create(
                project=project,
                asset_type="AUDIO_PART",
                index=idx,
                text_chunk=sc_text,
                duration_sec=dur_sec,
                direction=sc_dir,
            )


        user.state = "IDLE"
        user.save(update_fields=["state", "updated_at"])

        project.current_step = "1_TEXT"
        project.save(update_fields=["book", "title", "current_step", "updated_at"])
        show_project_step(user, project)
        return

    send_main_menu(user, "Выберите действие в меню:")

def handle_callback(cb_id: str, chat_id: int, tg_from: dict, data: str):
    tg_post("answerCallbackQuery", {"callback_query_id": cb_id})
    user = get_or_create_user(chat_id, tg_from)

    match data.split(":"):
        case ["menu", "main"]:
            send_main_menu(user)

        case ["proj", "new"]:
            project = GeneratedVideo.objects.create(user=user, current_step="1_TEXT", status="DRAFT")
            show_project_step(user, project)

        case ["proj", "list"]:
            projects = GeneratedVideo.objects.filter(user=user).order_by("-id")[:10]
            if not projects:
                tg_post("sendMessage", {"chat_id": chat_id, "text": "У вас пока нет проектов. Нажмите «🆕 Новый проект»."})
                return
            icon_map = {"DONE": "✅", "PROCESSING": "⏳", "ERROR": "❌", "DRAFT": "📝"}
            btns = [
                [{
                    "text": f"{icon_map.get(p.status, '🎬')} {p.title or f'Проект #{p.id}'}",
                    "callback_data": f"proj:{p.id}:open",
                }]
                for p in projects
            ]
            btns.append([{"text": "⬅️ Назад", "callback_data": "menu:main"}])
            tg_post("sendMessage", {"chat_id": chat_id, "text": "📂 Ваши проекты:", "reply_markup": {"inline_keyboard": btns}})

        case ["proj", pid, "open"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                final_asset = project.assets.filter(asset_type="FINAL_VIDEO").exclude(tg_file_id="").first()
                if final_asset:
                    kb = {
                        "inline_keyboard": [
                            [{"text": "🛠 Открыть шаги проекта", "callback_data": f"proj:{project.id}:goto:{project.current_step}"}],
                            [{"text": "⬅️ К списку проектов", "callback_data": "proj:list"}],
                        ]
                    }
                    tg_post("sendVideo", {
                        "chat_id": chat_id,
                        "video": final_asset.tg_file_id,
                        "caption": f"🎬 <b>{project.title or f'Проект #{project.id}'}</b>",
                        "parse_mode": "HTML",
                        "reply_markup": kb,
                    })
                else:
                    if project.status == "ERROR" and project.error_message:
                        err_short = project.error_message[:500]
                        tg_post("sendMessage", {
                            "chat_id": chat_id,
                            "text": f"⚠️ <b>Последняя ошибка проекта:</b>\n{err_short}",
                            "parse_mode": "HTML",
                        })
                    show_project_step(user, project)

        case ["proj", pid, "goto", target_step]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                project.current_step = target_step
                project.save(update_fields=["current_step", "updated_at"])
                show_project_step(user, project)

        case ["proj", pid, "edit_text"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                project.assets.all().delete()
                project.current_step = "1_TEXT"
                project.save(update_fields=["current_step", "updated_at"])
                show_project_step(user, project)

        case ["proj", pid, "list_texts"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                books = BookText.objects.order_by("-id")[:8]
                if not books:
                    tg_post("sendMessage", {"chat_id": chat_id, "text": "В базе пока нет сохранённых текстов."})
                    return
                btns = [
                    [{
                        "text": f"📖 {b.book_title}: {b.text_en.strip()[:28]}...",
                        "callback_data": f"proj:{pid}:pick_text:{b.id}",
                    }]
                    for b in books
                ]
                btns.append([{"text": "⬅️ Назад", "callback_data": f"proj:{pid}:goto:1_TEXT"}])
                tg_post("sendMessage", {
                    "chat_id": chat_id,
                    "text": "📚 Выберите текст из базы для этого проекта:",
                    "reply_markup": {"inline_keyboard": btns},
                })

        case ["proj", pid, "pick_text", bid]:
            project = GeneratedVideo.objects.filter(id=int(pid), user=user).first()
            book = BookText.objects.filter(id=int(bid)).first()
            if project and book:
                tg_post("sendMessage", {"chat_id": chat_id, "text": "🧠 Разбиваю выбранный текст на смысловые сцены..."})
                scenes = split_script_to_scenes(book.text_en)
                project.book = book
                project.title = f"{book.author} — {book.book_title}"[:180]
                project.assets.all().delete()
                for idx, (sc_text, dur_sec, sc_dir) in enumerate(scenes, start=1):
                    ProjectAsset.objects.create(
                        project=project,
                        asset_type="AUDIO_PART",
                        index=idx,
                        text_chunk=sc_text,
                        duration_sec=dur_sec,
                        direction=sc_dir,
                    )


                user.state = "IDLE"
                user.save(update_fields=["state", "updated_at"])
                project.current_step = "1_TEXT"
                project.save(update_fields=["book", "title", "current_step", "updated_at"])
                show_project_step(user, project)

        case ["proj", pid, "rand_text"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                item = get_random_emotional_excerpt()
                scenes = split_script_to_scenes(item["text_en"])
                book = BookText.objects.create(
                    author=item["author"],
                    book_title=item["book_title"],
                    publisher=item["publisher"],
                    amazon_url=item["amazon_url"],
                    text_en=item["text_en"],
                )
                project.book = book
                project.title = f"{item['author']} — {item['book_title']}"[:180]
                project.assets.all().delete()
                for idx, (sc_text, dur_sec, sc_dir) in enumerate(scenes, start=1):
                    ProjectAsset.objects.create(
                        project=project,
                        asset_type="AUDIO_PART",
                        index=idx,
                        text_chunk=sc_text,
                        duration_sec=dur_sec,
                        direction=sc_dir,
                    )

                user.state = "IDLE"
                user.save(update_fields=["state", "updated_at"])
                show_project_step(user, project)

        case ["proj", pid, "upload_hero"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                user.state = f"WAIT_PHOTO:{project.id}"
                user.save(update_fields=["state", "updated_at"])
                tg_post("sendMessage", {"chat_id": chat_id, "text": "📤 Отправьте фотографию портрета в этот чат:"})

        case ["proj", pid, "make_art", style_key]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                if not project.photo:
                    return
                preset_label = ART_STYLE_PRESETS.get(style_key, {}).get("label", style_key)
                tg_post("sendMessage", {"chat_id": chat_id, "text": f"🎨 Создаю арт ({preset_label}, ~15–25 сек)..."})
                try:
                    art_bytes = stylize_photo_to_3d(project.photo.image.path, style_key=style_key)
                    art_hero = HeroPhoto(
                        user=user,
                        title=f"{project.photo.title} ({style_key})",
                        is_stylized=True,
                    )
                    art_hero.image.save(f"hero_art_{project.photo.id}_{style_key}.jpg", ContentFile(art_bytes), save=True)
                    project.photo = art_hero
                    project.assets.filter(asset_type__in=["VIDEO_PART", "FINAL_VIDEO"]).delete()
                    project.current_step = "5_VIDEO"
                    project.save(update_fields=["photo", "current_step", "updated_at"])
                    show_project_step(user, project)
                except Exception as e:
                    tg_post("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка стилизации:\n{e}"})

        case ["proj", pid, "render", model_key]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                _run_project_render(user.id, project.id, model_key=model_key)

def handle_inline_query(inline_query_id: str, tg_from: dict, query: str):
    heroes = HeroPhoto.objects.order_by("-id")[:25]
    results = []
    for h in heroes:
        if not h.image:
            continue
        img_url = f"{SITE_DOMAIN}{h.image.url}"
        results.append({
            "type": "photo",
            "id": str(h.id),
            "photo_url": img_url,
            "thumb_url": img_url,
            "title": h.title,
            "input_message_content": {
                "message_text": f"/pick_hero_{h.id}",
            },
        })
    tg_post("answerInlineQuery", {"inline_query_id": inline_query_id, "results": results, "cache_time": 5})
