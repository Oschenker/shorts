from datetime import timedelta
import json
import os

from django.db import transaction
from django.utils import timezone
import requests
from django.conf import settings
from django.core.files.base import ContentFile

from shorts.models import BookAudioSegment, BookText, GeneratedVideo, HeroPhoto, TgUser
from shorts.services import (
    MAX_TOTAL_CHARS,
    _split_text_chunks,
    compress_text_via_llm,
    get_random_emotional_excerpt,
    render_pipeline_video,
    stylize_photo_to_3d,
)

BOT_TOKEN = getattr(settings, "OSCHENKER_BOT_TOKEN", os.getenv("TG_BOT_TOKEN", ""))
SITE_DOMAIN = "https://oschenker.ru"

TG_API_HOST = "https://telegram.org"
API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
FILE_BASE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

SESSION = requests.Session()


def tg_post(method: str, payload: dict):
    resp = SESSION.post(f"{API_BASE}/{method}", json=payload, timeout=15)
    if not resp.ok:
        print(f"TG API ERROR [{method}]: {resp.status_code} {resp.text}", flush=True)


def tg_send_photo(chat_id: int, image_path: str, caption: str, reply_markup: dict | None = None):
    data = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    with open(image_path, "rb") as img:
        resp = SESSION.post(f"{API_BASE}/sendPhoto", data=data, files={"photo": img}, timeout=20)
        if not resp.ok:
            print(f"TG API ERROR [sendPhoto]: {resp.status_code} {resp.text}", flush=True)


def get_user(from_user: dict, chat_id: int) -> TgUser:
    username = from_user.get("username") or ""
    first_name = from_user.get("first_name") or ""
    user, _ = TgUser.objects.get_or_create(
        chat_id=chat_id,
        defaults={"username": username, "first_name": first_name},
    )
    if user.username != username or user.first_name != first_name:
        user.username = username
        user.first_name = first_name
        user.save(update_fields=["username", "first_name", "updated_at"])
    return user


def send_main_menu(user: TgUser, prefix: str = ""):
    photo_name = user.selected_photo.title if user.selected_photo else "❌ Не выбрано"
    text_name = (
        f"{user.selected_text.author} — {user.selected_text.book_title}"
        if user.selected_text else "❌ Не выбран"
    )

    msg = (f"{prefix}\n\n" if prefix else "") + (
        f"🎬 <b>Конвейер генерации видео</b>\n"
        f"🖼 <b>Текущее фото:</b> {photo_name}\n"
        f"📖 <b>Текущий текст:</b> {text_name}\n"
        f"{user.get_limit_info()}\n"
        f"Выберите действие:"
    )
    rows = [
        [
            {"text": "🖼 Выбрать фото", "switch_inline_query_current_chat": "heroes"},
            {"text": "⬆️ Новое фото", "callback_data": "photo:upload"},
        ],
    ]
    if user.selected_photo:
        rows.append([{"text": "🎨 Сделать Арт из фото", "callback_data": "photo:stylize"}])

    rows.extend([
        [{"text": "📝 Выбрать текст", "callback_data": "menu:text"}],
        [{"text": "🚀 Создать видео", "callback_data": "menu:confirm"}],
        [{"text": "🎞 Мои видео", "callback_data": "video:list"}],
    ])
    kb = {"inline_keyboard": rows}

    tg_post("sendMessage", {"chat_id": user.chat_id, "text": msg, "parse_mode": "HTML", "reply_markup": kb})


def _send_text_list(chat_id: int):
    texts = BookText.objects.prefetch_related("audio_segments").order_by("-id")[:8]
    btns = []
    for t in texts:
        preview_line = t.text_en.strip().replace("\n", " ")[:34] + "..."
        btns.append([{"text": f"📖 {preview_line}", "callback_data": f"text:pick:{t.id}"}])

        # Под текстом выводим кнопки его аудиофайлов с крестиком для удаления
        for seg in t.audio_segments.all():
            fname = os.path.basename(seg.audio_file.name) if seg.audio_file else f"audio_{seg.index}.mp3"
            btns.append([{"text": f"❌ {fname}", "callback_data": f"audio:del:{seg.id}"}])

    btns.append([{"text": "➕ Добавить новый", "callback_data": "text:random"}])
    btns.append([{"text": "⬅️ Назад", "callback_data": "menu:main"}])
    msg = "📝 Выберите текст из списка (нажмите ❌ на аудио, чтобы удалить озвучку):" if texts else "В базе пока нет текстов:"
    tg_post("sendMessage", {"chat_id": chat_id, "text": msg, "reply_markup": {"inline_keyboard": btns}})



