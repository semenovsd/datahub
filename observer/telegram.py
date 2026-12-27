import json
import logging
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

import tdjson
from sqlalchemy import delete, select
from sqlalchemy import update as sql_update

from api.app.config import now
from api.app.interfaces.sources.base import native_key
from api.app.interfaces.sources.connector import ChannelUpdate, UpdateSink
from api.app.interfaces.sources.telegram import TelegramApplication, TelegramConnector
from api.app.interfaces.sources.telegram_payloads import draft_version
from api.app.models.contracts import EVENT, Fields
from api.app.models.db.generated import Source, TelegramCall
from api.app.models.db.session import provider_sessions
from api.app.models.telegram import TelegramChat
from api.app.services.security import seal, unseal

# Telegram delivers account notifications through a regular-looking private user.
TELEGRAM_NOTIFICATIONS = 777000


def log_rejection(stage: str, error: Fields) -> None:
    """Keep provider error codes without recording recipients, paths or payloads."""
    logging.getLogger(__name__).warning(
        "Telegram %s failed (code %s)", stage, error.get("code")
    )


@dataclass
class TelegramSession:
    """State owned by a single native client for the lifetime of its connection."""

    channel: Source
    chats: dict[int, TelegramChat] = field(default_factory=dict)
    regular_users: set[int] = field(default_factory=set)
    # No draft text is included in getChats or kept in this cache.
    draft_versions: dict[int, str | None] = field(default_factory=dict)
    draft_writes: dict[int, tuple[str, datetime]] = field(default_factory=dict)
    # A conversion belongs to one connected account and expires with its RPC.
    uploads: dict[str, tuple[datetime, str]] = field(default_factory=dict)

    def record_draft(self, chat_id: int, draft: Fields | None) -> None:
        self.draft_versions[chat_id] = draft_version(self.channel.id, chat_id, draft)
        self.draft_writes.pop(chat_id, None)

    def claim_draft(
        self, chat_id: int, version: str | None, operation: str, expires: datetime
    ) -> bool:
        # Two workers can queue writes against the same snapshot before TDLib
        # delivers updateChatDraftMessage. Allow at most one outstanding change.
        pending = self.draft_writes.get(chat_id)
        if pending and pending[0] != operation and pending[1] > now():
            return False
        if (
            chat_id not in self.draft_versions
            or self.draft_versions[chat_id] != version
        ):
            return False
        self.draft_writes[chat_id] = (operation, expires)
        return True

    def chat_info(self, chat_id: int) -> Fields:
        chat = self.chats[chat_id]
        info = chat.model_dump(mode="json")
        if chat.peer not in self.regular_users:
            info["peer"] = None
        return info

    def login_status(self, status: str) -> None:
        self.channel.status = status
        with provider_sessions.begin() as db:
            db.execute(
                sql_update(Source)
                .where(Source.id == self.channel.id, Source.active)
                .values(status=status)
            )


