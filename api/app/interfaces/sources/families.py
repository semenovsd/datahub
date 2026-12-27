import json
from abc import abstractmethod
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, nullcontext
from email.message import EmailMessage
from typing import ClassVar

from pydantic import BaseModel

from api.app.interfaces.sources import source_oauth
from api.app.interfaces.sources.base import (
    ChangePage,
    copy_files,
    forward_content,
    outgoing,
    recipient_headers,
    reply_all_headers,
)
from api.app.interfaces.sources.connector import (
    Action,
    AuthorizationRedirect,
    ChannelUpdate,
    ConnectionMethod,
    Connector,
    Observable,
    UpdateGap,
    UpdateSink,
)
from api.app.interfaces.sources.mail_drafts import MailDrafts
from api.app.models.connection import ConnectionFields
from api.app.models.contracts import (
    EVENT,
    CommandReceipt,
    Fields,
    Forward,
    GetMessage,
    Input,
    MessageContent,
    MessagePage,
    Reaction,
    Reply,
    Search,
    SendChat,
    SendMail,
    Trash,
)
from api.app.models.db.generated import Source
from api.app.models.db.sources import new_source
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.mail import (
    Compose,
    Destination,
    DraftContent,
    DraftPage,
    DraftQuery,
    DraftRead,
    DraftTarget,
    DraftUpdate,
    DraftView,
    FolderName,
    MailForward,
    MailReply,
)
from api.app.models.messages import Attachment, Message
from api.app.models.policies import CommandScope
from api.app.services.security import random_token, seal, unseal

SEARCH = Action(
    "messages_search",
    "Поиск сообщений",
    Search,
    "search",
    "messages_search",
    "channel",
    MessagePage,
)
READ = Action(
    "messages_get",
    "Прочитать сообщение",
    GetMessage,
    "get",
    "messages_get",
    "message",
    MessageContent,
)
REPLY = Action(
    "messages_reply",
    "Ответить на сообщение",
    Reply,
    "reply",
    "messages_reply",
    "message",
    CommandReceipt,
    requires_recipients=True,
)
TRASH = Action(
    "messages_trash",
    "Переместить письмо в корзину",
    Trash,
    "trash",
    "messages_trash",
    "message",
    CommandReceipt,
)
SEND_MAIL = Action(
    "mail_send",
    "Отправить письмо",
    SendMail,
    "send_mail",
    "mail_send",
    "channel",
    CommandReceipt,
    requires_recipients=True,
)
SEND_CHAT = Action(
    "chat_send",
    "Отправить текст или документ по chat_ref. В Telegram можно указать username или chat_id",
    SendChat,
    "send_chat",
    "chat_send",
    "location",
    CommandReceipt,
    ("chat_ref",),
)


class SearchSummary(Action):
    """Channel read over the locations and messages authorized for messages_search."""

    def __init__(
        self,
        identifier: str,
        label: str,
        arguments: type[Input],
        method: str,
        output: type[BaseModel],
    ) -> None:
        super().__init__(
            identifier, label, arguments, method, "actions_read", "channel", output
        )


