"""Message data returned by source connectors and inspected by access policies."""

from dataclasses import dataclass

from email_validator import EmailNotValidError, validate_email

from api.app.models.errors import HubError


@dataclass(frozen=True)
class Attachment:
    part: str
    filename: str
    size: int
    content_type: str
    content: bytes | None = None
    source_key: str | None = None


@dataclass(frozen=True)
class Message:
    native: str
    locations: frozenset[str]
    sender: str
    subject: str
    body: str = ""
    reply_to: tuple[str, ...] = ()
    message_id: str = ""
    timestamp: int = 0
    attachments: tuple[Attachment, ...] = ()
    inspection_text: tuple[str, ...] | None = None
    outgoing: bool | None = None
    kind: str = ""
    body_is_html: bool = False
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    unread: bool | None = None
    flagged: bool | None = None
    has_attachments: bool | None = None
    preferred_location: str | None = None

    def status(self) -> dict[str, bool]:
        return {
            name: value
            for name in ("unread", "flagged", "has_attachments")
            if (value := getattr(self, name)) is not None
        }


def addresses(values: list[str]) -> list[str]:
    for addr in values:
        if any(c in addr for c in "\r\n"):
            raise HubError("Недопустимый адрес почты.")
        try:
            validate_email(addr, check_deliverability=False)
        except EmailNotValidError as exc:
            raise HubError(
                "Требуется полный адрес почты без отображаемого имени."
            ) from exc
    return values
