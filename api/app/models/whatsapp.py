"""Responses from the local WhatsApp linked-device service."""

from typing import Literal

from pydantic import BaseModel, Field


class Pairing(BaseModel):
    status: Literal["waiting", "ready", "expired", "logged_out"]
    qr_png: str = Field(default="", repr=False)
    identity: str = Field(default="", max_length=255)
    name: str = ""


class Disconnection(BaseModel):
    unlinked: bool


class WhatsAppChat(BaseModel):
    id: str = Field(min_length=1)
    label: str
    kind: Literal["private", "group", "saved"]


class Chats(BaseModel):
    chats: list[WhatsAppChat]


class WhatsAppChatStatus(BaseModel):
    unread_count: int = Field(ge=0)
    is_marked_as_unread: bool


class WhatsAppFile(BaseModel):
    filename: str
    content_type: str
    size: int = Field(ge=0)


class WhatsAppMessage(BaseModel):
    chat: str = Field(min_length=1)
    id: str = Field(min_length=1)
    sender: str
    timestamp: int
    text: str
    outgoing: bool
    kind: str
    unread: bool
    file: WhatsAppFile | None = None


class History(BaseModel):
    messages: list[WhatsAppMessage]
    next: int


class Baseline(BaseModel):
    position: int = Field(ge=0)


class Arrival(WhatsAppMessage):
    position: int = Field(gt=0)


class Changes(Baseline):
    messages: list[Arrival]


class SentMessage(BaseModel):
    id: str = Field(min_length=1)
    partial: bool = False


class Acknowledged(BaseModel, extra="forbid"):
    """An empty JSON object confirms a change without a return value."""