def _propose_random_text(user: TgUser):
    found = get_random_emotional_excerpt()
    book = BookText.objects.create(**found)
    user.selected_text = book
    user.state = "IDLE"
    user.save(update_fields=["selected_text", "state", "updated_at"])

    msg = (
        f"🎲 <b>Предложенный отрывок:</b>\n\n"
        f"👤 <b>Автор:</b> {book.author}\n"
        f"📖 <b>Книга:</b> {book.book_title}\n\n"
        f"<i>«{book.text_en}»</i>"
    )
    kb = {"inline_keyboard": [
        [{"text": "✅ Оставить этот текст", "callback_data": "menu:main"}],
        [{"text": "🔄 Попробовать еще", "callback_data": "text:random"}],
        [{"text": "✍️ Ввести свой текст вручную", "callback_data": "text:upload"}],
    ]}
    tg_post("sendMessage", {"chat_id": user.chat_id, "text": msg, "parse_mode": "HTML", "reply_markup": kb})


def _run_render(user_id: int, photo_id: int, book_id: int):
    final_video_path = None
    gen_video = None
    try:
        user = TgUser.objects.get(id=user_id)
        if not user.can_generate_video():
            tg_post("sendMessage", {
                "chat_id": user.chat_id,
                "text": f"⛔ Лимит в {user.FREE_GENERATIONS_LIMIT} бесплатные генерации исчерпан.",
            })
            return

        photo = HeroPhoto.objects.get(id=photo_id)
        book = BookText.objects.get(id=book_id)

        with transaction.atomic():
            active_cut = timezone.now() - timedelta(minutes=6)
            if GeneratedVideo.objects.select_for_update().filter(
                user=user, status="PROCESSING", updated_at__gte=active_cut
            ).exists():
                tg_post("sendMessage", {
                    "chat_id": user.chat_id,
                    "text": "⏳ Сборка уже запущена, дождитесь завершения текущего процесса!",
                })
                return

            gen_video = (
                GeneratedVideo.objects.filter(user=user, photo=photo, book=book, tg_file_id="")
                .order_by("-id")
                .first()
            )
            if gen_video:
                gen_video.status = "PROCESSING"
                gen_video.error_message = ""
                gen_video.save(update_fields=["status", "error_message", "updated_at"])
            else:
                gen_video = GeneratedVideo.objects.create(
                    user=user, photo=photo, book=book, status="PROCESSING"
                )

        def upload_audio_cb(local_path: str, idx: int, total: int) -> str:
            cap = f"🎙 <b>Озвучка части {idx}/{total}</b>"
            with open(local_path, "rb") as af:
                r = SESSION.post(
                    f"{API_BASE}/sendAudio",
                    data={"chat_id": user.chat_id, "caption": cap, "parse_mode": "HTML"},
                    files={"audio": af},
                    timeout=60,
                )
            if not r.ok:
                raise RuntimeError(f"Telegram audio upload error {r.status_code}: {r.text}")
            return r.json()["result"]["audio"]["file_id"]

        def upload_segment_cb(local_path: str, idx: int, total: int) -> str:
            cap = (
                f"🎞 <b>Часть {idx}/{total} готова</b>, собираю финал..."
                if total > 1 else "🎞 <b>Сцена готова</b>, накладываю субтитры..."
            )
            with open(local_path, "rb") as vf:
                r = SESSION.post(
                    f"{API_BASE}/sendVideo",
                    data={"chat_id": user.chat_id, "caption": cap, "parse_mode": "HTML"},
                    files={"video": vf},
                    timeout=90,
                )
            if not r.ok:
                raise RuntimeError(f"Telegram segment upload error {r.status_code}: {r.text}")
            return r.json()["result"]["video"]["file_id"]

        def download_segment_cb(file_id: str, dest_path: str):
            f_info = SESSION.get(f"{API_BASE}/getFile", params={"file_id": file_id}, timeout=20).json()
            file_bytes = SESSION.get(f"{FILE_BASE}/{f_info['result']['file_path']}", timeout=60).content
            with open(dest_path, "wb") as out:
                out.write(file_bytes)

        final_video_path = render_pipeline_video(
            gen_video=gen_video,
            upload_segment_cb=upload_segment_cb,
            download_segment_cb=download_segment_cb,
            upload_audio_cb=upload_audio_cb,
            site_base_url=SITE_DOMAIN,
        )

        caption = f"✅ <b>Ролик готов!</b>\n📖 {book.author} — <i>{book.book_title}</i>\n🔗 {book.amazon_url}"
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
        gen_video.tg_file_id = tg_file_id
        gen_video.status = "DONE"
        gen_video.error_message = ""
        gen_video.save(update_fields=["tg_file_id", "status", "error_message", "updated_at"])

    except BaseException as e:
        import traceback
        tb_str = traceback.format_exc()
        print(tb_str, flush=True)

        if gen_video is not None:
            gen_video.status = "ERROR"
            gen_video.error_message = f"{e}\n\n{tb_str}"[:3000]
            gen_video.save(update_fields=["status", "error_message", "updated_at"])

        if isinstance(e, (SystemExit, KeyboardInterrupt)):
            raise

        if u := TgUser.objects.filter(id=user_id).first():
            err_text = str(e)
            if "may contain real person" in err_text:
                user_msg = (
                    "⚠️ <b>Не удалось создать видео</b>\n\n"
                    "Вы загрузили фото реального человека. "
                    "Создание видео возможно только на основе рисунка или генерированного персонажа."
                )
            elif "copyright restrictions" in err_text:
                user_msg = (
                    "⚠️ <b>Сработал фильтр авторских прав аудио</b>\n\n"
                    "Нажмите «Создать» ещё раз — готовые части уже сохранены, конвейер продолжит с места остановки."
                )
            else:
                user_msg = (
                    f"❌ Ошибка рендера:\n{err_text}\n\n"
                    f"💡 <i>Все уже готовые части сохранены — просто нажмите «Создать» ещё раз для продолжения.</i>"
                )
            tg_post("sendMessage", {"chat_id": u.chat_id, "text": user_msg, "parse_mode": "HTML"})
    finally:
        if final_video_path and os.path.exists(final_video_path):
            os.remove(final_video_path)


