import base64
import binascii
import json
import os
import secrets
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from typing import ClassVar, Self
from uuid import UUID, uuid4

from pydantic import Field, TypeAdapter, ValidationError, field_validator
from sqlalchemy import delete

from api.app.config import now
from api.app.interfaces.sources.base import ChangePage, native_key
from api.app.interfaces.sources.connector import (
    Action,
    BackgroundRuntime,
    Challenge,
    ConnectionMethod,
    UpdateSink,
)
from api.app.interfaces.sources.families import (
    SEARCH,
    SEND_CHAT,
    MessageUpdates,
    MessengerConnector,
    SearchSummary,
    messenger_actions,
)
from api.app.interfaces.sources.telegram_payloads import (
    draft_state,
    media_payload,
    text_draft,
)
from api.app.models.connection import ConnectionFields
from api.app.models.contracts import (
    CommandReceipt,
    Fields,
    Input,
    Reaction,
    Search,
)
from api.app.models.db.generated import Source, TelegramCall
from api.app.models.db.session import provider_sessions
from api.app.models.db.sources import active_source, new_source
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.messages import Attachment, Message
from api.app.models.policies import CommandScope
from api.app.models.telegram import (
    ChatStatus,
    DraftState,
    DraftUpdate,
    DraftVersion,
    MuteChat,
    PrivateSender,
    PrivateSenderPeriod,
    PrivateSenders,
    ReplaceReaction,
    TelegramChat,
    TelegramDownload,
    TelegramMedia,
    TelegramMessage,
    TelegramPhoto,
    TelegramText,
    TelegramUpload,
)
from api.app.services.security import seal, unseal

CHAT_INFO = TypeAdapter(dict[str, TelegramChat])
MESSAGES = TypeAdapter(list[TelegramMessage])
TELEGRAM_FILE_BLOCK = 1024 * 1024
MEDIA_PARTS = {
    "messageDocument": "document",
    "messageVideo": "video",
    "messageAudio": "audio",
    "messageAnimation": "animation",
    "messageVoiceNote": "voice_note",
    "messageVideoNote": "video_note",
    "messageSticker": "sticker",
}

PRIVATE_SENDERS = SearchSummary(
    "telegram.private_senders",
    "Кто писал в личку за период. Имена людей и время последнего входящего без ботов и служебных событий.",
    PrivateSenderPeriod,
    "private_senders",
    PrivateSenders,
)

# TDLib also represents service events such as calls and pins as messages.
PERSONAL_CONTENT = frozenset(
    {
        "messageText",
        "messageAnimation",
        "messageAudio",
        "messageDocument",
        "messagePhoto",
        "messageSticker",
        "messageVideo",
        "messageVideoNote",
        "messageVoiceNote",
        "messageLocation",
        "messageVenue",
        "messageContact",
        "messageAnimatedEmoji",
        "messageDice",
        "messageGame",
        "messagePoll",
        "messageStory",
        "messagePaidMedia",
        "messageChecklist",
    }
)


def chat_command(
    name: str, label: str, method: str, arguments: type[Input] = Input
) -> Action:
    return Action(
        "telegram." + name,
        label,
        arguments,
        method,
        "actions_submit",
        "location",
        CommandReceipt,
    )


def message_command(
    name: str, label: str, method: str, arguments: type[Input] = Input
) -> Action:
    return Action(
        "telegram.message." + name,
        label,
        arguments,
        method,
        "actions_submit",
        "message",
        CommandReceipt,
    )


REMOVE_REACTION = Action(
    "telegram.reaction.remove",
    "Снять реакцию",
    Reaction,
    "remove_reaction",
    "actions_submit",
    "message",
    CommandReceipt,
    grant_field="reactions",
)
REPLACE_REACTION = Action(
    "telegram.reaction.replace",
    "Заменить реакцию",
    ReplaceReaction,
    "replace_reaction",
    "actions_submit",
    "message",
    CommandReceipt,
    grant_field="reactions",
)
GET_DRAFT = Action(
    "telegram.draft.get",
    "Получить черновик чата",
    Input,
    "get_draft",
    "actions_read",
    "location",
    DraftState,
)
CREATE_DRAFT = chat_command(
    "draft.create",
    "Создать текстовый черновик, если его нет",
    "create_draft",
    TelegramText,
)
UPDATE_DRAFT = chat_command(
    "draft.update", "Изменить текст черновика", "update_draft", DraftUpdate
)
SEND_DRAFT = chat_command(
    "draft.send", "Отправить версию черновика в этот чат", "send_draft", DraftVersion
)
CLEAR_DRAFT = chat_command(
    "draft.clear", "Очистить версию черновика", "clear_draft", DraftVersion
)
TELEGRAM_ACTIONS = (
    PRIVATE_SENDERS,
    REMOVE_REACTION,
    REPLACE_REACTION,
    GET_DRAFT,
    CREATE_DRAFT,
    UPDATE_DRAFT,
    SEND_DRAFT,
    CLEAR_DRAFT,
    chat_command("chat.pin", "Закрепить чат", "pin_chat"),
    chat_command("chat.unpin", "Открепить чат", "unpin_chat"),
    chat_command("chat.archive", "Переместить чат в архив", "archive_chat"),
    chat_command("chat.unarchive", "Вернуть чат из архива", "unarchive_chat"),
    chat_command("chat.mute", "Отключить уведомления чата", "mute_chat", MuteChat),
    chat_command("chat.unmute", "Включить уведомления чата", "unmute_chat"),
    chat_command(
        "media.send",
        "Отправить документ, фото, видео, аудио или голосовое сообщение",
        "send_media",
        TelegramUpload,
    ),
    message_command(
        "edit", "Изменить текст или подпись сообщения", "edit_message", TelegramText
    ),
    message_command("delete", "Удалить сообщение только у себя", "delete_message"),
    message_command(
        "delete_for_all", "Удалить сообщение у всех участников", "delete_for_all"
    ),
    message_command("pin", "Закрепить сообщение в чате без уведомления", "pin_message"),
    message_command("unpin", "Открепить сообщение в чате", "unpin_message"),
)


