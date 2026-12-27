"""Bound MCP tool text before it leaves the hub. Cursors never grant access."""

import json
from collections.abc import Sequence
from functools import cached_property
from html.parser import HTMLParser
from typing import Literal
from uuid import UUID

from cryptography.fernet import InvalidToken
from pydantic import Field, model_validator

from api.app.models.contracts import (
    CatalogRead,
    Discover,
    Fields,
    GetMessage,
    Input,
    Search,
)
from api.app.models.db.generated import Consumer
from api.app.models.errors import HubError
from api.app.models.messages import Message
from api.app.services.consumers.lexical import Keywords
from api.app.services.security import digest, seal, unseal


class Budget(Input):
    max_bytes: int = Field(
        default=4096,
        ge=1024,
        le=32768,
        description="Reduce the limit when omitting end.",
    )


class Continuation(Budget):
    cursor: str = Field(default="", max_length=4096)


class Listing(Continuation):
    limit: int = Field(default=20, ge=1, le=100)


class Directory(Discover, Listing):
    provider: str = Field(default="", max_length=64)
    view: Literal["auto", "locations", "actions"] = Field(
        default="auto",
    )

    @cached_property
    def terms(self) -> Keywords:
        return Keywords(self.query)


class ChatRecent(Continuation):
    """Latest messages in one uniquely identified private messenger chat."""

    provider: str | None = Field(default=None, min_length=1, max_length=16)
    connection_id: UUID | None = None
    query: str = Field(min_length=1, max_length=160)
    latest: int = Field(default=2, ge=1, le=100, strict=True)


class Recent(Search, Listing):
    keywords: str = Field(
        default="",
        max_length=200,
        description="Match all words in the sender, subject or accessible message text. Quote a phrase for an exact match.",
    )
    latest: int = Field(
        default=0, ge=0, le=100, description="Only the latest N messages in one location."
    )
    preview_chars: int = Field(
        default=240,
        ge=0,
        le=2000,
        description="Use 0 to omit text.",
    )

    @model_validator(mode="after")
    def one_history(self) -> "Recent":
        if self.latest and not self.location:
            raise ValueError("latest requires a single location.")
        return self

    @cached_property
    def terms(self) -> Keywords:
        return Keywords(self.keywords or self.query)

    def matches(self, message: Message) -> bool:
        if not super().matches(message):
            return False
        if not self.keywords:
            return True
        if message.outgoing is not None:
            return self.terms.matches(message.sender, message.body)
        return self.terms.matches(message.sender, message.subject)


class ResolvedChat(Recent):
    """Keep the verified name and chat reference together across search pages."""

    chat: str


class ReadContent(GetMessage, Budget):
    raw_html: bool = False


class ReadAction(CatalogRead, Listing):
    pass


class MailText(HTMLParser):
    """Extract compact readable text only after validating the original message."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.hidden:
            return
        if tag in {"style", "script", "head"}:
            self.hidden = tag
        elif tag == "img":
            self.parts.append(dict(attrs).get("alt") or "")

    def handle_endtag(self, tag: str) -> None:
        if tag == self.hidden:
            self.hidden = None

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)

    @classmethod
    def extract(cls, html: str) -> str:
        parser = cls()
        parser.feed(html)
        parser.close()
        return " ".join(" ".join(parser.parts).split())


MCP_READS: dict[str, type[Budget]] = {
    "hub_discover": Directory,
    "chat_recent": ChatRecent,
    "messages_search": Recent,
    "messages_get": ReadContent,
    "actions_read": ReadAction,
}


def encode(document: Fields) -> str:
    """The exact string carried in the single MCP text block."""
    if "complete" in document:
        document = {**document, "end": True}
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def size(document: Fields) -> int:
    return len(encode(document).encode())


def page(count: int, cursor: str | None, payload: Fields) -> Fields:
    return {"complete": cursor is None, "count": count, "cursor": cursor, **payload}


def cursor_key(consumer: Consumer, request: Input, scope: Sequence[str]) -> str:
    # Fingerprint the authorized scope instead of putting thousands of IDs in a cursor.
    query = request.model_dump(mode="json", exclude={"cursor", "max_bytes", "limit"})
    return digest(
        json.dumps(
            [str(consumer.id), consumer.revision, type(request).__name__, query, scope],
            sort_keys=True,
        )
    )


def resume(token: str, key: str) -> Fields:
    try:
        state = unseal(token, ttl=1800)
    except (InvalidToken, ValueError) as exc:
        raise HubError(
            "Invalid or expired cursor. Restart from the first page.", 409
        ) from exc
    if state.get("key") != key:
        raise HubError(
            "The query, permissions or results have changed. Restart from the first page.",
            409,
        )
    return state


def list_page(
    consumer: Consumer, request: Listing, field: str, rows: list[Fields]
) -> Fields:
    """Page a freshly authorized directory or summary. Reject changed snapshots."""
    key = cursor_key(consumer, request, [digest(encode({"rows": rows}))])
    first = int(resume(request.cursor, key)["index"]) if request.cursor else 0
    end = min(first + request.limit, len(rows))
    while end >= first:
        cursor = seal({"key": key, "index": end}) if end < len(rows) else None
        result = page(end - first, cursor, {field: rows[first:end]})
        if size(result) <= request.max_bytes and (end > first or cursor is None):
            return result
        end -= 1
    raise HubError(
        "One item exceeds max_bytes. Increase the limit or narrow the request.", 413
    )


def content_page(request: ReadContent, response: Fields) -> Fields:
    """Offset units are Unicode characters, attachment entries or decoded bytes."""
    if request.fields == ["status"] and not request.attachment_part:
        return {"complete": True, "count": 1, "next_offset": None, **response}
    following = response.pop("next_offset", None)
    single = request.fields[0] if len(request.fields) == 1 else "body"
    field = "base64" if request.attachment_part else single
    content = response.pop(field, "")
    if not isinstance(content, (str, list)):
        raise HubError("The source returned a message field of the wrong type.", 502)
    # The connector already applied offsets to bodies and downloaded binary data.
    if field not in ("body", "base64"):
        content = content[request.offset :]
    count = len(content) if isinstance(content, list) else 1
    header: Fields = {
        "complete": following is None,
        "count": count,
        "next_offset": following,
    }
    if not request.attachment_part and field not in request.fields:
        if size({**header, **response}) <= request.max_bytes:
            return {**header, **response}
    elif size({**header, **response, field: content}) <= request.max_bytes:
        return {**header, **response, field: content}
    header["complete"] = False
    # A complete base64 quartet represents three bytes before final padding.
    width, step = (4, 3) if field == "base64" else (1, 1)
    low, high = 0, min(len(content) // width, request.max_bytes // width)
    while low < high:
        mid = (low + high + 1) // 2
        header["next_offset"] = request.offset + mid * step
        if isinstance(content, list):
            header["count"] = mid
        if (
            size({**header, **response, field: content[: mid * width]})
            <= request.max_bytes
        ):
            low = mid
        else:
            high = mid - 1
    if not low:
        raise HubError(
            "Metadata exceeds max_bytes. Request fields separately or increase the limit.",
            413,
        )
    header["next_offset"] = request.offset + low * step
    if isinstance(content, list):
        header["count"] = low
    return {**header, **response, field: content[: low * width]}
