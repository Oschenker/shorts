import typing

from django.db import models
from django.utils import timezone


class TgUser(models.Model):
    FREE_GENERATIONS_LIMIT = 3

    chat_id = models.BigIntegerField("Chat ID", unique=True)
    username = models.CharField("Username", max_length=150, blank=True)
    first_name = models.CharField("Имя", max_length=150, blank=True)
    state = models.CharField("Состояние диалога", max_length=64, default="IDLE")
    paid_until = models.DateTimeField("Оплачено до", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def has_active_subscription(self) -> bool:
        return bool(self.paid_until and self.paid_until > timezone.now())

    def get_free_generations_left(self) -> int:
        used = ProjectAsset.objects.filter(project__user=self, asset_type="FINAL_VIDEO").exclude(tg_file_id="").count()
        return max(0, self.FREE_GENERATIONS_LIMIT - used)

    def can_generate_video(self) -> bool:
        return self.has_active_subscription() or self.get_free_generations_left() > 0

    def __str__(self):
        return f"{self.first_name or self.username or self.chat_id}"


class HeroPhoto(models.Model):
    user = models.ForeignKey(TgUser, verbose_name="Владелец", null=True, blank=True, on_delete=models.CASCADE, related_name="photos")
    title = models.CharField("Название", max_length=120, default="Персонаж")
    image = models.ImageField("Изображение", upload_to="reels/heroes/")
    is_stylized = models.BooleanField("Стилизованный арт", default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.title} (#{self.pk})"


class BookText(models.Model):
    author = models.CharField("Автор", max_length=150, default="Classic Author")
    book_title = models.CharField("Произведение", max_length=200, default="Selected Works")
    publisher = models.CharField("Издатель", max_length=150, blank=True)
    amazon_url = models.URLField("Ссылка Amazon", blank=True)
    text_en = models.TextField("Исходный текст на английском")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.author} — {self.book_title}"


class GeneratedVideo(models.Model):

    STEP_CHOICES:typing.ClassVar = [
        ("1_TEXT", "1. Сценарий"),
        ("2_AUDIO", "2. Озвучка"),
        ("3_HERO", "3. Герой"),
        ("4_ART", "4. Стилизация"),
        ("5_VIDEO", "5. Видео"),
    ]
    STATUS_CHOICES:typing.ClassVar = [
        ("DRAFT", "Черновик"),
        ("PROCESSING", "В работе"),
        ("DONE", "Готово"),
        ("ERROR", "Ошибка"),
    ]

    user = models.ForeignKey(TgUser, verbose_name="Пользователь", on_delete=models.CASCADE, related_name="projects")
    title = models.CharField("Название проекта", max_length=200, blank=True)
    book = models.ForeignKey(BookText, verbose_name="Текст", null=True, blank=True, on_delete=models.SET_NULL)
    photo = models.ForeignKey(HeroPhoto, verbose_name="Герой", null=True, blank=True, on_delete=models.SET_NULL)
    current_step = models.CharField("Текущий шаг", max_length=16, choices=STEP_CHOICES, default="1_TEXT")
    status = models.CharField("Статус", max_length=16, choices=STATUS_CHOICES, default="DRAFT")
    error_message = models.TextField("Текст ошибки", blank=True)
    created_at = models.DateTimeField("Дата создания", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    def __str__(self):
        name = self.title or (self.book.book_title if self.book else f"Проект #{self.pk}")
        return f"{name} [{self.current_step}/{self.status}]"


class ProjectAsset(models.Model):
    ASSET_TYPES:typing.ClassVar = [
        ("AUDIO_PART", "Озвучка части"),
        ("VIDEO_PART", "Видео части"),
        ("FINAL_VIDEO", "Финальный ролик"),
    ]

    project = models.ForeignKey(GeneratedVideo, verbose_name="Проект", on_delete=models.CASCADE, related_name="assets")
    asset_type = models.CharField("Тип актива", max_length=20, choices=ASSET_TYPES)
    index = models.PositiveSmallIntegerField("Номер части (1..3 или 0)", default=0)
    text_chunk = models.TextField("Текст сегмента", blank=True)
    direction = models.TextField("Режиссура / эмоция сцены", blank=True, default="")
    duration_sec = models.PositiveSmallIntegerField("Длительность (сек)", default=0)
    local_file = models.FileField("Транзитный файл на диске", upload_to="reels/assets/", blank=True)
    external_job_id = models.CharField("ID задачи ProxyAPI", max_length=120, blank=True)
    polling_url = models.URLField("URL статуса ProxyAPI", max_length=500, blank=True)
    tg_file_id = models.CharField("Telegram File ID", max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("project", "asset_type", "index")
        ordering:typing.ClassVar = ["asset_type", "index"]

    def delete(self, *args, **kwargs):
        if self.local_file:
            self.local_file.delete(save=False)
        super().delete(*args, **kwargs)

    def __str__(self):
        return f"Проект #{self.project_id} — {self.get_asset_type_display()} #{self.index}"
