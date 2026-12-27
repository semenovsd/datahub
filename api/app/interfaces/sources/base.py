import base64
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, make_msgid
from html.parser import HTMLParser

from api.app.models.contracts import Fields
from api.app.models.db.generated import Source
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.messages import Attachment, Message, addresses

MAIL_SIZE_LIMIT = 40 * 1024 * 1024
ATTACHMENT_CHUNK = 128 * 1024


@dataclass(frozen=True)
class ChangePage:
    cursor: str
    changes: dict[str, int] = field(default_factory=dict)
    watermark: int | None = None


class HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fragments: list[str] = []

    def handle_data(self, data: str) -> None:
        self.fragments.append(data)


def email_text_parts(part: EmailMessage) -> tuple[str, ...] | None:
    """Inspect inline plain and HTML alternatives, excluding attached documents."""
    if part.is_attachment() or part.get_filename():
        return ()
    if part.defects or part.get_content_type() in {
        "multipart/encrypted",
        "application/pkcs7-mime",
        "application/x-pkcs7-mime",
    }:
        return None
    if part.get_content_maintype() == "multipart":
        texts = []
        for child in part.iter_parts():
            child_texts = email_text_parts(child)
            if child_texts is None:
                return None
            texts.extend(child_texts)
        return tuple(texts)
    if part.get_content_type() not in {"text/plain", "text/html"}:
        return ()
    try:
        text = part.get_content(errors="strict")
    except (LookupError, UnicodeError):
        return None
    if part.get_content_type() == "text/html":
        parser = HtmlText()
        parser.feed(text)
        parser.close()
        return (text, "".join(parser.fragments), " ".join(parser.fragments))
    return (text,)


def attached_email_bytes(part: EmailMessage) -> bytes | None:
    # The parser treats even base64-encoded message/rfc822 as a message tree.
    # Do not forward that undecoded payload as though it were an actual email.
    encoding = str(part.get("Content-Transfer-Encoding", "7bit")).strip().lower()
    nested = list(part.iter_parts())
    if (
        encoding not in {"7bit", "8bit", "binary"}
        or part.defects
        or len(nested) != 1
        or not nested[0].keys()
        or any(child.defects for child in nested[0].walk())
    ):
        return None
    return nested[0].as_bytes(policy=policy.SMTP.clone(refold_source="none"))


def mail_files(mail: EmailMessage) -> Iterator[Attachment]:
    # Keep original MIME part numbers. An attached email owns its entire subtree.
    enclosed: set[int] = set()
    for index, part in enumerate(mail.walk()):
        if id(part) in enclosed:
            continue
        kind = part.get_content_type()
        if kind == "message/rfc822":
            enclosed.update(id(child) for child in part.walk())
            filename = part.get_filename() or "message.eml"
            content = attached_email_bytes(part)
        else:
            if part.is_multipart() or not (part.is_attachment() or part.get_filename()):
                continue
            filename = part.get_filename() or "attachment"
            data = part.get_payload(decode=True)
            content = data if isinstance(data, bytes) else None
        yield Attachment(str(index), filename, len(content or b""), kind, content)


def parse_email(
    native: str,
    locations: set[str],
    raw: bytes,
    body: bool,
    timestamp: int = 0,
    *,
    unread: bool | None = None,
    flagged: bool | None = None,
    has_attachments: bool | None = None,
    preferred_location: str | None = None,
) -> Message:
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    senders = getaddresses(mail.get_all("From", []))
    sender = senders[0][1] if len(senders) == 1 else ""
    replies = tuple(
        addr
        for _, addr in getaddresses(
            mail.get_all("Reply-To", []) or mail.get_all("From", [])
        )
    )
    text = ""
    html = False
    files: tuple[Attachment, ...] = ()
    if body and isinstance(mail, EmailMessage):
        part = mail.get_body(preferencelist=("plain", "html"))
        if part:
            html = part.get_content_type() == "text/html"
            try:
                text = str(part.get_content())
            except LookupError as exc:
                raise Unavailable() from exc
        files = tuple(mail_files(mail))
    return Message(
        native,
        frozenset(locations),
        sender,
        str(mail.get("Subject", "")),
        text,
        replies,
        str(mail.get("Message-ID", "")),
        timestamp,
        files,
        email_text_parts(mail) if body and isinstance(mail, EmailMessage) else None,
        body_is_html=html,
        unread=unread,
        flagged=flagged,
        preferred_location=preferred_location,
        has_attachments=bool(files) if body else has_attachments,
        to=tuple(addr for _, addr in getaddresses(mail.get_all("To", []))),
        cc=tuple(addr for _, addr in getaddresses(mail.get_all("Cc", []))),
    )