class TelegramSessions:
    def __init__(self, receive: UpdateSink) -> None:
        self.receive = receive
        # TDLib's native request log can include account data and authentication inputs.
        log_response = tdjson.td_execute(
            b'{"@type":"setLogStream","log_stream":{"@type":"logStreamEmpty"}}'
        )
        if not log_response or json.loads(log_response).get("@type") != "ok":
            raise RuntimeError("TDLib did not disable its native request log")
        self.clients: dict[int, TelegramSession] = {}
        self.root = Path("/var/lib/datahub/tdlib")

    def send(self, client: int, fields: Fields) -> None:
        tdjson.td_send(client, json.dumps(fields).encode())

    def send_call(
        self, client: int, session: TelegramSession, call: TelegramCall
    ) -> None:
        payload = unseal(call.request)
        if "expected_draft_version" in payload:
            expected = payload.pop("expected_draft_version")
            operation = payload.pop("draft_operation", str(call.id))
            if not session.claim_draft(
                payload["chat_id"], expected, operation, call.expires
            ):
                self.complete_call(
                    session,
                    str(call.id),
                    {"@type": "error", "code": 409, "message": "DRAFT_CHANGED"},
                )
                return
        data = payload.pop("file_base64", None)
        if data is not None:
            content = payload["input_message_content"]
            kind = payload.pop("upload_kind", "document")
            conversion = content[kind][kind]["conversion"]
            session.uploads[conversion] = (call.expires, data)
        self.send(client, {**payload, "@extra": str(call.id)})

    def generate_file(
        self, client: int, session: TelegramSession, update: Fields
    ) -> None:
        generation = update["generation_id"]
        upload = session.uploads.pop(update["conversion"], None)
        if upload is None or upload[0] <= now():
            logging.getLogger(__name__).warning("Telegram upload missing or expired")
            self.finish_file(client, generation, False)
            return
        # TDLib's JSON binding accepts bytes as Base64. No caller-supplied path is opened.
        self.send(
            client,
            {
                "@type": "writeGeneratedFilePart",
                "generation_id": generation,
                "offset": 0,
                "data": upload[1],
                "@extra": {"upload": generation},
            },
        )

    def finish_file(self, client: int, generation: str, success: bool) -> None:
        result: Fields = {"@type": "finishFileGeneration", "generation_id": generation}
        if not success:
            result["error"] = {
                "@type": "error",
                "code": 400,
                "message": "Upload failed",
            }
        self.send(client, result)

    def tick(self) -> None:
        with provider_sessions() as db:
            channels = {
                source.id: source
                for source in db.scalars(
                    select(Source).where(
                        Source.provider == TelegramConnector.id, Source.active
                    )
                )
            }
        for client, session in self.clients.items():
            channel = session.channel
            if channel.active and channel.id not in channels:
                channel.active = False
                self.send(client, {"@type": "logOut"})
        attached = {session.channel.id for session in self.clients.values()}
        for channel in channels.values():
            if channel.id in attached or channel.status == "session_closed":
                continue
            client = tdjson.td_create_client_id()
            session = TelegramSession(channel)
            self.clients[client] = session
            session.login_status("connecting")
            self.send(client, {"@type": "getOption", "name": "version"})
        for client, session in self.clients.items():
            channel = session.channel
            if not channel.active:
                continue
            if session.uploads:
                timestamp = now()
                session.uploads = {
                    key: upload
                    for key, upload in session.uploads.items()
                    if upload[0] > timestamp
                }
            with provider_sessions.begin() as db:
                calls = list(
                    db.scalars(
                        select(TelegramCall)
                        .where(
                            TelegramCall.channel_id == channel.id,
                            TelegramCall.state == "pending",
                            TelegramCall.expires > now(),
                        )
                        .order_by(TelegramCall.expires)
                        .with_for_update(skip_locked=True)
                        .limit(50)
                    )
                )
                for call in calls:
                    call.state = "sent"
            for call in calls:
                self.send_call(client, session, call)
        # A cold start can enqueue thousands of user and chat updates. Drain the
        # burst within a time slice so it does not delay commands by dozens of ticks.
        deadline = time.monotonic() + 0.1
        while time.monotonic() < deadline:
            raw = tdjson.td_receive(0.01)
            if not raw:
                break
            self.handle(json.loads(raw))
        with provider_sessions.begin() as db:
            db.execute(
                delete(TelegramCall).where(
                    TelegramCall.expires < now() - timedelta(minutes=1)
                )
            )
            for path in self.root.glob("*"):
                if (
                    path.is_dir()
                    and path.name
                    not in {
                        str(session.channel.id) for session in self.clients.values()
                    }
                    and db.scalar(
                        select(Source.id).where(
                            Source.id == UUID(path.name), Source.active
                        )
                    )
                    is None
                ):
                    shutil.rmtree(path)

    def close(self) -> None:
        """Close active TDLib databases while preserving Telegram authorization."""
        for client, session in self.clients.items():
            if session.channel.active:
                self.send(client, {"@type": "close"})
        while self.clients:
            raw = tdjson.td_receive(0.5)
            if raw:
                self.handle(json.loads(raw), shutting_down=True)

    def handle(self, update: Fields, *, shutting_down: bool = False) -> None:
        client = update.get("@client_id")
        if not isinstance(client, int) or client not in self.clients:
            return
        session = self.clients[client]
        channel = session.channel
        kind = update["@type"]
        if kind == "updateAuthorizationState":
            state = update["authorization_state"]["@type"].removeprefix(
                "authorizationState"
            )
            if state == "Closed":
                del self.clients[client]
                if channel.active and not shutting_down:
                    session.login_status("session_closed")
            elif channel.active and not shutting_down:
                self.authorization_state(client, session, state)
            return
        if not channel.active:
            return
        if kind == "updateFileGenerationStart":
            self.generate_file(client, session, update)
            return
        if kind == "updateUser":
            user = update["user"]
            if (
                user["type"]["@type"] == "userTypeRegular"
                and user["id"] != TELEGRAM_NOTIFICATIONS
            ):
                session.regular_users.add(user["id"])
            else:
                session.regular_users.discard(user["id"])
            return
        if kind == "updateNewChat":
            chat = update["chat"]
            chat_type = chat["type"]
            last = chat.get("last_message")
            session.chats[chat["id"]] = TelegramChat(
                title=chat["title"],
                peer=chat_type["user_id"]
                if chat_type["@type"] == "chatTypePrivate"
                else None,
                last_message_date=last["date"] if last else None,
                last_read_inbox_message_id=chat["last_read_inbox_message_id"],
                unread_count=chat["unread_count"],
                is_marked_as_unread=chat["is_marked_as_unread"],
            )
            session.record_draft(chat["id"], chat.get("draft_message"))
            return
        if kind == "updateChatDraftMessage":
            session.record_draft(update["chat_id"], update.get("draft_message"))
            return
        if kind == "updateChatReadInbox":
            current = session.chats[update["chat_id"]]
            current.last_read_inbox_message_id = update["last_read_inbox_message_id"]
            current.unread_count = update["unread_count"]
            return
        if kind == "updateChatIsMarkedAsUnread":
            session.chats[update["chat_id"]].is_marked_as_unread = update[
                "is_marked_as_unread"
            ]
            return
        if kind == "updateChatLastMessage":
            last = update.get("last_message")
            session.chats[update["chat_id"]].last_message_date = (
                last["date"] if last else None
            )
            return
        if kind == "updateChatTitle":
            session.chats[update["chat_id"]].title = update["title"]
            return
        tag = update.get("@extra")
        if isinstance(tag, dict) and "upload" in tag:
            if kind == "error":
                log_rejection("writeGeneratedFilePart", update)
            self.finish_file(client, tag["upload"], kind == "ok")
            return
        if tag in ("parameters", "phone"):
            if kind == "error":
                if update.get("code") == 429:
                    status = "login_rate_limited"
                elif update.get("message") in (
                    "API_ID_INVALID",
                    "API_ID_PUBLISHED_FLOOD",
                ):
                    status = "application_rejected"
                else:
                    status = (
                        "parameters_failed" if tag == "parameters" else "phone_failed"
                    )
                session.login_status(status)
            return
        if tag == "identity":
            self.confirm_identity(session, update)
            if channel.status == "ready" and not shutting_down:
                source = TelegramConnector(channel, policy=None)
                for chat_list in source.chat_lists:
                    self.send(
                        client,
                        {
                            "@type": "getChats",
                            "chat_list": {"@type": chat_list},
                            "limit": source.initial_chat_limit,
                            "@extra": "preload",
                        },
                    )
            return
        if tag == "preload":
            if kind == "error":
                logging.getLogger(__name__).warning(
                    "Telegram getChats preload failed for source %s (code %s)",
                    channel.id,
                    update.get("code"),
                )
            return
        if isinstance(tag, str):
            self.complete_call(session, tag, update)
            return
        if update["@type"] in ("updateMessageSendSucceeded", "updateMessageSendFailed"):
            pending = native_key(update["message"]["chat_id"], update["old_message_id"])
            confirmed = update["@type"] == "updateMessageSendSucceeded"
            if not confirmed:
                log_rejection("message delivery", update.get("error", {}))
            with provider_sessions.begin() as db:
                db.execute(
                    sql_update(TelegramCall)
                    .where(
                        TelegramCall.channel_id == channel.id,
                        TelegramCall.state == "sending",
                        TelegramCall.pending_message == pending,
                    )
                    .values(
                        state="done",
                        response=seal(
                            {"@type": "ok", "message_id": update["message"]["id"]}
                            if confirmed
                            else {"@type": "error"}
                        ),
                    )
                )
        if kind == "updateNewMessage" and channel.status == "ready":
            msg = update["message"]
            chat = str(msg["chat_id"])
            if not msg.get("is_outgoing"):
                self.receive(
                    ChannelUpdate(
                        channel.id, EVENT, chat, native_key(chat, msg["id"]), msg["id"]
                    )
                )

    def complete_call(self, session: TelegramSession, tag: str, update: Fields) -> None:
        with provider_sessions() as db:
            call = db.scalar(
                select(TelegramCall).where(
                    TelegramCall.id == tag,
                    TelegramCall.channel_id == session.channel.id,
                    TelegramCall.state == "sent",
                )
            )
        if call is None:
            return
        payload = unseal(call.request)
        method = payload["@type"]
        if "expected_draft_version" in payload and update["@type"] == "error":
            chat_id = payload["chat_id"]
            pending = session.draft_writes.get(chat_id)
            if pending and pending[0] == payload.get("draft_operation", str(call.id)):
                session.draft_writes.pop(chat_id)
        if method == "sendMessage" and update["@type"] == "error":
            log_rejection(method, update)
        challenge = TelegramConnector.challenges.get(session.channel.status)
        if challenge and method == challenge[0] and update["@type"] == "ok":
            # The RPC result can precede the update announcing the next login step.
            session.login_status("authenticating")
        if method == "getChats" and update["@type"] == "chats":
            # TDLib sends updateNewChat and updateUser before referencing their IDs.
            update["chat_info"] = {
                str(chat): session.chat_info(chat) for chat in update["chat_ids"]
            }
        # Attach the account's read boundary to the same snapshot. A page of
        # messages or a direct lookup must not need a separate getChat per item.
        if (
            method in {"getMessage", "getChatHistory", "searchChatMessages"}
            and update["@type"] != "error"
        ):
            chat = session.chats.get(payload["chat_id"])
            if chat is not None:
                for item in [update] if method == "getMessage" else update["messages"]:
                    if item:
                        item["last_read_inbox_message_id"] = (
                            chat.last_read_inbox_message_id
                        )
        outgoing = None
        if method == "sendMessage" and update["@type"] == "message":
            outgoing = update
        if method == "forwardMessages" and update["@type"] == "messages":
            outgoing = next(iter(update.get("messages", [])), None)
            if not outgoing:
                update = {"@type": "error"}
        if outgoing and outgoing.get("sending_state"):
            if outgoing["sending_state"]["@type"] == "messageSendingStatePending":
                call.pending_message = native_key(outgoing["chat_id"], outgoing["id"])
                call.state = "sending"
            else:
                call.response, call.state = seal({"@type": "error"}), "done"
        else:
            if outgoing:
                update = {"@type": "ok", "message_id": outgoing["id"]}
            call.response, call.state = seal(update), "done"
        call.request = ""
        with provider_sessions.begin() as db:
            db.execute(
                sql_update(TelegramCall)
                .where(TelegramCall.id == call.id, TelegramCall.state == "sent")
                .values(
                    pending_message=call.pending_message,
                    request="",
                    response=call.response,
                    state=call.state,
                )
            )

    def confirm_identity(self, session: TelegramSession, reply: Fields) -> None:
        channel = session.channel
        if reply.get("@type") != "user" or not isinstance(reply.get("id"), int):
            session.login_status("identity_failed")
            return
        identifier = str(reply["id"])
        if not channel.identity.startswith("+") and channel.identity != identifier:
            session.login_status("account_changed")
            return
        name = " ".join(
            part
            for part in (reply.get("first_name"), reply.get("last_name"))
            if isinstance(part, str) and part
        )
        channel.name = (name or identifier)[: Source.name.type.length]
        channel.identity = identifier
        channel.status = "ready"
        with provider_sessions.begin() as db:
            db.execute(
                sql_update(Source)
                .where(Source.id == channel.id, Source.active)
                .values(name=channel.name, identity=identifier, status=channel.status)
            )

    def authorization_state(
        self, client: int, session: TelegramSession, state: str
    ) -> None:
        channel = session.channel
        if state == "WaitTdlibParameters":
            secret = unseal(channel.credentials)
            application = TelegramApplication.for_source(secret)
            if application is None:
                session.login_status("parameters_failed")
                return
            self.send(
                client,
                {
                    "@type": "setTdlibParameters",
                    "@extra": "parameters",
                    "database_directory": str(self.root / str(channel.id)),
                    "files_directory": str(self.root / str(channel.id) / "files"),
                    "use_message_database": True,
                    "use_secret_chats": False,
                    "database_encryption_key": secret["database_key"],
                    "api_id": application.api_id,
                    "api_hash": application.api_hash,
                    "system_language_code": "en",
                    "device_model": "Data Hub",
                    "application_version": "1.0",
                },
            )
        elif state == "WaitPhoneNumber":
            self.send(
                client,
                {
                    "@type": "setAuthenticationPhoneNumber",
                    "@extra": "phone",
                    "phone_number": unseal(channel.credentials)["phone"],
                },
            )
        elif state == "Ready":
            self.send(client, {"@type": "getMe", "@extra": "identity"})
        session.login_status(state)