def handle_inline_query(iq_id: str, from_user: dict, query: str):
    photos = HeroPhoto.objects.order_by("-id")[:20]
    results = []
    for p in photos:
        photo_url = f"{SITE_DOMAIN}{p.image.url}"
        results.append({
            "type": "photo",
            "id": f"hero_{p.id}",
            "photo_url": photo_url,
            "thumbnail_url": photo_url,
            "title": p.title,
            "input_message_content": {"message_text": f"/pick_photo_{p.id}"},
        })
    tg_post("answerInlineQuery", {
        "inline_query_id": iq_id,
        "results": results,
        "cache_time": 1,
        "is_personal": True,
    })


def handle_start(msg: dict):
    user = get_user(msg.get("from", {}), msg["chat"]["id"])
    user.state = "IDLE"
    user.save(update_fields=["state", "updated_at"])
    send_main_menu(user)


def handle_photo(msg: dict, largest_photo: dict):
    user = get_user(msg.get("from", {}), msg["chat"]["id"])
    if user.state != "WAIT_PHOTO":
        send_main_menu(user)
        return

    f_info = SESSION.get(f"{API_BASE}/getFile", params={"file_id": largest_photo["file_id"]}, timeout=15).json()
    img_bytes = SESSION.get(f"{FILE_BASE}/{f_info['result']['file_path']}", timeout=20).content

    title = (msg.get("caption") or f"Hero #{HeroPhoto.objects.count() + 1}").strip()
    hero = HeroPhoto(title=title)
    hero.image.save(f"hero_{user.chat_id}_{msg['message_id']}.jpg", ContentFile(img_bytes), save=True)

    user.selected_photo = hero
    user.state = "IDLE"
    user.save(update_fields=["selected_photo", "state", "updated_at"])
    send_main_menu(user, f"✅ Новое фото сохранено и выбрано: <b>{hero.title}</b>")