class MessageConnector(Connector):
    """Common mailbox and chat operations over messages scoped to this connection."""

    def search_session(self) -> AbstractContextManager[None]:
        """Keep provider resources scoped to one sequential multi-location search."""
        return nullcontext()

    @staticmethod
    def message_location(native: str) -> str | None:
        """Return the sole location encoded in a reference, if the source has one."""
        return None

    @abstractmethod
    def search(
        self, location: str, cursor: str, filters: Search, senders: list[str]
    ) -> tuple[list[Message], str]: ...

    @abstractmethod
    def get(self, native: str, body: bool = False) -> Message: ...

    @abstractmethod
    def attachment_chunks(
        self, attachment: Attachment, offset: int, limit: int | None
    ) -> Iterator[bytes]:
        """Read at most limit bytes from offset, or through EOF when limit is None."""
        ...

    def message_scope(
        self, action: Action, message: Message, arguments: Fields
    ) -> CommandScope:
        return self.command_scope(action, arguments)

    def execute_message(
        self, action: Action, location: str, message: Message, arguments: Fields
    ) -> Fields | None:
        if (
            not action.is_command
            or action.target != "message"
            or location not in message.locations
            or not self.allows_location(location)
        ):
            raise Unavailable()
        if action.batch:
            outcomes = self.execute_batch(action, location, [message], arguments)
            if outcomes is not None:
                status = outcomes.get(message.native)
                if status == "rejected":
                    raise ProviderRejected("Провайдер отклонил изменение письма.", 409)
                if status != "accepted":
                    raise HubError("Провайдер не подтвердил изменение письма.", 502)
            return None
        return getattr(self, action.method)(location, message, arguments)

    def batch_location(self, action: Action, location: str) -> str:
        """Group already authorized messages by the provider's unit of mutation."""
        return location

    def execute_batch(
        self, action: Action, location: str, messages: list[Message], arguments: Fields
    ) -> dict[str, str] | None:
        raise Unavailable()


class MessageUpdates(Observable):
    """Convert paged message history into resumable, deduplicated arrival events."""

    events = (EVENT,)
    channel: Source
    label: ClassVar[str]

    @abstractmethod
    def changes(self, location: str, cursor: str) -> ChangePage: ...

    def baseline(self, location: str) -> tuple[str, int]:
        try:
            page = self.changes(location, "")
        except UpdateGap as exc:
            raise Unavailable() from exc
        if page.watermark is None:
            raise HubError(
                f"{self.label}: отсутствует начальная позиция для {location}.", 502
            )
        return page.cursor, page.watermark

    def collect_updates(self, location: str, cursor: str, receive: UpdateSink) -> str:
        page = self.changes(location, cursor)
        for native, position in page.changes.items():
            receive(ChannelUpdate(self.channel.id, EVENT, location, native, position))
        return page.cursor


class MailConnector(MessageConnector):
    """Readable mailbox with messages and downloadable MIME attachments."""

    family = "mail"
    actions = (SEARCH, READ)

    def attachment_chunks(
        self, attachment: Attachment, offset: int, limit: int | None
    ) -> Iterator[bytes]:
        if attachment.content is None:
            raise Unavailable()
        end = offset + limit if limit is not None else None
        yield attachment.content[offset:end]


class MailChange(Action):
    """The same provider change is used for a single message or an authorized batch."""

    def __init__(self, operation: str, label: str, arguments: type[Input] = Input):
        locations = tuple(arguments.model_fields)
        super().__init__(
            "mail.message." + operation,
            label,
            arguments,
            "change_messages",
            "actions_submit",
            "message",
            CommandReceipt,
            location_arguments=locations,
            grant_field="forward_to" if locations else None,
            batch=True,
        )


SEND_FILES = Action(
    "mail.message.send",
    "Отправить письмо с вложениями",
    Compose,
    "send_mail",
    "actions_submit",
    "channel",
    CommandReceipt,
    requires_recipients=True,
)
REPLY_FILES = Action(
    "mail.message.reply",
    "Ответить с вложениями",
    MailReply,
    "reply",
    "actions_submit",
    "message",
    CommandReceipt,
    requires_recipients=True,
)
REPLY_ALL = Action(
    "mail.message.reply_all",
    "Ответить всем",
    MailReply,
    "reply_all",
    "actions_submit",
    "message",
    CommandReceipt,
    requires_recipients=True,
    needs_body=True,
)
FORWARD_MAIL = Action(
    "mail.message.forward",
    "Переслать письмо",
    MailForward,
    "forward",
    "actions_submit",
    "message",
    CommandReceipt,
    requires_recipients=True,
    needs_body=True,
)
DRAFT_CREATE = Action(
    "mail.draft.create",
    "Создать черновик",
    DraftContent,
    "save_draft",
    "actions_submit",
    "location",
    CommandReceipt,
    requires_recipients=True,
)
DRAFT_UPDATE = Action(
    "mail.draft.update",
    "Изменить черновик",
    DraftUpdate,
    "save_draft",
    "actions_submit",
    "location",
    CommandReceipt,
    requires_recipients=True,
)
DRAFT_SEND = Action(
    "mail.draft.send",
    "Отправить черновик",
    DraftTarget,
    "send_draft",
    "actions_submit",
    "location",
    CommandReceipt,
    requires_recipients=True,
)
DRAFT_ACTIONS = (
    DRAFT_CREATE,
    DRAFT_UPDATE,
    DRAFT_SEND,
    Action(
        "mail.draft.list",
        "Список черновиков",
        DraftQuery,
        "list_drafts",
        "actions_read",
        "location",
        DraftPage,
        continuation=("after", "next_after"),
        collection="drafts",
    ),
    Action(
        "mail.draft.get",
        "Получить черновик",
        DraftRead,
        "get_draft",
        "actions_read",
        "location",
        DraftView,
        continuation=("offset", "next_offset"),
    ),
    Action(
        "mail.draft.delete",
        "Удалить черновик",
        DraftTarget,
        "delete_draft",
        "actions_submit",
        "location",
        CommandReceipt,
    ),
)


