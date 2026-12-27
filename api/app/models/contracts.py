import base64
import binascii
from datetime import UTC, date, datetime, time
from functools import cached_property
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from api.app.models.messages import Message, addresses

type Fields = dict[str, JsonValue]

Short = Annotated[str, Field(min_length=1, max_length=512)]
Text = Annotated[str, Field(min_length=1, max_length=64000)]
Key = Annotated[str, Field(min_length=1, max_length=120)]
CHAT_FILE_LIMIT = 1024 * 1024


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TextBody(Input):
    text: Text


class Envelope(TextBody):
    to: list[Short] = Field(min_length=1, max_length=50)
    cc: list[Short] = Field(default_factory=list, max_length=50)
    bcc: list[Short] = Field(default_factory=list, max_length=50)
    subject: str = Field(max_length=998, pattern=r"^[^\r\n]*$")

    @field_validator("to", "cc", "bcc")
    @classmethod
    def valid_addresses(cls, values: list[str]) -> list[str]:
        return addresses(values)


class Reaction(Input):
    emoji: str = Field(min_length=1, max_length=32)


class Forward(Input):
    destination_chat_ref: UUID


class Discover(Input):
    query: str = Field(default="", max_length=160)
    target_ref: UUID | None = None
    action_id: Short | None = None


class Search(Input):
    connection_id: UUID
    query: str = Field(default="", max_length=200)
    sender: str = Field(default="", max_length=320)
    subject: str = Field(default="", max_length=998)
    unread: bool | None = Field(
        default=None,
        strict=True,
        description="Incoming message status. Manually marking a chat does not change its history.",
    )
    flagged: bool | None = Field(default=None, strict=True, description="Email flag")
    has_attachments: bool | None = Field(default=None, strict=True)
    since: AwareDatetime | date | None = Field(
        default=None,
        description="Inclusive. Use a UTC date or ISO 8601 timestamp with a time zone.",
    )
    before: AwareDatetime | date | None = Field(
        default=None,
        description="Exclusive. Use a UTC date or ISO 8601 timestamp with a time zone.",
    )
    location: UUID | None = None
    cursor: str = Field(default="", max_length=4096)

    @field_validator("since", "before", mode="before")
    @classmethod
    def parse_boundary(cls, raw: object) -> object:
        if isinstance(raw, str):
            if len(raw) == 10:
                return date.fromisoformat(raw)
            instant = datetime.fromisoformat(raw)
            if instant.tzinfo is None:
                raise ValueError("Include a time zone with the timestamp.")
            return instant
        return raw

    @staticmethod
    def utc_boundary(boundary: date) -> datetime:
        if isinstance(boundary, datetime):
            return boundary.astimezone(UTC)
        return datetime.combine(boundary, time.min, UTC)

    @cached_property
    def start(self) -> datetime | None:
        return self.utc_boundary(self.since) if self.since else None

    @cached_property
    def end(self) -> datetime | None:
        return self.utc_boundary(self.before) if self.before else None

    @model_validator(mode="after")
    def ordered_dates(self) -> "Search":
        if self.start and self.end and self.start >= self.end:
            raise ValueError("The start date must precede the end date.")
        return self

    def matches(self, message: Message) -> bool:
        for field in ("unread", "flagged", "has_attachments"):
            expected = getattr(self, field)
            if expected is not None and getattr(message, field) is not expected:
                return False
        if self.sender and self.sender.casefold() != message.sender.casefold():
            return False
        if self.subject.casefold() not in message.subject.casefold():
            return False
        if self.since or self.before:
            if not message.timestamp:
                return False
            received = datetime.fromtimestamp(message.timestamp, UTC)
            return (self.start is None or self.start <= received) and (
                self.end is None or received < self.end
            )
        return True


class MessageTarget(Input):
    message_ref: UUID


class GetMessage(MessageTarget):
    fields: list[Literal["sender", "subject", "body", "attachments", "status"]] = Field(
        default_factory=lambda: ["sender", "subject", "body", "attachments"]
    )
    attachment_part: Short | None = None
    offset: int = Field(default=0, ge=0)


