from typing import Literal, Self

from pydantic import AliasChoices, AwareDatetime, BaseModel, Field, model_validator

from api.app.models.contracts import (
    CHAT_FILE_LIMIT,
    Fields,
    Input,
    Reaction,
    validate_upload,
)


class TelegramChat(BaseModel):
    """TDLib chat metadata. The observer hides non-human peers from consumers."""

    title: str
    peer: int | None
    last_message_date: int | None
    last_read_inbox_message_id: int
    unread_count: int
    is_marked_as_unread: bool


class TelegramMessage(BaseModel):
    """TDLib fields needed for message inspection and history traversal."""

    id: int
    date: int
    sender_id: Fields
    is_outgoing: bool
    content: Fields
    last_read_inbox_message_id: int | None = None


class TelegramFile(BaseModel):
    """TDLib distinguishes confirmed length from a pre-download estimate."""

    id: int = Field(gt=0)
    size: int = Field(ge=0)
    expected_size: int = Field(ge=0)


class TelegramMedia(BaseModel):
    file_name: str = ""
    mime_type: str = ""
    file: TelegramFile = Field(
        validation_alias=AliasChoices(
            "document", "video", "audio", "animation", "voice", "sticker"
        )
    )


class TelegramPhotoSize(BaseModel):
    width: int
    height: int
    photo: TelegramFile


class TelegramPhoto(BaseModel):
    sizes: list[TelegramPhotoSize]


class TelegramLocalFile(BaseModel):
    is_downloading_completed: bool
    downloaded_size: int = Field(ge=0)


class TelegramDownload(TelegramFile):
    local: TelegramLocalFile


class PrivateSenderPeriod(Input):
    """Half-open interval in the caller's time zone."""

    since: AwareDatetime = Field(
        description="Начало периода включительно, с часовым поясом"
    )
    before: AwareDatetime = Field(
        description="Конец периода исключительно, с часовым поясом"
    )

    @model_validator(mode="after")
    def ordered_dates(self) -> Self:
        if self.since >= self.before:
            raise ValueError("Начало периода должно предшествовать его окончанию.")
        return self


class PrivateSender(BaseModel):
    name: str
    last_received_at: AwareDatetime


class PrivateSenders(BaseModel):
    """One entry per person, ordered by most recent permitted incoming message."""

    senders: list[PrivateSender]


class ChatStatus(BaseModel):
    unread_count: int = Field(ge=0)
    is_marked_as_unread: bool
    is_pinned: bool
    archived: bool
    # A null mute duration means the account's defaults apply.
    mute_for: int | None


class MuteChat(Input):
    seconds: int = Field(
        default=2**31 - 1,
        ge=1,
        le=2**31 - 1,
        strict=True,
        description="Срок в секундах, свыше 366 дней означает бессрочное отключение.",
    )


class TelegramText(Input):
    text: str = Field(min_length=1, max_length=4096)


class DraftVersion(Input):
    version: str = Field(
        pattern="^[a-f0-9]{64}$",
        description="Версия из telegram.draft.get или последнего сохранения в этом чате.",
    )


class DraftUpdate(DraftVersion, TelegramText):
    pass


class DraftState(BaseModel):
    exists: bool
    editable: bool
    version: str | None = None
    text: str | None = None


class ReplaceReaction(Reaction):
    old_emoji: str = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def different_reactions(self) -> Self:
        if self.old_emoji == self.emoji:
            raise ValueError("Укажите другую реакцию.")
        return self


class TelegramUpload(Input):
    kind: Literal["document", "photo", "video", "audio", "voice_note"]
    filename: str = Field(
        min_length=1, max_length=255, pattern=r"^[^/\\\x00-\x1f\x7f]+$"
    )
    file_base64: str = Field(
        min_length=4,
        max_length=4 * ((CHAT_FILE_LIMIT + 2) // 3),
        description="Один файл до 1 МиБ в Base64. Для голосового сообщения нужен OGG/Opus, MP3 или M4A.",
    )
    text: str = Field(default="", max_length=1024, description="Подпись")
    duration: int = Field(
        default=0,
        ge=0,
        le=2**31 - 1,
        strict=True,
        description="Длительность медиа в секундах",
    )
    width: int = Field(default=0, ge=0, le=10000, strict=True)
    height: int = Field(default=0, ge=0, le=10000, strict=True)

    @model_validator(mode="after")
    def validate_media(self) -> Self:
        validate_upload(self.filename, self.file_base64)
        if self.kind not in {"video", "audio", "voice_note"} and self.duration:
            raise ValueError("Для этого типа файла не нужна длительность.")
        if self.kind not in {"photo", "video"} and (self.width or self.height):
            raise ValueError("Для этого типа файла не нужны размеры изображения.")
        if bool(self.width) != bool(self.height):
            raise ValueError("Укажите ширину и высоту вместе.")
        if self.kind == "photo" and (
            self.width + self.height > 10000
            or max(self.width, self.height) > 20 * min(self.width, self.height)
        ):
            raise ValueError("Недопустимые размеры фото.")
        return self
