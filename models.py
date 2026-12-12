import typing

from django.db import models
from django.utils import timezone


class HeroPhoto(models.Model):
    title = models.CharField("Имя героини / название", max_length=100)
    image = models.ImageField("Фото (9:16)", upload_to="reels/heroes/")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.title


class BookText(models.Model):
    author = models.CharField("Автор", max_length=150, default="Classic Author")
    book_title = models.CharField("Произведение", max_length=200, default="Selected Works")
    publisher = models.CharField("Издатель", max_length=150, blank=True)
    amazon_url = models.URLField("Ссылка Amazon", blank=True)
    text_en = models.TextField("Отрывок на английском")
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self.pk:
            old_text = BookText.objects.filter(pk=self.pk).values_list("text_en", flat=True).first()
            if old_text is not None and old_text.strip() != self.text_en.strip():
                for seg in self.audio_segments.all():
                    if seg.audio_file:
                        seg.audio_file.delete(save=False)
                self.audio_segments.all().delete()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.author} — {self.book_title}"

class BookAudioSegment(models.Model):
    book = models.ForeignKey(BookText, verbose_name="Текст", on_delete=models.CASCADE, related_name="audio_segments")
    index = models.PositiveSmallIntegerField("Порядковый номер")
    text_chunk = models.TextField("Озвученный фрагмент")
    audio_file = models.FileField("Файл озвучки (MP3)", upload_to="reels/book_audio/", blank=True)
    audio_tg_file_id = models.CharField("Telegram File ID озвучки", max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("book", "index")
        ordering:typing.ClassVar = ["index"]
        verbose_name = "Аудиосегмент текста"
        verbose_name_plural = "Аудиосегменты текста"

    def delete(self, *args, **kwargs):
        if self.audio_file:
            self.audio_file.delete(save=False)
        super().delete(*args, **kwargs)

    def __str__(self):
        return f"Текст #{self.book_id} — аудио {self.index}"

class TgUser(models.Model):

    FREE_GENERATIONS_LIMIT = 3

    chat_id = models.BigIntegerField("Chat ID", unique=True)
    username = models.CharField("Username (@)", max_length=150, blank=True, null=True)
    first_name = models.CharField("Имя в ТГ", max_length=150, blank=True, null=True)
    state = models.CharField("Текущий шаг", max_length=50, default="IDLE")
    selected_photo = models.ForeignKey(
        HeroPhoto, verbose_name="Последнее фото", null=True, blank=True, on_delete=models.SET_NULL
    )
    selected_text = models.ForeignKey(
        BookText, verbose_name="Последний текст", null=True, blank=True, on_delete=models.SET_NULL
    )
    subscribed_until = models.DateTimeField("Подписка активна до", null=True, blank=True)
    updated_at = models.DateTimeField("Последняя активность", auto_now=True)

    @property
    def has_active_subscription(self) -> bool:
        return bool(self.subscribed_until and self.subscribed_until > timezone.now())

    def get_free_generations_left(self) -> int:
        used = self.videos.exclude(tg_file_id="").count()
        return max(0, self.FREE_GENERATIONS_LIMIT - used)

    def can_generate_video(self) -> bool:
        return self.has_active_subscription or self.get_free_generations_left() > 0

    def get_limit_info(self) -> str:
        if self.has_active_subscription:
            return f"💎 <b>Подписка активна</b> до {self.subscribed_until:%d.%m.%Y}\n"
        left = self.get_free_generations_left()
        return f"🎁 <b>Бесплатных генераций:</b> {left} из {self.FREE_GENERATIONS_LIMIT}\n"

    def __str__(self):
        tag = f"@{self.username}" if self.username else str(self.chat_id)
        return f"{self.first_name or 'User'} ({tag})"

class GeneratedVideo(models.Model):
    STATUS_CHOICES:typing.ClassVar = [
        ("PROCESSING", "В работе"),
        ("DONE", "Готово"),
        ("ERROR", "Ошибка"),
    ]

    user = models.ForeignKey(TgUser, verbose_name="Пользователь", on_delete=models.CASCADE, related_name="videos")
    photo = models.ForeignKey(HeroPhoto, verbose_name="Фото", null=True, blank=True, on_delete=models.SET_NULL)
    book = models.ForeignKey(BookText, verbose_name="Текст", null=True, blank=True, on_delete=models.SET_NULL)
    tg_file_id = models.CharField("Telegram File ID итогового ролика", max_length=255, blank=True)
    status = models.CharField("Статус", max_length=16, choices=STATUS_CHOICES, default="PROCESSING")
    error_message = models.TextField("Текст ошибки", blank=True)
    created_at = models.DateTimeField("Дата создания", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    def __str__(self):
        title = self.book.book_title if self.book else "Ролик"
        return f"{title} [{self.status}] ({self.created_at:%d.%m %H:%M})"



class VideoSegment(models.Model):
    video = models.ForeignKey(GeneratedVideo, verbose_name="Ролик", on_delete=models.CASCADE, related_name="segments")
    audio_segment = models.ForeignKey(
        BookAudioSegment, verbose_name="Аудиосегмент", on_delete=models.CASCADE, related_name="video_segments"
    )
    index = models.PositiveSmallIntegerField("Порядковый номер")
    external_job_id = models.CharField("ID задачи ProxyAPI", max_length=120, blank=True)
    polling_url = models.URLField("URL статуса ProxyAPI", max_length=500, blank=True)
    segment_tg_file_id = models.CharField("Telegram File ID сегмента", max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("video", "index")
        ordering:typing.ClassVar = ["index"]

    def __str__(self):
        return f"Ролик #{self.video_id} — видеосегмент {self.index}"