class Reply(MessageTarget, TextBody):
    request_key: Key


class Trash(MessageTarget):
    request_key: Key


class SendMail(Envelope):
    connection_id: UUID
    request_key: Key


class SendChat(Input):
    connection_id: UUID
    request_key: Key
    chat_ref: UUID | None = Field(
        default=None, description="Chat reference from hub_discover for this connection"
    )
    username: str | None = Field(
        default=None,
        pattern=r"^@?[a-zA-Z0-9_]{1,32}$",
        description="Telegram user or bot @username",
    )
    chat_id: int | None = Field(
        default=None,
        strict=True,
        gt=-(2**52),
        lt=2**52,
        description="Numeric Telegram chat ID",
    )
    text: Text | None = Field(default=None, description="Message text or file caption")
    filename: str | None = Field(
        default=None, min_length=1, max_length=255, pattern=r"^[^/\\\x00-\x1f\x7f]+$"
    )
    file_base64: str | None = Field(
        default=None,
        min_length=4,
        max_length=4 * ((CHAT_FILE_LIMIT + 2) // 3),
        description="One document up to 1 MiB, encoded in Base64 without a prefix or line breaks",
    )

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str | None) -> str | None:
        return value.removeprefix("@").lower() if value else None

    @model_validator(mode="after")
    def validate_send(self) -> "SendChat":
        if (
            sum(v is not None for v in (self.chat_ref, self.username, self.chat_id))
            != 1
        ):
            raise ValueError("Specify exactly one of chat_ref, username or chat_id.")
        if self.chat_id == 0:
            raise ValueError("chat_id cannot be zero.")
        if self.file_base64 is None and self.filename is None:
            if self.text is None:
                raise ValueError("Provide text or a document.")
            return self
        if not self.filename or not self.file_base64:
            raise ValueError("A document requires filename and file_base64.")
        validate_upload(self.filename, self.file_base64)
        if self.text and len(self.text) > 1024:
            raise ValueError("Document captions can contain up to 1,024 characters.")
        return self


def validate_upload(filename: str, file_base64: str) -> None:
    if (
        not filename
        or filename in {".", ".."}
        or len(filename.encode()) > 255
        or any(char in filename for char in "/\\\r\n\x00")
    ):
        raise ValueError("Invalid document name.")
    try:
        content = base64.b64decode(file_base64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Invalid Base64 data.") from exc
    if not 0 < len(content) <= CHAT_FILE_LIMIT:
        raise ValueError("The document must be between 1 byte and 1 MiB.")


class CatalogRead(Input):
    target_ref: UUID
    action_id: Short
    schema_version: Literal[1]
    arguments: Fields


class CatalogCommand(CatalogRead):
    request_key: Key


class BatchTargets(Input):
    message_refs: list[UUID] = Field(min_length=1, max_length=100)

    @field_validator("message_refs")
    @classmethod
    def unique_refs(cls, refs: list[UUID]) -> list[UUID]:
        if len(refs) != len(set(refs)):
            raise ValueError("The message list contains duplicate references.")
        return refs


class GetCommand(Input):
    command_id: UUID


EVENT = "message.received"


class CommandReceipt(BaseModel):
    command_id: UUID
    state: str
    result: Fields | None = None


class FoundMessage(BaseModel):
    message_ref: UUID
    sender: str
    subject: str
    received_at: datetime | None
    unread: bool | None = None
    flagged: bool | None = None
    has_attachments: bool | None = None


class MessagePage(BaseModel):
    messages: list[FoundMessage]
    cursor: str | None
    history_scope: str | None = None


ATTACHMENT_ROUTE = "/v1/messages/{identifier}/attachments/{part}"


class AttachmentInfo(BaseModel):
    part: str
    filename: str
    size: int
    content_type: str
    download_path: str


class MessageContent(BaseModel):
    message_ref: UUID
    connection_id: UUID
    sender: str | None = None
    subject: str | None = None
    body: str | None = None
    attachments: list[AttachmentInfo] | None = None
    status: dict[str, bool] | None = None
    base64: str | None = None
    next_offset: int | None = None
