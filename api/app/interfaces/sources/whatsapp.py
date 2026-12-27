"""DataHub access to the history and operations of one linked WhatsApp device."""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from functools import cached_property

import httpx
from pydantic import BaseModel, JsonValue, ValidationError

from api.app.interfaces.sources.base import (
    ATTACHMENT_CHUNK,
    ChangePage,
    SourceFailure,
    native_key,
)
from api.app.interfaces.sources.connector import Challenge, ConnectionMethod
from api.app.interfaces.sources.families import (
    MessageUpdates,
    MessengerConnector,
    messenger_actions,
)
from api.app.models.connection import ConnectionFields
from api.app.models.contracts import Fields, Search
from api.app.models.db.generated import LocationRef, Source
from api.app.models.db.session import provider_sessions
from api.app.models.db.sources import active_source, finish_cleanup, new_source
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.messages import Attachment, Message
from api.app.models.whatsapp import (
    Acknowledged,
    Baseline,
    Changes,
    Chats,
    Disconnection,
    History,
    Pairing,
    SentMessage,
    WhatsAppChat,
    WhatsAppChatStatus,
    WhatsAppMessage,
)
from api.app.services.security import digest, random_token, seal, unseal


class WhatsAppConnector(MessageUpdates, MessengerConnector):
    id = "whatsapp"
    label = "WhatsApp"
    history_scope = "synced"
    methods = (ConnectionMethod("qr", "Connect WhatsApp", ConnectionFields),)
    actions = (*MessengerConnector.actions, *messenger_actions(id, WhatsAppChatStatus))

    @classmethod
    def configured(cls, method: str) -> bool:
        return method == "qr"

    @classmethod
    def open_connection(
        cls, owner: int, method: str, fields: Mapping[str, str]
    ) -> Source:
        return new_source(
            owner,
            cls.id,
            cls.label,
            seal({"token": random_token()}),
            status="connecting",
        )

    def challenge(self, answer: str | None = None) -> Challenge:
        if answer is not None:
            raise Unavailable()
        qr = self._poll_pairing() if self.channel.status == "connecting" else ""
        status = self.channel.status
        if status == "connecting":
            return Challenge("waiting", qr_png=qr)
        if status in {"expired", "logged_out"}:
            return Challenge(
                status, error="Your WhatsApp session has ended. Create a new connection."
            )
        return Challenge(status)

    def _poll_pairing(self) -> str:
        # Serialize QR creation with revocation and concurrent owner polls.
        with provider_sessions.begin() as db:
            self.channel = active_source(db, self.channel.id, lock=True)
            if self.channel.status != "connecting":
                return ""
            pair = self._request("pair", Pairing)
            if pair.status == "waiting":
                return pair.qr_png
            if pair.status == "ready":
                if not pair.identity:
                    raise SourceFailure("WhatsApp pair")
                self.channel.identity = pair.identity
                name = pair.name or pair.identity
                self.channel.name = name[: Source.name.type.length]
            self.channel.status = pair.status
            return ""

    def cleanup_credentials(self) -> str:
        token = unseal(self.channel.credentials)["token"]
        return seal({"token": digest(token)})

    def disconnect(self) -> str:
        try:
            result = self._request("disconnect", Disconnection)
        except HubError:
            return (
                "Access revoked. DataHub will retry deleting local history. "
                "End the session under Linked devices on your phone."
            )
        finish_cleanup(self.channel.id)
        if result.unlinked:
            return ""
        return (
            "WhatsApp did not confirm that the device was disconnected. On your phone, open "
            "Linked devices and end the DataHub session if it is still listed."
        )

    @contextmanager
    def _response(self, method: str, fields: Fields) -> Iterator[httpx.Response]:
        token = unseal(self.channel.credentials)["token"]
        transport = httpx.HTTPTransport(uds="/run/datahub-wa/service.sock")
        try:
            with (
                httpx.Client(transport=transport, timeout=30) as client,
                client.stream(
                    "POST",
                    f"http://whatsapp/{method}",
                    headers={"Authorization": f"Bearer {token}"},
                    json=fields,
                ) as response,
            ):
                if response.status_code in {403, 404}:
                    raise Unavailable()
                if response.status_code == 503:
                    raise HubError(
                        "The WhatsApp session is unavailable. Check your network and the list of "
                        "linked devices on your phone.",
                        503,
                    )
                if response.status_code in {400, 409, 413}:
                    raise ProviderRejected(
                        "WhatsApp rejected the request.", response.status_code
                    )
                if not response.is_success:
                    raise SourceFailure(f"WhatsApp {method}")
                yield response
        except httpx.ConnectError:
            raise HubError("The WhatsApp service is unavailable.", 503) from None
        except httpx.HTTPError:
            raise SourceFailure(f"WhatsApp {method}") from None

    def _request[T: BaseModel](
        self, method: str, model: type[T], **fields: JsonValue
    ) -> T:
        with self._response(method, fields) as response:
            try:
                return model.model_validate_json(response.read(), strict=True)
            except ValidationError:
                raise SourceFailure(f"WhatsApp {method}") from None

    @cached_property
    def chats(self) -> dict[str, WhatsAppChat]:
        return {chat.id: chat for chat in self._request("chats", Chats).chats}

    def locations(self) -> dict[str, str]:
        return {
            key: (chat.label or key)[: LocationRef.label.type.length]
            for key, chat in self.chats.items()
        }

    def location_kind(self, native: str) -> str | None:
        chat = self.chats.get(native)
        return chat.kind if chat else None

    def search(
        self, location: str, cursor: str, filters: Search, senders: list[str]
    ) -> tuple[list[Message], str]:
        if filters.flagged is not None:
            raise HubError("WhatsApp does not support email flags.")
        page = self._request(
            "history", History, chat=location, before=int(cursor or 0), limit=50
        )
        start = filters.start.timestamp() if filters.start else None
        query = filters.query.casefold()
        allowed = set(senders)
        matches = []
        for msg in page.messages:
            if start is not None and msg.timestamp < start:
                return matches, ""
            if allowed and msg.sender not in allowed:
                continue
            if query and query not in msg.text.casefold():
                continue
            matches.append(self.message(location, msg, body=True))
        return matches, str(page.next) if page.next else ""

    def get(self, native: str, body: bool = False) -> Message:
        chat, identifier = json.loads(native)
        msg = self._request("get", WhatsAppMessage, chat=chat, id=identifier)
        if msg.id != identifier:
            raise Unavailable()
        return self.message(chat, msg, body)

    @staticmethod
    def message(chat: str, msg: WhatsAppMessage, body: bool) -> Message:
        if msg.chat != chat:
            raise Unavailable()
        native = native_key(chat, msg.id)
        attachments = ()
        if body and msg.file:
            attachments = (
                Attachment(
                    "file",
                    msg.file.filename or "attachment",
                    msg.file.size,
                    msg.file.content_type or "application/octet-stream",
                    source_key=native,
                ),
            )
        return Message(
            native,
            frozenset({chat}),
            msg.sender,
            "",
            msg.text if body else "",
            message_id=msg.id,
            timestamp=msg.timestamp,
            outgoing=msg.outgoing,
            unread=None if msg.outgoing else msg.unread,
            kind=msg.kind,
            has_attachments=msg.file is not None,
            attachments=attachments,
            inspection_text=(msg.text,)
            if body
            and msg.kind in {"text", "image", "video", "document", "audio", "sticker"}
            else None,
        )

    def attachment_chunks(
        self, attachment: Attachment, offset: int, limit: int | None
    ) -> Iterator[bytes]:
        if not attachment.source_key:
            raise Unavailable()
        chat, identifier = json.loads(attachment.source_key)
        fields: Fields = {
            "chat": chat,
            "id": identifier,
            "offset": offset,
            "limit": limit,
        }
        with self._response("download", fields) as response:
            yield from response.iter_bytes(ATTACHMENT_CHUNK)

    @staticmethod
    def _receipt(location: str, sent: SentMessage) -> Fields:
        result: Fields = {"message_native": native_key(location, sent.id)}
        if sent.partial:
            result.update(partial=True, sent=True, cache_failed=True)
        return result

    def send_chat(self, location: str, arguments: Fields) -> Fields:
        payload: Fields = {"text": arguments.get("text") or ""}
        if "file_base64" in arguments:
            payload["filename"] = arguments["filename"]
            payload["file_base64"] = arguments["file_base64"]
        sent = self._request("send", SentMessage, chat=location, **payload)
        return self._receipt(location, sent)

    def reply(self, location: str, message: Message, arguments: Fields) -> Fields:
        sent = self._request(
            "send",
            SentMessage,
            chat=location,
            text=arguments["text"],
            reply_to=message.message_id,
        )
        return self._receipt(location, sent)

    def forward(self, location: str, message: Message, arguments: Fields) -> Fields:
        destination = str(arguments["destination_chat_ref"])
        sent = self._request(
            "forward",
            SentMessage,
            chat=location,
            id=message.message_id,
            destination=destination,
        )
        return self._receipt(destination, sent)

    def read_until(self, location: str, message: Message, arguments: Fields) -> None:
        self._request("read", Acknowledged, chat=location, id=message.message_id)

    def react(self, location: str, message: Message, arguments: Fields) -> None:
        self._request(
            "react",
            Acknowledged,
            chat=location,
            id=message.message_id,
            emoji=arguments["emoji"],
        )

    def chat_status(self, location: str, arguments: Fields) -> WhatsAppChatStatus:
        return self._request("status", WhatsAppChatStatus, chat=location)

    def mark_unread(self, location: str, arguments: Fields) -> None:
        self._request("unread", Acknowledged, chat=location, marked=True)

    def clear_unread_mark(self, location: str, arguments: Fields) -> None:
        self._request("unread", Acknowledged, chat=location, marked=False)

    def changes(self, location: str, cursor: str) -> ChangePage:
        if not cursor:
            baseline = self._request("baseline", Baseline, chat=location)
            return ChangePage(str(baseline.position), watermark=baseline.position)
        after = int(cursor)
        page = self._request("changes", Changes, chat=location, after=after)
        if page.position < after:
            raise SourceFailure("WhatsApp changes")
        arrivals = {}
        for msg in page.messages:
            if msg.chat != location or not after < msg.position <= page.position:
                raise SourceFailure("WhatsApp changes")
            if not msg.outgoing:
                arrivals[native_key(location, msg.id)] = msg.position
        return ChangePage(str(page.position), arrivals)