def recipient_headers(
    message: Message | None, arguments: Fields, *, draft: bool = False
) -> dict[str, list[str]]:
    """The checked addresses also form the provider headers and SMTP envelope."""
    if message is not None:
        if not message.reply_to:
            raise Unavailable()
        return {"to": addresses(list(message.reply_to))}
    headers: dict[str, list[str]] = {}
    for name in ("to", "cc", "bcc"):
        recipients = arguments.get(name, [])
        if not isinstance(recipients, list) or not all(
            isinstance(address, str) for address in recipients
        ):
            raise HubError("Некорректный список получателей.")
        if recipients:
            headers[name] = addresses(recipients)
    if not headers and not draft:
        raise HubError("Укажите получателя.")
    return headers


def reply_all_headers(channel: Source, message: Message) -> dict[str, list[str]]:
    """Only visible recipients participate. Exclude this account and duplicates."""
    seen = {channel.identity.casefold()}
    headers: dict[str, list[str]] = {}
    for header, candidates in (
        ("to", message.reply_to),
        ("cc", (*message.to, *message.cc)),
    ):
        group = []
        for addr in candidates:
            if addr and addr.casefold() not in seen:
                seen.add(addr.casefold())
                group.append(addr)
        if group:
            headers[header if headers else "to"] = addresses(group)
    if not headers:
        raise Unavailable()
    return headers


def attach_file(
    mail: EmailMessage, filename: str, content_type: str, content: bytes
) -> None:
    if content_type.lower() == "message/rfc822":
        nested = BytesParser(policy=policy.default).parsebytes(content)
        if not nested.keys() or any(part.defects for part in nested.walk()):
            raise ProviderRejected("Некорректное вложенное письмо.", 409)
        mail.add_attachment(nested, subtype="rfc822", filename=filename)
        return
    major, minor = content_type.split("/", 1)
    mail.add_attachment(content, maintype=major, subtype=minor, filename=filename)


def copy_files(mail: EmailMessage, message: Message) -> None:
    for file in message.attachments:
        if file.content is None:
            raise ProviderRejected("Не удалось прочитать вложение для пересылки.", 409)
        attach_file(mail, file.filename, file.content_type, file.content)


def forward_content(message: Message, arguments: Fields) -> Fields:
    body = message.body
    if message.body_is_html:
        parser = HtmlText()
        parser.feed(body)
        parser.close()
        body = " ".join(parser.fragments)
    return {
        **arguments,
        "subject": arguments["subject"] or f"Fwd: {message.subject}",
        "text": (
            f"{arguments['text']}\n\n---------- Forwarded message ----------\n"
            f"From: {message.sender}\nSubject: {message.subject}\n\n{body}"
        ),
    }


def outgoing(
    channel: Source,
    message: Message | None,
    arguments: Fields,
    *,
    headers: dict[str, list[str]] | None = None,
) -> tuple[EmailMessage, list[str]]:
    mail = EmailMessage()
    mail["From"] = channel.identity
    if headers is None:
        headers = recipient_headers(message, arguments)
    for name, addresses_ in headers.items():
        mail[name.title()] = ", ".join(addresses_)
    recipients = [address for group in headers.values() for address in group]
    if message:
        mail["Subject"] = "Re: " + message.subject
        if message.message_id:
            mail["In-Reply-To"] = message.message_id
            mail["References"] = message.message_id
    else:
        mail["Subject"] = str(arguments["subject"])
    mail["Message-ID"] = make_msgid()
    mail.set_content(str(arguments["text"]))
    attach_uploads(mail, arguments)
    return mail, recipients


def attach_uploads(mail: EmailMessage, arguments: Fields) -> None:
    for item in arguments.get("attachments") or ():
        attach_file(
            mail,
            item["filename"],
            item["content_type"],
            base64.b64decode(item["file_base64"], validate=True),
        )


def native_key(*values: str | int) -> str:
    return json.dumps(values, ensure_ascii=False, separators=(",", ":"))


class SourceFailure(HubError):
    def __init__(self, operation: str) -> None:
        super().__init__(f"Источник не подтвердил операцию {operation}.", 502)