class WritableMailConnector(MailDrafts, MailConnector):
    """Mail operations share MIME and policy semantics across provider protocols."""

    actions = (
        *MailConnector.actions,
        REPLY,
        TRASH,
        SEND_MAIL,
        SEND_FILES,
        REPLY_FILES,
        REPLY_ALL,
        FORWARD_MAIL,
        MailChange("mark_read", "Отметить прочитанным"),
        MailChange("mark_unread", "Отметить непрочитанным"),
        MailChange("flag", "Установить флаг"),
        MailChange("unflag", "Снять флаг"),
        MailChange("move", "Переместить письмо", Destination),
        MailChange("copy", "Скопировать письмо", Destination),
        MailChange("archive", "Архивировать письмо"),
        MailChange("restore", "Восстановить из корзины"),
        MailChange("spam", "Переместить в спам"),
        MailChange("not_spam", "Вернуть из спама"),
        Action(
            "mail.folder.create",
            "Создать папку или метку",
            FolderName,
            "create_folder",
            "actions_submit",
            "channel",
            CommandReceipt,
        ),
        Action(
            "mail.folder.rename",
            "Переименовать папку или метку",
            FolderName,
            "rename_folder",
            "actions_submit",
            "location",
            CommandReceipt,
        ),
        Action(
            "mail.folder.delete",
            "Удалить папку или метку",
            Input,
            "delete_folder",
            "actions_submit",
            "location",
            CommandReceipt,
        ),
        *DRAFT_ACTIONS,
    )

    def available_actions(self) -> tuple[Action, ...]:
        actions = super().available_actions()
        if self.policy is not None and self.policy.needs_text:
            actions = tuple(action for action in actions if action not in DRAFT_ACTIONS)
        # A top-level folder is outside every preexisting single-folder grant.
        create = "mail.folder.create"
        if self.policy is not None and not any(
            not rule.location and not rule.sender
            for rule in self.policy.rules_for(create)
        ):
            return tuple(action for action in actions if action.id != create)
        return actions

    def command_scope(self, action: Action, arguments: Fields) -> CommandScope:
        if action in (DRAFT_SEND, DRAFT_UPDATE):
            location = str(arguments["location_native"])
            _, _, recipients = self.checked_draft(
                location, arguments, updating=action == DRAFT_UPDATE
            )
            return CommandScope(location=location, recipients=frozenset(recipients))
        if action in (SEND_MAIL, SEND_FILES, DRAFT_CREATE):
            draft = action == DRAFT_CREATE
            headers = recipient_headers(None, arguments, draft=draft)
            return CommandScope(
                location=str(arguments["location_native"]) if draft else None,
                recipients=frozenset(a for group in headers.values() for a in group),
            )
        return super().command_scope(action, arguments)

    def message_scope(
        self, action: Action, message: Message, arguments: Fields
    ) -> CommandScope:
        if isinstance(action, MailChange) and action.location_arguments:
            source = arguments.get("source_ref")
            return CommandScope(
                location=str(source) if source is not None else None,
                forward_to=str(arguments["destination_ref"]),
            )
        if action in (REPLY, REPLY_FILES):
            headers = recipient_headers(message, arguments)
        elif action == REPLY_ALL:
            headers = reply_all_headers(self.channel, message)
        elif action == FORWARD_MAIL:
            headers = recipient_headers(None, arguments)
        else:
            return super().message_scope(action, message, arguments)
        return CommandScope(
            recipients=frozenset(a for group in headers.values() for a in group)
        )

    def execute_batch(
        self, action: Action, location: str, messages: list[Message], arguments: Fields
    ) -> dict[str, str] | None:
        if not isinstance(action, MailChange) or not messages:
            raise Unavailable()
        if location:
            if not self.allows_location(location) or any(
                location not in item.locations for item in messages
            ):
                raise Unavailable()
        elif any(
            not item.locations
            or any(self.batch_location(action, place) for place in item.locations)
            for item in messages
        ):
            raise Unavailable()
        destination = (
            str(arguments["destination_ref"]) if action.location_arguments else None
        )
        return self.change_messages(
            action.id.removeprefix("mail.message."), location, messages, destination
        )

    def send_mail(self, location: str, arguments: Fields) -> Fields | None:
        mail, recipients = outgoing(self.channel, None, arguments)
        return self.transmit(mail, recipients)

    def reply(
        self, location: str, message: Message, arguments: Fields
    ) -> Fields | None:
        mail, recipients = outgoing(self.channel, message, arguments)
        return self.transmit(mail, recipients, message)

    def reply_all(
        self, location: str, message: Message, arguments: Fields
    ) -> Fields | None:
        mail, recipients = outgoing(
            self.channel,
            message,
            arguments,
            headers=reply_all_headers(self.channel, message),
        )
        return self.transmit(mail, recipients, message)

    def forward(
        self, location: str, message: Message, arguments: Fields
    ) -> Fields | None:
        mail, recipients = outgoing(
            self.channel, None, forward_content(message, arguments)
        )
        if arguments["include_attachments"]:
            copy_files(mail, message)
        return self.transmit(mail, recipients)

    @abstractmethod
    def transmit(
        self, mail: EmailMessage, recipients: list[str], original: Message | None = None
    ) -> Fields | None: ...

    @abstractmethod
    def trash(self, location: str, message: Message, arguments: Fields) -> None: ...

    @abstractmethod
    def change_messages(
        self,
        operation: str,
        location: str,
        messages: list[Message],
        destination: str | None,
    ) -> dict[str, str] | None: ...

    @abstractmethod
    def create_folder(self, location: str, arguments: Fields) -> None: ...

    @abstractmethod
    def rename_folder(self, location: str, arguments: Fields) -> None: ...

    @abstractmethod
    def delete_folder(self, location: str, arguments: Fields) -> None: ...