def handle_text(msg: dict, text: str):
    user = get_user(msg.get("from", {}), msg["chat"]["id"])
    clean_text = text.strip()

    if clean_text.startswith("/pick_photo_"):
        pid = int(clean_text.split("_")[-1])
        if photo := HeroPhoto.objects.filter(id=pid).first():
            user.selected_photo = photo
            user.state = "IDLE"
            user.save(update_fields=["selected_photo", "state", "updated_at"])
            send_main_menu(user, f"✅ Выбрано фото: <b>{photo.title}</b>")
        return

    if user.state == "WAIT_TEXT":
        if len(clean_text) > MAX_TOTAL_CHARS:
            est_sec = round(len(clean_text) / 12.0)
            book = BookText.objects.create(
                author="Custom Author",
                book_title=f"Длинный отрывок #{BookText.objects.count() + 1}",
                text_en=clean_text,
            )
            kb = {"inline_keyboard": [
                [{"text": "✨ Сократить через ИИ до 30 сек", "callback_data": f"text:shorten:{book.id}"}],
                [{"text": "✍️ Отправить другой текст", "callback_data": "text:upload"}],
            ]}
            tg_post("sendMessage", {
                "chat_id": user.chat_id,
                "text": (
                    f"⚠️ <b>Текст не поместится в 30 секунд.</b>\n\n"
                    f"Сейчас: <b>{len(clean_text)} симв.</b> (~{est_sec} сек речи)\n"
                    f"Максимум: <b>{MAX_TOTAL_CHARS} симв.</b> (~28–30 сек)\n\n"
                    f"Пришлите укороченный вариант вручную или нажмите кнопку ниже, чтобы ИИ сжал текст с сохранением концовки:"
                ),
                "parse_mode": "HTML",
                "reply_markup": kb,
            })
            return

        book = BookText.objects.create(
            author="Custom Author",
            book_title=f"Отрывок #{BookText.objects.count() + 1}",
            text_en=clean_text,
        )
        user.selected_text = book
        user.state = "IDLE"
        user.save(update_fields=["selected_text", "state", "updated_at"])
        send_main_menu(user, f"✅ Текст принят ({len(clean_text)} симв. из {MAX_TOTAL_CHARS})!")
        return

    send_main_menu(user)