@dataclass(frozen=True)
class TelegramApplication:
    """Application credentials used to open one source's TDLib session."""

    api_id: int
    api_hash: str = field(repr=False)
    MAX_API_ID: ClassVar[int] = 2**31 - 1

    @classmethod
    def from_environment(cls) -> Self | None:
        return cls.parse(os.getenv("TELEGRAM_API_ID"), os.getenv("TELEGRAM_API_HASH"))

    @classmethod
    def for_source(cls, credentials: Mapping[str, object]) -> Self | None:
        if "api_id" in credentials or "api_hash" in credentials:
            return cls.parse(credentials.get("api_id"), credentials.get("api_hash"))
        return cls.from_environment()

    @classmethod
    def parse(cls, api_id: object, api_hash: object) -> Self | None:
        if not isinstance(api_id, str) or not isinstance(api_hash, str):
            return None
        api_id, api_hash = api_id.strip(), api_hash.strip()
        if (
            not api_id.isascii()
            or not api_id.isdecimal()
            or len(api_id) > 10
            or not api_hash
        ):
            return None
        identifier = int(api_id)
        return cls(identifier, api_hash) if 0 < identifier <= cls.MAX_API_ID else None


class PhoneFields(ConnectionFields):
    phone: str = Field(
        title="Номер телефона с кодом страны",
        pattern=r"^\+[1-9][0-9]{6,14}$",
        json_schema_extra={"format": "tel"},
    )


class TelegramForm(PhoneFields):
    api_id: str = Field(
        title="API ID", pattern=r"^[0-9]{1,10}$", json_schema_extra={"format": "number"}
    )
    api_hash: str = Field(
        title="API Hash", min_length=1, json_schema_extra={"format": "password"}
    )

    @classmethod
    def for_installation(cls) -> type[ConnectionFields]:
        return PhoneFields if TelegramApplication.from_environment() else cls

    @field_validator("api_id")
    @classmethod
    def valid_id(cls, identifier: str) -> str:
        if not 0 < int(identifier) <= TelegramApplication.MAX_API_ID:
            raise ValueError("API ID должен быть положительным 32-битным числом.")
        return identifier


def request(channel: Source, method: str, arguments: Fields) -> Fields:
    identifier = uuid4()
    with provider_sessions.begin() as db:
        db.add(
            TelegramCall(
                id=identifier,
                channel_id=channel.id,
                state="pending",
                pending_message="",
                response="",
                request=seal({"@type": method, **arguments}),
                expires=now() + timedelta(seconds=30),
            )
        )
    for _ in range(120):
        with provider_sessions.begin() as db:
            encrypted = db.scalar(
                delete(TelegramCall)
                .where(TelegramCall.id == identifier, TelegramCall.state == "done")
                .returning(TelegramCall.response)
            )
        if encrypted:
            response = unseal(encrypted)
            if response.get("@type") == "error":
                code = response.get("code")
                if code == 409 and response.get("message") == "DRAFT_CHANGED":
                    raise ProviderRejected(
                        "Черновик изменён. Запросите актуальную версию.", 409
                    )
                if method in {"searchPublicChat", "createPrivateChat", "getChat"}:
                    if code == 429:
                        raise ProviderRejected(
                            "Telegram временно ограничил поиск адресата.", 429
                        )
                    if code in {400, 403, 404}:
                        raise Unavailable()
                if method == "getMessage" and code == 404:
                    raise Unavailable()
                if method in {
                    entry[0] for entry in TelegramConnector.challenges.values()
                }:
                    if code == 429:
                        raise ProviderRejected(
                            "Telegram временно ограничил попытки входа. Повторите позже.",
                            429,
                        )
                    if code == 400:
                        raise ProviderRejected(
                            "Telegram отклонил ответ. Проверьте введённые данные.", 400
                        )
                raise ProviderRejected(
                    f"Telegram отклонил {method} для источника {channel.id}.", 502
                )
            return response
        time.sleep(0.25)
    raise HubError(
        f"Telegram не подтвердил {method} до истечения времени ожидания.", 504
    )