class OAuthMailConnector(WritableMailConnector):
    oauth: ClassVar[source_oauth.MailOAuth]
    methods = (
        ConnectionMethod(
            "oauth", "Войти у провайдера", ConnectionFields, redirect=True
        ),
    )

    @classmethod
    def configured(cls, method: str) -> bool:
        return cls.oauth.credentials() is not None

    @classmethod
    def open_connection(
        cls, owner: int, method: str, fields: Mapping[str, str]
    ) -> AuthorizationRedirect | Source:
        state, verifier = random_token(), random_token()
        return AuthorizationRedirect(
            cls.oauth.authorize(state, verifier), state, verifier
        )

    @classmethod
    def complete_redirect(
        cls, owner: int, method: str, code: str, verifier: str
    ) -> Source:
        address, tokens = cls.oauth.complete(code, verifier)
        can_trash = cls.verify_mailbox(address, tokens["access_token"])
        return cls.save_mailbox(owner, address, {**tokens}, can_trash)

    @classmethod
    def save_mailbox(
        cls, owner: int, address: str, credentials: Fields, can_trash: bool
    ) -> Source:
        return new_source(
            owner, cls.id, address, seal(credentials), can_trash=can_trash
        )

    @classmethod
    def verify_mailbox(cls, address: str, token: str) -> bool:
        """Return trash support after verifying mailbox access; Gmail verifies identity via its mailbox API."""
        return TRASH in cls.actions

    def disconnect(self) -> str:
        if not self.channel.credentials:
            return ""
        refresh = unseal(self.channel.credentials).get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            return f"Удалите пароль приложения в настройках {self.label}."
        return self.oauth.revoke(refresh)