def handle_callback(cb_id: str, chat_id: int, from_user: dict, data: str):
    tg_post("answerCallbackQuery", {"callback_query_id": cb_id})
    user = get_user(from_user, chat_id)

    match data.split(":"):
        case ["menu", "main"]:
            user.state = "IDLE"
            user.save(update_fields=["state", "updated_at"])
            send_main_menu(user)

        case ["photo", "upload"]:
            user.state = "WAIT_PHOTO"
            user.save(update_fields=["state", "updated_at"])
            tg_post("sendMessage", {"chat_id": chat_id, "text": "📸 Отправьте портретное фото героини в этот чат:"})

        case ["photo", "stylize"]:
            if not user.selected_photo:
                tg_post("sendMessage", {"chat_id": chat_id, "text": "⚠️ Сначала выберите или загрузите фото!"})
                return
            src_photo = user.selected_photo
            tg_post("sendMessage", {"chat_id": chat_id, "text": "🎨 Генерирую 3D-арт персонажа (~15–20 сек)..."})
            try:
                png_bytes = stylize_photo_to_3d(src_photo.image.path)
                styled_hero = HeroPhoto(title=f"{src_photo.title} (Art)")
                styled_hero.image.save(f"hero_art_{src_photo.id}.jpg", ContentFile(png_bytes), save=True)

                user.selected_photo = styled_hero
                user.save(update_fields=["selected_photo", "updated_at"])
                tg_send_photo(
                    chat_id,
                    styled_hero.image.path,
                    "✨ <b>Арт-персонаж готов и выбран!</b>\nТеперь можно запускать генерацию видео.",
                    reply_markup={"inline_keyboard": [[{"text": "🚀 В главное меню", "callback_data": "menu:main"}]]},
                )
            except Exception as e:
                tg_post("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка стилизации:\n{e}"})


        case ["menu", "text"]:
            _send_text_list(chat_id)

        case ["text", "shorten", tid]:
            src_book = BookText.objects.filter(id=int(tid)).first()
            if not src_book:
                return
            tg_post("sendMessage", {"chat_id": chat_id, "text": "✨ Сокращаю текст до 30 секунд с сохранением смысла и призыва..."})
            try:
                short_text = compress_text_via_llm(src_book.text_en, max_chars=MAX_TOTAL_CHARS - 15)
                src_book.text_en = short_text
                src_book.book_title = src_book.book_title.replace("Длинный отрывок", "Отрывок")
                src_book.save(update_fields=["text_en", "book_title"])

                user.selected_text = src_book
                user.state = "IDLE"
                user.save(update_fields=["selected_text", "state", "updated_at"])
                send_main_menu(
                    user,
                    f"✅ <b>Готово ({len(short_text)} симв.)! Проверьте итоговый текст:</b>\n\n<i>«{short_text}»</i>"
                )
            except Exception as e:
                tg_post("sendMessage", {"chat_id": chat_id, "text": f"❌ Ошибка сокращения через ИИ:\n{e}"})

        case ["text", "pick", tid]:
            if book := BookText.objects.filter(id=int(tid)).first():
                user.selected_text = book
                user.state = "IDLE"
                user.save(update_fields=["selected_text", "state", "updated_at"])
                send_main_menu(user, f"✅ Выбран текст: <b>{book.author} — {book.book_title}</b>")

        case ["audio", "del", aid]:
            if seg := BookAudioSegment.objects.filter(id=int(aid)).first():
                fname = os.path.basename(seg.audio_file.name) if seg.audio_file else f"audio_{seg.index}.mp3"
                seg.delete()  # метод delete() модели сам удалит MP3 с диска
                tg_post("sendMessage", {"chat_id": chat_id, "text": f"🗑 Озвучка удалена: <b>{fname}</b>", "parse_mode": "HTML"})
            _send_text_list(chat_id)


        case ["text", "random"]:
            _propose_random_text(user)

        case ["text", "upload"]:
            user.state = "WAIT_TEXT"
            user.save(update_fields=["state", "updated_at"])
            tg_post("sendMessage", {"chat_id": chat_id, "text": "✍️ Отправьте свой текст на английском языке:"})

        case ["menu", "confirm"]:
            if not user.can_generate_video():
                tg_post("sendMessage", {
                    "chat_id": chat_id,
                    "text": (
                        f"⛔ Вы использовали все <b>{user.FREE_GENERATIONS_LIMIT} бесплатные генерации</b>.\n"
                        f"Для продолжения оформите подписку."
                    ),
                    "parse_mode": "HTML",
                })
                return


            if not user.selected_photo or not user.selected_text:
                tg_post("sendMessage", {"chat_id": chat_id, "text": "⚠️ Сначала выберите и фото, и текст!"})
                return
            p, t = user.selected_photo, user.selected_text
            if len(t.text_en.strip()) > MAX_TOTAL_CHARS:
                kb = {"inline_keyboard": [
                    [{"text": "✨ Сократить через ИИ до 30 сек", "callback_data": f"text:shorten:{t.id}"}],
                    [{"text": "📝 Выбрать другой текст", "callback_data": "menu:text"}],
                ]}
                tg_post("sendMessage", {
                    "chat_id": chat_id,
                    "text": (
                        f"⚠️ <b>Выбранный текст слишком длинный</b> ({len(t.text_en.strip())} симв. при максимуме {MAX_TOTAL_CHARS}).\n"
                        f"Сократите его перед запуском, чтобы концовка не обрезалась:"
                    ),
                    "parse_mode": "HTML",
                    "reply_markup": kb,
                })
                return

            actual_text = " ".join(_split_text_chunks(t.text_en))
            warn_note = (
                f"\n\n⚠️ <i>Исходный текст ({len(t.text_en)} симв.) сокращён до 30 сек с сохранением призыва.</i>"
                if len(t.text_en.strip()) > MAX_TOTAL_CHARS else ""
            )
            caption = (
                f"📋 <b>ПРОВЕРКА ПЕРЕД ГЕНЕРАЦИЕЙ</b>\n\n"
                f"🖼 <b>Героиня:</b> {p.title}\n"
                f"📖 <b>Книга:</b> {t.author} — {t.book_title}\n\n"
                f"<i>«{actual_text}»</i>{warn_note}"
            )

            kb = {"inline_keyboard": [
                [{"text": "✅ Создать", "callback_data": "run:generate"}],
                [{"text": "⬅️ Назад", "callback_data": "menu:main"}],
            ]}
            tg_send_photo(chat_id, p.image.path, caption, reply_markup=kb)

        case ["run", "generate"]:

            if not user.can_generate_video():
                tg_post("sendMessage", {
                    "chat_id": chat_id,
                    "text": (
                        f"⛔ Вы использовали все <b>{user.FREE_GENERATIONS_LIMIT} бесплатные генерации</b>.\n"
                        f"Для продолжения оформите подписку."
                    ),
                    "parse_mode": "HTML",
                })
                return

            if not user.selected_photo or not user.selected_text:
                tg_post("sendMessage", {"chat_id": chat_id, "text": "⚠️ Сначала выберите и фото, и текст!"})
                return

            if user.selected_photo and user.selected_text:
                tg_post("sendMessage", {"chat_id": chat_id, "text": "⚙️ Запущен конвейер сборки ролика (~30–60 сек)..."})
                _run_render(user.id, user.selected_photo.id, user.selected_text.id)

        case ["video", "list"]:
            videos = GeneratedVideo.objects.filter(user=user).order_by("-id")[:10]
            if not videos:
                tg_post("sendMessage", {"chat_id": chat_id, "text": "У вас пока нет сгенерированных видео."})
                return
            icon_map = {"DONE": "✅", "PROCESSING": "⏳", "ERROR": "❌"}
            btns = [
                [{
                    "text": f"{icon_map.get(v.status, '🎬')} {v.book.book_title[:20] if v.book else 'Видео'} ({v.created_at:%d.%m %H:%M})",
                    "callback_data": f"video:show:{v.id}"
                }]
                for v in videos
            ]
            btns.append([{"text": "⬅️ Назад", "callback_data": "menu:main"}])
            tg_post("sendMessage", {"chat_id": chat_id, "text": "🎞 Ваши задачи и видео:", "reply_markup": {"inline_keyboard": btns}})

        case ["video", "show", vid]:
            if v := GeneratedVideo.objects.filter(id=int(vid), user=user).first():
                if v.tg_file_id:
                    caption = (
                        f"🎬 <b>Архивный ролик</b> ({v.created_at:%d.%m.%Y %H:%M})\n"
                        f"📖 {v.book.author} — <i>{v.book.book_title}</i>\n"
                        f"🔗 {v.book.amazon_url}"
                    ) if v.book else "🎬 <b>Архивный ролик</b>"
                    tg_post("sendVideo", {"chat_id": chat_id, "video": v.tg_file_id, "caption": caption, "parse_mode": "HTML"})
                else:
                    err_preview = (v.error_message[:700] + "...") if len(v.error_message) > 700 else (v.error_message or "Подробности не записаны")
                    tg_post("sendMessage", {
                        "chat_id": chat_id,
                        "text": f"📌 <b>Статус:</b> {v.get_status_display()}\n\n<pre>{err_preview}</pre>",
                        "parse_mode": "HTML",
                    })