class TelegramConnector(MessageUpdates, MessengerConnector):
    id = "telegram"
    label = "Telegram"
    methods = (ConnectionMethod("phone", "Подключить Telegram", TelegramForm),)
    actions = (
        *MessengerConnector.actions,
        *messenger_actions(id, ChatStatus),
        *TELEGRAM_ACTIONS,
    )
    chat_lists = ("chatListMain", "chatListArchive")
    challenges: ClassVar[dict[str, tuple[str, str, str]]] = {
        "WaitCode": ("checkAuthenticationCode", "code", "Код подтверждения Telegram"),
        "WaitPassword": (
            "checkAuthenticationPassword",
            "password",
            "Пароль двухэтапной аутентификации",
        ),
        "WaitEmailAddress": (
            "setAuthenticationEmailAddress",
            "email_address",
            "Адрес электронной почты",
        ),
        "WaitEmailCode": ("checkAuthenticationEmailCode", "code", "Код из письма"),
    }
    login_errors: ClassVar[dict[str, str]] = {
        "parameters_failed": "Не удалось открыть сеанс TDLib. Проверьте реквизиты приложения и хранилище сеансов.",
        "application_rejected": "Telegram отклонил реквизиты приложения. Проверьте API ID и API Hash и начните подключение заново.",
        "phone_failed": "Telegram отклонил вход по этому номеру. Проверьте номер и начните подключение заново.",
        "login_rate_limited": "Telegram временно ограничил попытки входа. Начните подключение позже.",
        "identity_failed": "Не удалось подтвердить идентификатор аккаунта Telegram.",
        "account_changed": "Telegram вернул другой аккаунт. Подключите его отдельным источником.",
        "session_closed": "Сеанс Telegram завершён. Подключите аккаунт заново.",
        "WaitRegistration": "Для этого номера требуется регистрация в Telegram.",
        "WaitPremiumPurchase": "Telegram требует покупки подписки для входа по этому номеру.",
        "WaitOtherDeviceConfirmation": "Telegram запросил подтверждение на другом устройстве. Этот способ входа пока не поддерживается.",
    }

    @classmethod
    def configured(cls, method: str) -> bool:
        return method == "phone"

    @classmethod
    def open_connection(
        cls, owner: int, method: str, fields: Mapping[str, str]
    ) -> Source:
        phone = fields["phone"]
        application = TelegramApplication.for_source(fields)
        if application is None:
            raise HubError("Для подключения Telegram нужны API ID и API Hash.")
        credentials = seal(
            {
                "phone": phone,
                "api_id": str(application.api_id),
                "api_hash": application.api_hash,
                "database_key": base64.b64encode(secrets.token_bytes(32)).decode(),
            }
        )
        return new_source(owner, cls.id, phone, credentials, status="connecting")

    def challenge(self, answer: str | None = None) -> Challenge:
        status = self.channel.status
        if status in self.login_errors and answer is None:
            return Challenge(status, error=self.login_errors[status])
        if status not in self.challenges:
            return super().challenge(answer)
        method, field, prompt = self.challenges[status]
        if answer is not None:
            if not answer:
                raise HubError(f"{self.label}: введите значение поля «{prompt}».")
            request(
                self.channel,
                method,
                {
                    field: {"@type": "emailAddressAuthenticationCode", "code": answer}
                    if status == "WaitEmailCode"
                    else answer
                },
            )
            with provider_sessions() as db:
                self.channel = active_source(db, self.channel.id)
            return self.challenge()
        return Challenge(status, prompt, status != "WaitEmailAddress")

    def disconnect(self) -> str:
        with provider_sessions.begin() as db:
            db.execute(
                delete(TelegramCall).where(TelegramCall.channel_id == self.channel.id)
            )
        return "Статус сеанса можно проверить в Telegram → Устройства."

    @classmethod
    def background_runtime(cls, receive: UpdateSink) -> BackgroundRuntime:
        from observer.telegram import TelegramSessions

        return TelegramSessions(receive)

    @cached_property
    def approved_chats(self) -> frozenset[str]:
        prefix = f"{self.channel.identity}/"
        return frozenset(
            pair.removeprefix(prefix)
            for pair in os.getenv("TELEGRAM_APPROVED_CHATS", "").split(",")
            if pair.startswith(prefix)
        )

    @cached_property
    def all_chats_allowed(self) -> bool:
        """Scope automatic inclusion of new chats to a source and consumer pair."""
        prefix = f"{self.channel.id}/"
        consumers: set[UUID] = set()
        for pair in os.getenv("TELEGRAM_ALL_CHATS", "").split(","):
            pair = pair.strip()
            if not pair.startswith(prefix):
                continue
            try:
                consumers.add(UUID(pair.removeprefix(prefix)))
            except ValueError as exc:
                raise HubError(
                    f"TELEGRAM_ALL_CHATS: неверный UUID потребителя для источника {self.channel.id}.",
                    500,
                ) from exc
        # The owner and observer need the union of eligible chats. Consumer
        # actions and event delivery always use their own policy.
        if self.policy is None:
            return bool(consumers)
        return self.policy.consumer_id in consumers

    def allows_location(self, location: str) -> bool:
        return self.channel.status == "ready" and (
            self.all_chats_allowed or location in self.approved_chats
        )

    @property
    def initial_chat_limit(self) -> int:
        return max(100, len(self.approved_chats) + 1)

    @cached_property
    def chats(self) -> dict[str, TelegramChat]:
        """Share one snapshot of both chat lists within a consumer operation."""
        chats: dict[str, TelegramChat] = {}
        for chat_list in self.chat_lists:
            limit = self.initial_chat_limit
            while True:
                page = request(
                    self.channel,
                    "getChats",
                    {"chat_list": {"@type": chat_list}, "limit": limit},
                )
                try:
                    batch = CHAT_INFO.validate_python(
                        page.get("chat_info"), strict=True
                    )
                except ValidationError as exc:
                    raise HubError(
                        f"Telegram: некорректный список {chat_list} для источника {self.channel.id}.",
                        502,
                    ) from exc
                if len(batch) < limit:
                    break
                limit *= 2
            chats.update(batch)
        return chats

    def _chat(self, location: str) -> Fields:
        if not self.allows_location(location):
            raise Unavailable()
        chat = request(self.channel, "getChat", {"chat_id": int(location)})
        if chat.get("@type") != "chat" or chat.get("id") != int(location):
            raise Unavailable()
        return chat

    def locations(self) -> dict[str, str]:
        return {
            key: f"Избранное · Saved Messages · {chat.title}"
            if key == self.channel.identity
            else chat.title
            for key, chat in self.chats.items()
            if self.allows_location(key)
        }

    def owner_locations(self) -> dict[str, str]:
        return {key: chat.title for key, chat in self.chats.items()}

    def location_kind(self, native: str) -> str | None:
        if native == self.channel.identity:
            return "saved"
        chat = self.chats.get(native)
        return (
            "private"
            if chat
            and chat.peer is not None
            and str(chat.peer) != self.channel.identity
            else None
        )

    def private_senders(
        self, locations: set[str], period: PrivateSenderPeriod
    ) -> PrivateSenders:
        """Return the last authorized incoming message time per private dialog."""
        if self.policy is None:
            raise Unavailable()
        since = period.since.timestamp()
        before = period.before.timestamp()
        senders: list[PrivateSender] = []
        for location, chat in self.chats.items():
            if (
                location not in locations
                or chat.peer is None
                or str(chat.peer) == self.channel.identity
            ):
                continue
            if chat.last_message_date is not None and chat.last_message_date < since:
                continue
            for msg in self.incoming_messages(location, chat.peer, since, before):
                incoming = self.message(location, msg, self.policy.needs_text)
                try:
                    self.policy.authorize(
                        SEARCH.id, CommandScope(location=location), incoming
                    )
                except Unavailable:
                    continue
                senders.append(
                    PrivateSender(
                        name=chat.title,
                        last_received_at=datetime.fromtimestamp(
                            incoming.timestamp, period.since.tzinfo
                        ),
                    )
                )
                break
        senders.sort(key=lambda sender: sender.last_received_at, reverse=True)
        return PrivateSenders(senders=senders)

    def incoming_messages(
        self, location: str, peer: int, since: float, before: float
    ) -> Iterator[TelegramMessage]:
        """Read newest first so the caller can stop at the first visible message."""
        cursor = 0
        while True:
            messages = self.history_page(location, cursor)
            if not messages:
                return
            for msg in messages:
                if msg.date < since:
                    return
                if msg.date >= before or msg.is_outgoing:
                    continue
                if msg.sender_id.get("user_id") != peer:
                    continue
                if msg.content["@type"] in PERSONAL_CONTENT:
                    yield msg
            cursor = messages[-1].id

    def history_page(self, location: str, cursor: int) -> list[TelegramMessage]:
        if not self.allows_location(location):
            raise Unavailable()
        page = request(
            self.channel,
            "getChatHistory",
            {
                "chat_id": int(location),
                "from_message_id": cursor,
                "offset": 0,
                "limit": 50,
                "only_local": False,
            },
        )
        # TDLib can repeat the message at the page boundary.
        messages = MESSAGES.validate_python(page["messages"], strict=True)
        return [msg for msg in messages if msg.id != cursor]

    def search(
        self, location: str, cursor: str, filters: Search, senders: list[str]
    ) -> tuple[list[Message], str]:
        if filters.flagged is not None:
            raise HubError("Telegram не поддерживает почтовый флаг.")
        if filters.query:
            if not self.allows_location(location):
                raise Unavailable()
            page = request(
                self.channel,
                "searchChatMessages",
                {
                    "chat_id": int(location),
                    "query": filters.query,
                    "from_message_id": int(cursor or 0),
                    "offset": 0,
                    "limit": 50,
                },
            )
            messages = MESSAGES.validate_python(page["messages"], strict=True)
            following = page.get("next_from_message_id", 0)
        else:
            messages = self.history_page(location, int(cursor or 0))
            following = messages[-1].id if messages else 0
        if messages and filters.start and messages[-1].date < filters.start.timestamp():
            following = 0
        matches = [self.message(location, msg, True) for msg in messages]
        if filters.unread and messages:
            boundary = messages[-1].last_read_inbox_message_id
            if boundary is not None and messages[-1].id <= boundary:
                following = 0
        if senders:
            allowed = set(senders)
            matches = [message for message in matches if message.sender in allowed]
        return matches, str(following) if following else ""

    def get(self, native: str, body: bool = False) -> Message:
        chat, identifier = json.loads(native)
        if not self.allows_location(chat):
            raise Unavailable()
        msg = request(
            self.channel, "getMessage", {"chat_id": int(chat), "message_id": identifier}
        )
        return self.message(
            chat,
            TelegramMessage.model_validate(msg, strict=True),
            body,
        )

    @staticmethod
    def attachments(content: Fields) -> tuple[Attachment, ...]:
        """Select the original media file, or the largest available photo."""
        kind = str(content["@type"])
        try:
            if kind == "messagePhoto":
                photo = TelegramPhoto.model_validate(content.get("photo"), strict=True)
                if not photo.sizes:
                    return ()
                file = max(photo.sizes, key=lambda size: size.width * size.height).photo
                part, filename, mime = "photo", "photo.jpg", "image/jpeg"
            else:
                part = MEDIA_PARTS.get(kind)
                if part is None:
                    return ()
                media = TelegramMedia.model_validate(content.get(part), strict=True)
                file = media.file
                filename, mime = media.file_name, media.mime_type
                if part == "voice_note":
                    filename, mime = "voice.ogg", mime or "audio/ogg"
                elif part == "video_note":
                    filename, mime = "video_note.mp4", "video/mp4"
        except ValidationError as exc:
            raise HubError(
                f"Telegram вернул некорректное вложение {kind}.", 502
            ) from exc
        return (
            Attachment(
                part,
                filename or part,
                file.size or file.expected_size,
                mime or "application/octet-stream",
                source_key=str(file.id),
            ),
        )

    @staticmethod
    def message(chat: str, msg: TelegramMessage, body: bool) -> Message:
        native = native_key(chat, msg.id)
        boundary = msg.last_read_inbox_message_id
        sender = msg.sender_id
        content = msg.content
        formatted = content.get("text", content.get("caption"))
        text = formatted.get("text") if isinstance(formatted, dict) else None
        return Message(
            native,
            frozenset({chat}),
            str(sender.get("user_id", sender.get("chat_id", ""))),
            "",
            text if body and isinstance(text, str) else "",
            timestamp=msg.date,
            outgoing=msg.is_outgoing,
            unread=msg.id > boundary
            if boundary is not None and not msg.is_outgoing
            else None,
            kind=str(content["@type"]),
            has_attachments=content["@type"] in MEDIA_PARTS
            or content["@type"] == "messagePhoto",
            attachments=TelegramConnector.attachments(content) if body else (),
            inspection_text=(text,)
            if body and isinstance(text, str)
            else (
                ()
                if body and content["@type"] in {"messageSticker", "messageVideoNote"}
                else None
            ),
        )

    def attachment_chunks(
        self, attachment: Attachment, offset: int, limit: int | None
    ) -> Iterator[bytes]:
        if attachment.source_key is None:
            raise Unavailable()
        downloaded = request(
            self.channel,
            "downloadFile",
            {
                "file_id": int(attachment.source_key),
                "priority": 16,
                "offset": 0,
                "limit": 0,
                "synchronous": True,
            },
        )
        try:
            file = TelegramDownload.model_validate(downloaded, strict=True)
        except ValidationError as exc:
            raise HubError(
                "Telegram вернул некорректный ответ downloadFile.", 502
            ) from exc
        if not file.local.is_downloading_completed:
            raise HubError("Telegram ещё загружает вложение.", 503)
        size = file.size or file.local.downloaded_size
        end = min(size, offset + limit) if limit is not None else size
        while offset < end:
            length = min(TELEGRAM_FILE_BLOCK, end - offset)
            response = request(
                self.channel,
                "readFilePart",
                {"file_id": file.id, "offset": offset, "count": length},
            )
            encoded = response.get("data")
            if not isinstance(encoded, str):
                raise HubError("Telegram не вернул блок вложения.", 502)
            try:
                chunk = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HubError("Повреждён блок вложения Telegram.", 502) from exc
            if len(chunk) != length:
                raise HubError(
                    f"Telegram вернул {len(chunk)} из {length} байт со смещения {offset}.",
                    502,
                )
            yield chunk
            offset += length

    def command_scope(self, action: Action, arguments: Fields) -> CommandScope:
        scope = super().command_scope(action, arguments)
        if action == SEND_DRAFT:
            if self.policy is None:
                raise Unavailable()
            self.policy.authorize(SEND_CHAT.id, scope)
        # A chat-scoped command must not consume an unseen, excluded draft.
        if action in (CREATE_DRAFT, UPDATE_DRAFT, SEND_DRAFT, CLEAR_DRAFT) and (
            self.policy is None or self.policy.needs_text
        ):
            raise Unavailable()
        return scope

    def message_scope(
        self, action: Action, message: Message, arguments: Fields
    ) -> CommandScope:
        scope = super().message_scope(action, message, arguments)
        if action == REPLACE_REACTION:
            if self.policy is None:
                raise Unavailable()
            rules = self.policy.authorize(action.id, scope, message)
            if not any(
                not rule.reactions or arguments["old_emoji"] in rule.reactions
                for rule in rules
            ):
                raise Unavailable()
        return scope

    @staticmethod
    def _target(location: str, message: Message) -> Fields:
        return {"chat_id": int(location), "message_id": json.loads(message.native)[1]}

    def _require_property(self, target: Fields, name: str) -> None:
        properties = request(self.channel, "getMessageProperties", target)
        if properties.get(name) is not True:
            raise ProviderRejected(
                "Действие недоступно для этого сообщения Telegram.", 403
            )

    def _send(self, location: str, method: str, payload: Fields) -> Fields:
        confirmation = request(self.channel, method, payload)
        message_id = confirmation.get("message_id")
        if type(message_id) is not int or not message_id:
            raise HubError(
                "Telegram не подтвердил идентификатор отправленного сообщения.", 502
            )
        return {"message_native": native_key(location, message_id)}

    def forward(self, location: str, message: Message, arguments: Fields) -> Fields:
        target = str(arguments["destination_chat_ref"])
        if not self.allows_location(target):
            raise Unavailable()
        self._require_property(self._target(location, message), "can_be_forwarded")
        return self._send(
            target,
            "forwardMessages",
            {
                "chat_id": int(target),
                "from_chat_id": int(location),
                "message_ids": [json.loads(message.native)[1]],
                "send_copy": False,
            },
        )

    def read_until(self, location: str, message: Message, arguments: Fields) -> None:
        request(
            self.channel,
            "viewMessages",
            {
                "chat_id": int(location),
                "message_ids": [json.loads(message.native)[1]],
                "force_read": True,
                "source": {"@type": "messageSourceChatHistory"},
            },
        )

    def edit_message(self, location: str, message: Message, arguments: Fields) -> None:
        target = self._target(location, message)
        self._require_property(target, "can_be_edited")
        text = {"@type": "formattedText", "text": arguments["text"]}
        if message.kind == "messageText":
            request(
                self.channel,
                "editMessageText",
                {
                    **target,
                    "input_message_content": {
                        "@type": "inputMessageText",
                        "text": text,
                    },
                },
            )
            return
        if (
            message.kind
            not in {
                "messagePhoto",
                "messageVideo",
                "messageAnimation",
                "messageDocument",
                "messageAudio",
                "messageVoiceNote",
            }
            or len(str(arguments["text"])) > 1024
        ):
            raise ProviderRejected("Для подписи медиа допустимо до 1024 символов.", 400)
        request(self.channel, "editMessageCaption", {**target, "caption": text})

    def _delete(self, location: str, message: Message, *, revoke: bool) -> None:
        target = self._target(location, message)
        # TDLib always revokes in supergroups, channels and secret chats.
        if not revoke and self._chat(location)["type"]["@type"] not in (
            "chatTypePrivate",
            "chatTypeBasicGroup",
        ):
            raise ProviderRejected(
                "В этом чате удаление только у себя невозможно.", 403
            )
        prop = (
            "can_be_deleted_for_all_users" if revoke else "can_be_deleted_only_for_self"
        )
        self._require_property(target, prop)
        request(
            self.channel,
            "deleteMessages",
            {
                "chat_id": target["chat_id"],
                "message_ids": [target["message_id"]],
                "revoke": revoke,
            },
        )

    def delete_message(
        self, location: str, message: Message, arguments: Fields
    ) -> None:
        self._delete(location, message, revoke=False)

    def delete_for_all(
        self, location: str, message: Message, arguments: Fields
    ) -> None:
        self._delete(location, message, revoke=True)

    def pin_message(self, location: str, message: Message, arguments: Fields) -> None:
        target = self._target(location, message)
        self._require_property(target, "can_be_pinned")
        request(
            self.channel, "pinChatMessage", {**target, "disable_notification": True}
        )

    def unpin_message(self, location: str, message: Message, arguments: Fields) -> None:
        request(self.channel, "unpinChatMessage", self._target(location, message))

    def _reaction(
        self, method: str, location: str, message: Message, emoji: str
    ) -> None:
        request(
            self.channel,
            method,
            {
                **self._target(location, message),
                "reaction_type": {"@type": "reactionTypeEmoji", "emoji": emoji},
            },
        )

    def react(self, location: str, message: Message, arguments: Fields) -> None:
        self._reaction("addMessageReaction", location, message, str(arguments["emoji"]))

    def remove_reaction(
        self, location: str, message: Message, arguments: Fields
    ) -> None:
        self._reaction(
            "removeMessageReaction", location, message, str(arguments["emoji"])
        )

    def replace_reaction(
        self, location: str, message: Message, arguments: Fields
    ) -> Fields:
        current = request(self.channel, "getMessage", self._target(location, message))
        info = current.get("interaction_info") or {}
        reactions = info.get("reactions") or {}
        if not any(
            item["is_chosen"] and item["type"].get("emoji") == arguments["old_emoji"]
            for item in reactions.get("reactions", [])
        ):
            raise ProviderRejected("На сообщении уже нет выбранной реакции.", 409)
        # setMessageReactions is bot-only. Keep the first confirmed effect visible
        # if Telegram rejects or fails to confirm the second request.
        self._reaction(
            "removeMessageReaction", location, message, str(arguments["old_emoji"])
        )
        try:
            self.react(location, message, arguments)
        except HubError as exc:
            return {
                "partial": True,
                "removed": True,
                "added": False if isinstance(exc, ProviderRejected) else None,
            }
        return {"removed": True, "added": True}

    def chat_status(self, location: str, arguments: Fields) -> ChatStatus:
        chat = self._chat(location)
        positions = [
            position
            for position in chat["positions"]
            if position["list"]["@type"] in self.chat_lists
        ]
        settings = chat["notification_settings"]
        return ChatStatus(
            unread_count=chat["unread_count"],
            is_marked_as_unread=chat["is_marked_as_unread"],
            archived=any(
                position["list"]["@type"] == "chatListArchive" for position in positions
            ),
            is_pinned=any(position["is_pinned"] for position in positions),
            mute_for=None if settings["use_default_mute_for"] else settings["mute_for"],
        )

    def mark_unread(self, location: str, arguments: Fields) -> None:
        request(
            self.channel,
            "toggleChatIsMarkedAsUnread",
            {"chat_id": int(location), "is_marked_as_unread": True},
        )

    def clear_unread_mark(self, location: str, arguments: Fields) -> None:
        request(
            self.channel,
            "toggleChatIsMarkedAsUnread",
            {"chat_id": int(location), "is_marked_as_unread": False},
        )

    def _pin_chat(self, location: str, *, pinned: bool) -> None:
        status = self.chat_status(location, {})
        if status.is_pinned != pinned:
            request(
                self.channel,
                "toggleChatIsPinned",
                {
                    "chat_list": {
                        "@type": "chatListArchive"
                        if status.archived
                        else "chatListMain"
                    },
                    "chat_id": int(location),
                    "is_pinned": pinned,
                },
            )

    def pin_chat(self, location: str, arguments: Fields) -> None:
        self._pin_chat(location, pinned=True)

    def unpin_chat(self, location: str, arguments: Fields) -> None:
        self._pin_chat(location, pinned=False)

    def archive_chat(self, location: str, arguments: Fields) -> None:
        request(
            self.channel,
            "addChatToList",
            {"chat_id": int(location), "chat_list": {"@type": "chatListArchive"}},
        )

    def unarchive_chat(self, location: str, arguments: Fields) -> None:
        request(
            self.channel,
            "addChatToList",
            {"chat_id": int(location), "chat_list": {"@type": "chatListMain"}},
        )

    def _set_mute(self, location: str, seconds: int) -> None:
        if location == self.channel.identity:
            raise ProviderRejected("Уведомления «Избранного» не изменяются.", 400)
        settings = self._chat(location)["notification_settings"]
        request(
            self.channel,
            "setChatNotificationSettings",
            {
                "chat_id": int(location),
                "notification_settings": {
                    **settings,
                    "use_default_mute_for": False,
                    "mute_for": seconds,
                },
            },
        )

    def mute_chat(self, location: str, arguments: Fields) -> None:
        self._set_mute(location, int(arguments["seconds"]))

    def unmute_chat(self, location: str, arguments: Fields) -> None:
        self._set_mute(location, 0)

    def resolve_chat(self, username: str | None, chat_id: int | None) -> str:
        if username is not None:
            chat = request(self.channel, "searchPublicChat", {"username": username})
        elif chat_id is not None and chat_id > 0:
            chat = request(
                self.channel, "createPrivateChat", {"user_id": chat_id, "force": False}
            )
        elif chat_id is not None and chat_id < 0:
            chat = request(self.channel, "getChat", {"chat_id": chat_id})
        else:
            raise Unavailable()

        native = chat.get("id")
        if chat.get("@type") != "chat" or type(native) is not int or not native:
            raise Unavailable()
        if chat_id is not None and native != chat_id:
            raise Unavailable()
        # Public usernames can also name channels. Never publish a DM to a group.
        if username is not None or native > 0:
            peer = chat.get("type")
            if (
                not isinstance(peer, dict)
                or peer.get("@type") != "chatTypePrivate"
                or peer.get("user_id") != native
            ):
                raise Unavailable()
        return str(native)

    def get_draft(self, location: str, arguments: Fields) -> DraftState:
        draft = self._chat(location).get("draft_message")
        return draft_state(self.channel.id, int(location), draft)

    def _current_draft(self, location: str, arguments: Fields) -> Fields:
        draft = self._chat(location).get("draft_message")
        state = draft_state(self.channel.id, int(location), draft)
        if not state.editable or state.version != arguments["version"]:
            raise ProviderRejected(
                "Черновик изменён или недоступен. Запросите его снова.", 409
            )
        return draft

    def _save_draft(self, location: str, arguments: Fields) -> Fields:
        request(
            self.channel,
            "setChatDraftMessage",
            {
                "chat_id": int(location),
                "expected_draft_version": arguments.get("version"),
                "draft_message": text_draft(str(arguments["text"])),
            },
        )
        try:
            state = self.get_draft(location, {})
        except HubError:
            return {"partial": True, "saved": True, "version_verified": False}
        if not state.editable or state.text != arguments["text"]:
            return {"partial": True, "saved": True, "version_verified": False}
        return {"version": state.version}

    def create_draft(self, location: str, arguments: Fields) -> Fields:
        if self.get_draft(location, {}).exists:
            raise ProviderRejected("В этом чате уже есть черновик.", 409)
        return self._save_draft(location, arguments)

    def update_draft(self, location: str, arguments: Fields) -> Fields:
        self._current_draft(location, arguments)
        return self._save_draft(location, arguments)

    def clear_draft(self, location: str, arguments: Fields) -> None:
        self._current_draft(location, arguments)
        request(
            self.channel,
            "setChatDraftMessage",
            {
                "chat_id": int(location),
                "expected_draft_version": arguments["version"],
                "draft_message": None,
            },
        )

    def send_draft(self, location: str, arguments: Fields) -> Fields:
        draft = self._current_draft(location, arguments)
        content = draft["content"]
        scope: Fields = {
            "chat_id": int(location),
            "expected_draft_version": arguments["version"],
            "draft_operation": str(uuid4()),
        }
        # TDLib's clear_draft removes the draft at enqueue time. Clear only
        # after delivery, and only if the observer still sees the same version.
        result = self._send(
            location,
            "sendMessage",
            {
                **scope,
                "input_message_content": {
                    "@type": "inputMessageText",
                    "text": content["text"],
                    "link_preview_options": content.get("link_preview_options"),
                    "clear_draft": False,
                },
            },
        )
        try:
            request(
                self.channel, "setChatDraftMessage", {**scope, "draft_message": None}
            )
        except HubError as exc:
            result.update(
                partial=True,
                sent=True,
                draft_cleared=False if isinstance(exc, ProviderRejected) else None,
            )
        return result

    def send_media(self, location: str, arguments: Fields) -> Fields:
        return self._send(location, "sendMessage", media_payload(location, arguments))

    def send_chat(self, location: str, arguments: Fields) -> Fields:
        if "file_base64" in arguments:
            return self.send_media(location, arguments)
        return self.send_text(location, str(arguments["text"]), None)

    def reply(self, location: str, message: Message, arguments: Fields) -> Fields:
        return self.send_text(
            location, str(arguments["text"]), json.loads(message.native)[1]
        )

    def send_text(self, location: str, text: str, reply_to: int | None) -> Fields:
        payload: Fields = {
            "chat_id": int(location),
            "input_message_content": {
                "@type": "inputMessageText",
                "text": {"@type": "formattedText", "text": text},
            },
        }
        if reply_to is not None:
            payload["reply_to"] = {
                "@type": "inputMessageReplyToMessage",
                "message_id": reply_to,
            }
        return self._send(location, "sendMessage", payload)

    def changes(self, location: str, cursor: str) -> ChangePage:
        end, newest, offset = json.loads(cursor) if cursor else (0, 0, 0)
        messages = self.history_page(location, offset)
        if not messages:
            return ChangePage(
                native_key(max(end, newest), 0, 0), watermark=max(end, newest)
            )
        high = newest or messages[0].id
        if not cursor:
            return ChangePage(native_key(high, 0, 0), watermark=high)
        changes = {
            native_key(location, msg.id): msg.id
            for msg in messages
            if msg.id > end and not msg.is_outgoing
        }
        oldest = messages[-1].id
        following = (
            native_key(end, high, oldest) if oldest > end else native_key(high, 0, 0)
        )
        return ChangePage(following, changes)