def messenger_actions(provider: str, status: type[BaseModel]) -> tuple[Action, ...]:
    """Share command schemas while keeping each provider's existing grant IDs."""
    return (
        Action(
            f"{provider}.message.forward",
            "Переслать сообщение",
            Forward,
            "forward",
            "actions_submit",
            "message",
            CommandReceipt,
            ("destination_chat_ref",),
            grant_field="forward_to",
        ),
        Action(
            f"{provider}.reaction.add",
            "Поставить реакцию",
            Reaction,
            "react",
            "actions_submit",
            "message",
            CommandReceipt,
            grant_field="reactions",
        ),
        Action(
            f"{provider}.message.read_until",
            "Отметить историю прочитанной до сообщения включительно",
            Input,
            "read_until",
            "actions_submit",
            "message",
            CommandReceipt,
        ),
        Action(
            f"{provider}.chat.status",
            "Узнать состояние чата и число непрочитанных",
            Input,
            "chat_status",
            "actions_read",
            "location",
            status,
        ),
        Action(
            f"{provider}.chat.mark_unread",
            "Поставить чату метку «Не прочитано»",
            Input,
            "mark_unread",
            "actions_submit",
            "location",
            CommandReceipt,
        ),
        Action(
            f"{provider}.chat.clear_unread_mark",
            "Убрать ручную метку «Не прочитано»",
            Input,
            "clear_unread_mark",
            "actions_submit",
            "location",
            CommandReceipt,
        ),
    )


class MessengerConnector(MessageConnector):
    """Chat account with scoped reads, replies and addressed messages."""

    family = "messenger"
    actions = (SEARCH, READ, REPLY, SEND_CHAT)
    history_scope: ClassVar[str | None] = None

    @staticmethod
    def message_location(native: str) -> str:
        chat, _identifier = json.loads(native)
        return chat

    def resolve_chat(self, username: str | None, chat_id: int | None) -> str:
        """Providers supporting direct addressing resolve it before enqueueing."""
        raise HubError("Укажите chat_ref из hub_discover для этого мессенджера.", 400)

    def message_scope(
        self, action: Action, message: Message, arguments: Fields
    ) -> CommandScope:
        if action.grant_field == "forward_to":
            destination = str(arguments["destination_chat_ref"])
            if not self.allows_location(destination):
                raise Unavailable()
            return CommandScope(forward_to=destination)
        if action.grant_field == "reactions":
            return CommandScope(reaction=str(arguments["emoji"]))
        if action.method == "read_until":
            # Earlier messages can also be marked read. Require whole-chat
            # coverage for both read and write, without sender or text filters.
            location = self.message_location(message.native)
            if not location or self.policy is None or self.policy.needs_text:
                raise Unavailable()
            scope = CommandScope(location=location)
            self.policy.authorize(READ.id, scope)
            self.policy.authorize(action.id, scope)
            return scope
        return super().message_scope(action, message, arguments)

    def command_scope(self, action: Action, arguments: Fields) -> CommandScope:
        if action == SEND_CHAT:
            return CommandScope(location=str(arguments["chat_ref"]))
        return super().command_scope(action, arguments)

    @abstractmethod
    def reply(
        self, location: str, message: Message, arguments: Fields
    ) -> Fields | None: ...

    @abstractmethod
    def send_chat(self, location: str, arguments: Fields) -> Fields | None: ...
