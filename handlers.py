import json
import os
import tempfile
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
    generate_padded_tts,
    get_random_emotional_excerpt,
    render_project_video,
    split_script_to_scenes,
    stylize_photo_to_3d,
)

BOT_TOKEN = getattr(settings, "OSCHENKER_BOT_TOKEN", os.getenv("TG_BOT_TOKEN", ""))
SITE_DOMAIN = getattr(settings, "SITE_BASE_URL", "https://oschenker.ru").rstrip("/")
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

# API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
# FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"
# BOT_TOKEN = getattr(settings, "SHORTS_BOT_TOKEN", os.environ.get("SHORTS_BOT_TOKEN", ""))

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
    step = project.current_step
    pid = project.id

    if step == "1_TEXT":
        audio_parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
        if not audio_parts:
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
                    f"<b>Шаг 1 из 5 — Сценарий (Проект #{pid})</b>\n\n"
                    f"Отправьте английский текст в чат.\n"
                    f"💡 <i>Можете поставить символ <code>|</code> в местах смысловых пауз (до 3 частей: Интро | Отрывок | Призыв), "
                    f"либо бот разобьёт текст автоматически через ИИ.</i>"
                ),
                "parse_mode": "HTML",
                "reply_markup": kb,
            })
        else:
            scenes_txt = "\n\n".join(
                f"<b>Сцена {a.index}</b> ({len(a.text_chunk)} симв.):\n<i>«{a.text_chunk}»</i>"
                for a in audio_parts
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🎙 Озвучить эти сцены ➡️", "callback_data": f"proj:{pid}:do_tts"}],
                    [{"text": "✏️ Изменить / разбить текст заново", "callback_data": f"proj:{pid}:edit_text"}],
                    [{"text": "⬅️ В главное меню", "callback_data": "menu:main"}],
                ]
            }
            tg_post("sendMessage", {
                "chat_id": user.chat_id,
                "text": f"<b>Шаг 1 из 5 — Проверка сценария (Проект #{pid})</b>\n\n{scenes_txt}",
                "parse_mode": "HTML",
                "reply_markup": kb,
            })

    elif step == "2_AUDIO":
        audio_parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
        total_sec = sum(a.duration_sec for a in audio_parts)
        summary = "\n".join(
            f"• Часть {a.index}: <b>{a.duration_sec} сек</b> ({'✅ готово' if a.tg_file_id else '⏳ не озвучено'})"
            for a in audio_parts
        )
        re_btns = [
            {"text": f"🔄 Переозвучить {a.index}", "callback_data": f"proj:{pid}:re_tts:{a.index}"}
            for a in audio_parts
        ]
        kb = {
            "inline_keyboard": [
                [{"text": "✅ Озвучка супер, выбрать героя ➡️", "callback_data": f"proj:{pid}:goto:3_HERO"}],
                re_btns,
                [{"text": "⬅️ Назад к сценарию", "callback_data": f"proj:{pid}:goto:1_TEXT"}],
            ]
        }
        tg_post("sendMessage", {
            "chat_id": user.chat_id,
            "text": (
                f"<b>Шаг 2 из 5 — Проверка озвучки (Проект #{pid})</b>\n\n"
                f"{summary}\nОбщий хронометраж: <b>{total_sec} сек</b>\n\n"
                f"Прослушайте аудиофайлы выше. Если всё устраивает — переходите к выбору персонажа:"
            ),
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
                [{"text": "⬅️ Назад к озвучке", "callback_data": f"proj:{pid}:goto:2_AUDIO"}],
            ]
        }
        tg_post("sendMessage", {
            "chat_id": user.chat_id,
            "text": f"<b>Шаг 3 из 5 — Выбор персонажа (Проект #{pid})</b>\n\nОткройте галерею с превью или отправьте новое фото:",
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
                        f"<b>Шаг 4 из 5 — Стилизация героя (Проект #{pid})</b>\n\n"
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
        audio_parts = list(project.assets.filter(asset_type="AUDIO_PART").order_by("index"))
        total_sec = sum(a.duration_sec for a in audio_parts)
        scenes_preview = "\n".join(
            f"• <b>Сцена {a.index} ({a.duration_sec}с):</b> <i>{a.text_chunk}</i>" for a in audio_parts
        )

        kb = {
            "inline_keyboard": [
                [{"text": "🚀 Запустить рендер видео", "callback_data": f"proj:{pid}:render"}],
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
                        f"<b>Шаг 5 из 5 — Финальная сборка (Проект #{pid})</b>\n\n"
                        f"🖼 <b>Герой:</b> {h.title}\n"
                        f"⏱ <b>Длительность:</b> ~{total_sec} сек ({len(audio_parts)} сцены)\n\n"
                        f"{scenes_preview}"
                    ),
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(kb),
                },
                files={"photo": img_f},
                timeout=30,
            )


def _synthesize_project_audio(user: TgUser, project: GeneratedVideo, only_index: int | None = None):
    parts = project.assets.filter(asset_type="AUDIO_PART").order_by("index")
    if only_index is not None:
        parts = parts.filter(index=only_index)

    for part in parts:
        with tempfile.NamedTemporaryFile(suffix=f"_p{part.index}.mp3", delete=False) as tmp_f:
            tmp_mp3 = tmp_f.name
        try:
            dur_sec = generate_padded_tts(part.text_chunk, tmp_mp3)
            with open(tmp_mp3, "rb") as f:
                part.local_file.save(f"proj_{project.pk}_a{part.index}.mp3", ContentFile(f.read()), save=False)
            part.duration_sec = dur_sec
            with open(part.local_file.path, "rb") as af:
                r = SESSION.post(
                    f"{API_BASE}/sendAudio",
                    data={
                        "chat_id": user.chat_id,
                        "caption": f"🎙 <b>Сцена {part.index}</b> ({dur_sec} сек): <i>{part.text_chunk}</i>",
                        "parse_mode": "HTML",
                    },
                    files={"audio": af},
                    timeout=60,
                )
            if r.ok:
                part.tg_file_id = r.json().get("result", {}).get("audio", {}).get("file_id", "")
            part.save(update_fields=["local_file", "duration_sec", "tg_file_id"])
        finally:
            if os.path.exists(tmp_mp3):
                os.remove(tmp_mp3)


def _run_project_render(user_id: int, project_id: int):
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
                    "Вернитесь на Шаг 4 и сделайте гиперреалистичный арт из фото."
                )
            else:
                user_msg = (
                    f"❌ Ошибка рендера:\n{err_text}\n\n"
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

    if not user.state.startswith("WAIT_PHOTO:"):
        tg_post("sendMessage", {
            "chat_id": chat_id,
            "text": "Чтобы загрузить героя, откройте проект и перейдите на Шаг 3 (Выбор персонажа).",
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
        # Находим открытый проект (из WAIT_HERO:<pid> или последний активный проект пользователя)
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
        for idx, sc_text in enumerate(scenes, start=1):
            ProjectAsset.objects.create(
                project=project,
                asset_type="AUDIO_PART",
                index=idx,
                text_chunk=sc_text,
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
                    "text": f"{icon_map.get(p.status, '🎬')} {p.title or f'Проект #{p.id}'} [{p.get_current_step_display()}]",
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
                            "text": f"⚠️ <b>Последняя ошибка проекта:</b>\n<pre>{err_short}</pre>",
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
                for idx, sc_text in enumerate(scenes, start=1):
                    ProjectAsset.objects.create(
                        project=project,
                        asset_type="AUDIO_PART",
                        index=idx,
                        text_chunk=sc_text,
                    )
                user.state = "IDLE"
                user.save(update_fields=["state", "updated_at"])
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
                for idx, sc_text in enumerate(scenes, start=1):
                    ProjectAsset.objects.create(
                        project=project,
                        asset_type="AUDIO_PART",
                        index=idx,
                        text_chunk=sc_text,
                    )
                user.state = "IDLE"
                user.save(update_fields=["state", "updated_at"])
                project.current_step = "1_TEXT"
                project.save(update_fields=["book", "title", "current_step", "updated_at"])
                show_project_step(user, project)


        case ["proj", pid, "do_tts"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                tg_post("sendMessage", {"chat_id": chat_id, "text": "🎙 Озвучиваю сцены через ElevenLabs..."})
                try:
                    _synthesize_project_audio(user, project)
                    project.current_step = "2_AUDIO"
                    project.save(update_fields=["current_step", "updated_at"])
                    show_project_step(user, project)
                except Exception as e:
                    tg_post("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка озвучки:\n{e}"})

        case ["proj", pid, "re_tts", idx_str]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                idx = int(idx_str)
                project.assets.filter(asset_type="VIDEO_PART", index=idx).delete()
                project.assets.filter(asset_type="FINAL_VIDEO").delete()
                tg_post("sendMessage", {"chat_id": chat_id, "text": f"🔄 Переозвучиваю сцену {idx}..."})
                try:
                    _synthesize_project_audio(user, project, only_index=idx)
                    show_project_step(user, project)
                except Exception as e:
                    tg_post("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка переозвучки:\n{e}"})

        case ["proj", pid, "upload_hero"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                user.state = f"WAIT_PHOTO:{project.id}"
                user.save(update_fields=["state", "updated_at"])
                tg_post("sendMessage", {"chat_id": chat_id, "text": "📤 Отправьте фотографию портрета в этот чат:"})

        case ["proj", pid, "pick_hero", hid]:
            if (
                (project := GeneratedVideo.objects.filter(id=int(pid), user=user).first()) and
                (hero := HeroPhoto.objects.filter(id=int(hid)).first())
            ):
                    project.photo = hero
                    project.assets.filter(asset_type__in=["VIDEO_PART", "FINAL_VIDEO"]).delete()
                    project.current_step = "4_ART"
                    project.save(update_fields=["photo", "current_step", "updated_at"])
                    show_project_step(user, project)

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


        case ["proj", pid, "render"]:
            if project := GeneratedVideo.objects.filter(id=int(pid), user=user).first():
                _run_project_render(user.id, project.id)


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


