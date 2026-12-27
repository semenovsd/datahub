from __future__ import annotations

import imaplib
import json
import logging
import smtplib
import ssl
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import formatdate
from itertools import batched
from typing import ClassVar

from imapclient import IMAPClient
from imapclient.imap_utf7 import decode as decode_folder
from imapclient.response_parser import parse_response
from pydantic import EmailStr, Field

from api.app.interfaces.sources.base import (
    MAIL_SIZE_LIMIT,
    ChangePage,
    SourceFailure,
    native_key,
    parse_email,
)
from api.app.interfaces.sources.connector import (
    Action,
    AuthorizationRedirect,
    ConnectionMethod,
    UpdateGap,
    WakeOnChange,
)
from api.app.interfaces.sources.families import (
    DRAFT_ACTIONS,
    DRAFT_CREATE,
    DRAFT_SEND,
    FORWARD_MAIL,
    REPLY,
    REPLY_ALL,
    REPLY_FILES,
    SEND_FILES,
    SEND_MAIL,
    TRASH,
    MessageUpdates,
    OAuthMailConnector,
)
from api.app.interfaces.sources.mail_imap import (
    FLAG_CHANGES,
    append_draft,
    attachment_present,
    change_flags,
    cleanup_draft,
    message_flags,
    new_folder_name,
    remove_uids,
    require_uidplus,
    special_folder,
    transfer_target,
    user_folder,
    validate_message_set,
)
from api.app.interfaces.sources.source_oauth import (
    MAIL_APP_REGISTRATION,
    MailOAuth,
    MailRuOAuth,
    OAuthEndpoints,
    mailru_endpoints,
)
from api.app.models.connection import ConnectionFields
from api.app.models.contracts import Fields, Search
from api.app.models.db.generated import Source
from api.app.models.db.sources import set_trash_capability
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.messages import Message
from api.app.models.policies import CommandScope
from api.app.services.security import unseal


class AppPasswordForm(ConnectionFields):
    address: EmailStr = Field(title="Email address", max_length=254)
    password: str = Field(
        title="Email app password",
        min_length=1,
        max_length=1024,
        json_schema_extra={"format": "password"},
    )


@contextmanager
def oauth_imap_session(host: str, address: str, token: str) -> Iterator[IMAPClient]:
    """Open the same authenticated mailbox for onboarding and subsequent operations."""
    try:
        with IMAPClient(host, ssl=True, timeout=25) as client:
            try:
                client.oauth2_login(address, token)
            except imaplib.IMAP4.error:
                raise HubError(
                    f"{host} denied OAuth access to this mailbox. Check your provider settings for mail client access.",
                    403,
                ) from None
            yield client
    except OSError:
        raise HubError(f"Could not connect to the mail server at {host}.", 502) from None
    except imaplib.IMAP4.error as exc:
        raise SourceFailure("IMAP") from exc


class ImapMailbox(MessageUpdates, OAuthMailConnector, WakeOnChange):
    _search_client: IMAPClient | None = None
    _empty_folders: frozenset[str] = frozenset()
    _draft_name: str | None = None
    search_batch_size = 500
    imap_host: ClassVar[str]
    smtp_host: ClassVar[str]
    methods = (
        *OAuthMailConnector.methods,
        ConnectionMethod("app_password", "App password", AppPasswordForm),
    )

    @classmethod
    def configured(cls, method: str) -> bool:
        return method == "app_password" or super().configured(method)

    @classmethod
    def verify_mailbox(cls, address: str, token: str) -> bool:
        with oauth_imap_session(cls.imap_host, address, token) as client:
            return cls.supports_trash(client, client.list_folders())

    @staticmethod
    def supports_trash(
        client: IMAPClient, folders: list[tuple[tuple[bytes, ...], bytes, str]]
    ) -> bool:
        return client.has_capability("MOVE") and any(
            b"\\trash" in {flag.lower() for flag in flags} for flags, _, _ in folders
        )

    @classmethod
    def open_connection(
        cls, owner: int, method: str, fields: Mapping[str, str]
    ) -> Source | AuthorizationRedirect:
        if method != "app_password":
            return super().open_connection(owner, method, fields)
        address, password = fields["address"], fields["password"]
        try:
            with IMAPClient(cls.imap_host, ssl=True, timeout=25) as client:
                client.login(address, password)
                can_trash = cls.supports_trash(client, client.list_folders())
        except (imaplib.IMAP4.error, OSError) as exc:
            raise HubError(
                f"Could not connect the {cls.label} mailbox using an app password.", 502
            ) from exc
        return cls.save_mailbox(owner, address, {"password": password}, can_trash)

    def available_actions(self) -> tuple[Action, ...]:
        return tuple(
            action
            for action in super().available_actions()
            if action != TRASH or self.channel.can_trash
        )

    def supports_location(self, action: Action, location: str) -> bool:
        if action in DRAFT_ACTIONS and self._draft_name is not None:
            return json.loads(location)[0] == self._draft_name
        return True

    def command_scope(self, action: Action, arguments: Fields) -> CommandScope:
        if action == DRAFT_CREATE and self._draft_name is None:
            with self.drafts_session(str(arguments["location_native"])):
                pass
        return super().command_scope(action, arguments)

    def wait_for_change(self, location: str) -> bool:
        with self.session() as client:
            self.select(client, location)
            if not client.has_capability("IDLE"):
                return False
            client.idle()
            try:
                return bool(client.idle_check(timeout=45))
            finally:
                client.idle_done()

    @contextmanager
    def search_session(self) -> Iterator[None]:
        with self.session() as client:
            self._search_client = client
            try:
                yield
            finally:
                self._search_client = None
                self._empty_folders = frozenset()

    @contextmanager
    def session(self) -> Iterator[IMAPClient]:
        if self._search_client is not None:
            yield self._search_client
            return
        secret = unseal(self.channel.credentials)
        if "refresh_token" in secret:
            with oauth_imap_session(
                self.imap_host,
                self.channel.identity,
                self.oauth.access_token(self.channel),
            ) as client:
                yield client
            return
        try:
            with IMAPClient(self.imap_host, ssl=True, timeout=25) as client:
                client.login(self.channel.identity, str(secret["password"]))
                yield client
        except (imaplib.IMAP4.error, OSError) as exc:
            raise SourceFailure("IMAP") from exc

    @staticmethod
    def folder_statuses(
        client: IMAPClient, names: list[str]
    ) -> Iterator[tuple[str, int, int]]:
        """Yield folder names, UID epochs and message counts for this listing."""
        for name in names:
            status = client.folder_status(name, [b"UIDVALIDITY", b"MESSAGES"])
            yield name, status[b"UIDVALIDITY"], status[b"MESSAGES"]

    def locations(self) -> dict[str, str]:
        with self.session() as client:
            folders = {}
            empty: set[str] = set()
            listing = client.list_folders()
            try:
                self._draft_name = special_folder(listing, b"\\drafts")
            except ProviderRejected:
                self._draft_name = ""
            if self.policy is None:
                self.channel.can_trash = self.supports_trash(client, listing)
                set_trash_capability(self.channel.id, self.channel.can_trash)
            names = [
                name
                for flags, _, name in listing
                if all(flag.lower() != b"\\noselect" for flag in flags)
            ]
            for name, epoch, count in self.folder_statuses(client, names):
                native = native_key(name, epoch)
                folders[native] = name
                if count == 0:
                    empty.add(native)
            self._empty_folders = frozenset(empty)
            return folders

    @staticmethod
    def message_location(native: str) -> str:
        location, _uid = json.loads(native)
        return location

    @staticmethod
    def policy_location_key(native: str) -> str:
        name, _uidvalidity = json.loads(native)
        return "INBOX" if name.casefold() == "inbox" else name

    def select(
        self, client: IMAPClient, location: str, readonly: bool = True
    ) -> dict[bytes, int]:
        name, epoch = json.loads(location)
        folder = client.select_folder(name, readonly=readonly)
        if folder[b"UIDVALIDITY"] != epoch:
            raise Unavailable()
        return folder

    def search(
        self, location: str, cursor: str, filters: Search, senders: list[str]
    ) -> tuple[list[Message], str]:
        if location in self._empty_folders:
            return [], ""
        with self.session() as client:
            folder = self.select(client, location)
            upper = int(cursor) if cursor else folder[b"UIDNEXT"] - 1
            if upper < 1 or folder[b"EXISTS"] == 0:
                return [], ""
            lower = 1
            criteria: list[str | date] = []
            # IMAP compares calendar dates without the UTC offset. Search.matches
            # checks the exact UTC day after fetching INTERNALDATE.
            if filters.start and filters.start.date() > date.min:
                criteria.extend(["SINCE", filters.start.date() - timedelta(days=1)])
            if filters.end and filters.end.date() < date.max:
                margin = 2 if filters.end.time() else 1
                if (date.max - filters.end.date()).days >= margin:
                    criteria.extend(
                        ["BEFORE", filters.end.date() + timedelta(days=margin)]
                    )
            if not criteria and not (filters.unread or filters.flagged):
                lower = max(1, upper - self.search_batch_size + 1)
            if filters.unread is not None:
                criteria.append("UNSEEN" if filters.unread else "SEEN")
            if filters.flagged is not None:
                criteria.append("FLAGGED" if filters.flagged else "UNFLAGGED")
            criteria.extend(["UID", f"{lower}:{upper}"])
            if senders:
                criteria.extend(["OR"] * (len(senders) - 1))
                for address in senders:
                    criteria.extend(["FROM", address])
            if filters.query:
                criteria.extend(["TEXT", filters.query])
            matches = client.search(
                criteria, charset="UTF-8" if filters.query else None
            )
            ids = sorted(
                (uid for uid in matches if lower <= uid <= upper), reverse=True
            )
            if len(ids) > self.search_batch_size:
                ids = ids[: self.search_batch_size]
                lower = ids[-1]
            attributes = [
                b"BODY.PEEK[HEADER.FIELDS (FROM REPLY-TO SUBJECT MESSAGE-ID)]",
                b"INTERNALDATE",
                b"FLAGS",
            ]
            if filters.has_attachments is not None:
                attributes.append(b"BODYSTRUCTURE")
            headers = client.fetch(ids, attributes) if ids else {}
            messages = []
            for uid in ids:
                header = headers.get(uid)
                if not header:
                    continue
                flags = message_flags(header)
                messages.append(
                    parse_email(
                        native_key(location, uid),
                        {location},
                        self.search_headers(header),
                        False,
                        int(header[b"INTERNALDATE"].timestamp()),
                        unread=b"\\seen" not in flags,
                        flagged=b"\\flagged" in flags,
                        has_attachments=attachment_present(header.get(b"BODYSTRUCTURE"))
                        if filters.has_attachments is not None
                        else None,
                    )
                )
            return messages, str(lower - 1) if lower > 1 else ""

    @staticmethod
    def search_headers(fields: Mapping[bytes, object]) -> bytes:
        # FETCH requests one header section. Servers can quote or reorder its field names.
        for key, value in fields.items():
            if key.startswith(b"BODY[HEADER.FIELDS") and isinstance(value, bytes):
                return value
        raise SourceFailure("IMAP FETCH HEADER.FIELDS")

    def get(self, native: str, body: bool = False) -> Message:
        location, uid = json.loads(native)
        with self.session() as client:
            self.select(client, location)
            if body:
                size = client.fetch([uid], [b"RFC822.SIZE"]).get(uid)
                if not size:
                    raise Unavailable()
                if size[b"RFC822.SIZE"] > MAIL_SIZE_LIMIT:
                    raise HubError("The email exceeds the 40 MiB read limit.", 413)
            section = b"" if body else b"HEADER"
            attributes = [b"BODY.PEEK[" + section + b"]", b"INTERNALDATE", b"FLAGS"]
            if not body:
                attributes.append(b"BODYSTRUCTURE")
            fetched = client.fetch([uid], attributes).get(uid)
            if not fetched:
                raise Unavailable()
            flags = message_flags(fetched)
            return parse_email(
                native,
                {location},
                fetched[b"BODY[" + section + b"]"],
                body,
                int(fetched[b"INTERNALDATE"].timestamp()),
                unread=b"\\seen" not in flags,
                flagged=b"\\flagged" in flags,
                has_attachments=None
                if body
                else attachment_present(fetched.get(b"BODYSTRUCTURE")),
            )

    def trash(self, location: str, message: Message, arguments: Fields) -> None:
        if self.change_messages("trash", location, [message], None):
            raise SourceFailure("IMAP UID MOVE")

    def change_messages(
        self,
        operation: str,
        location: str,
        messages: list[Message],
        destination: str | None,
    ) -> dict[str, str] | None:
        uids = []
        for message in messages:
            folder, uid = json.loads(message.native)
            if folder != location:
                raise Unavailable()
            uids.append(uid)
        with self.session() as client:
            self.select(client, location, readonly=False)
            validate_message_set(client, uids)
            if operation in FLAG_CHANGES:
                unconfirmed = change_flags(client, operation, uids)
            else:
                name, _ = json.loads(location)
                target = transfer_target(
                    client, operation, name, destination, self.policy
                )
                if operation == "copy":
                    client.copy(uids, target)
                    return None
                if not client.has_capability("MOVE"):
                    raise ProviderRejected("The server does not support IMAP MOVE.", 409)
                client.move(uids, target)
                unconfirmed = set(uids).intersection(client.get_flags(uids))
        if not unconfirmed:
            return None
        return {
            message.native: "outcome_unknown" if uid in unconfirmed else "accepted"
            for message, uid in zip(messages, uids, strict=True)
        }

    def create_folder(self, location: str, arguments: Fields) -> None:
        with self.session() as client:
            name = new_folder_name(
                client.list_folders(), str(arguments["name"]), self.policy
            )
            client.create_folder(name)

    def rename_folder(self, location: str, arguments: Fields) -> None:
        with self.session() as client:
            listing = client.list_folders()
            current = user_folder(
                client,
                listing,
                location,
                empty=bool(self.policy and self.policy.needs_text),
            )
            name = new_folder_name(listing, str(arguments["name"]), self.policy)
            client.rename_folder(current, name)

    def delete_folder(self, location: str, arguments: Fields) -> None:
        with self.session() as client:
            name = user_folder(client, client.list_folders(), location, empty=True)
            client.delete_folder(name)

    @contextmanager
    def drafts_session(
        self, location: str, *, writable: bool = False
    ) -> Iterator[IMAPClient]:
        with self.session() as client:
            name, _ = json.loads(location)
            if special_folder(client.list_folders(), b"\\drafts") != name:
                raise Unavailable()
            self.select(client, location, readonly=not writable)
            if writable:
                require_uidplus(client)
            yield client

    def list_drafts(self, location: str, arguments: Fields) -> Fields:
        # Reuse one authenticated session while resolving each draft on the page.
        with self.search_session():
            return super().list_drafts(location, arguments)

    def draft_ids(self, location: str, after: str, limit: int) -> tuple[list[str], str]:
        with self.drafts_session(location) as client:
            criteria = ["DRAFT", "UNDELETED"]
            if after:
                if (
                    not after.isascii()
                    or not after.isdigit()
                    or len(after) > 10
                    or int(after) < 1
                ):
                    raise Unavailable()
                criteria.extend(["UID", f"1:{int(after)}"])
            uids = sorted(client.search(criteria), reverse=True)
            return [str(uid) for uid in uids[:limit]], str(uids[limit]) if len(
                uids
            ) > limit else ""

    @staticmethod
    def draft_uid(client: IMAPClient, native: str) -> int:
        """The same UID and UIDVALIDITY identify immutable message contents."""
        uid = int(native)
        flags = {flag.lower() for flag in client.get_flags([uid]).get(uid, ())}
        if b"\\draft" not in flags or b"\\deleted" in flags:
            raise Unavailable()
        return uid

    def draft_bytes(self, location: str, native: str) -> bytes:
        with self.drafts_session(location) as client:
            uid = self.draft_uid(client, native)
            size = client.fetch([uid], [b"RFC822.SIZE"]).get(uid)
            if not size:
                raise Unavailable()
            if size[b"RFC822.SIZE"] > MAIL_SIZE_LIMIT:
                raise HubError("The draft exceeds the 40 MiB read limit.", 413)
            item = client.fetch([uid], [b"BODY.PEEK[]"]).get(uid)
            if not item:
                raise Unavailable()
            return item[b"BODY[]"]

    def store_draft(
        self, location: str, mail: EmailMessage, previous: str | None
    ) -> tuple[str, bool]:
        name, epoch = json.loads(location)
        payload = mail.as_bytes(policy=policy.SMTP)
        if len(payload) > MAIL_SIZE_LIMIT:
            raise ProviderRejected("The draft exceeds the 40 MiB limit.", 413)
        with self.drafts_session(location, writable=True) as client:
            old_uid = self.draft_uid(client, previous) if previous is not None else None
            # A failed APPEND must leave the previous draft intact.
            native = append_draft(client, name, epoch, payload)
            cleanup_failed = old_uid is not None and not cleanup_draft(client, old_uid)
            return native, cleanup_failed

    def remove_draft(self, location: str, native: str) -> None:
        with self.drafts_session(location, writable=True) as client:
            remove_uids(client, [self.draft_uid(client, native)])

    def submit_draft(
        self, location: str, native: str, mail: EmailMessage, recipients: list[str]
    ) -> Fields | None:
        with self.drafts_session(location, writable=True) as client:
            uid = self.draft_uid(client, native)
            result = self.transmit(mail, recipients)
            if result and result.get("partial"):
                return result
            if not cleanup_draft(client, uid):
                return {"partial": True, "sent": True, "cleanup_failed": True}
            return result

    def transmit(
        self, mail: EmailMessage, recipients: list[str], original: Message | None = None
    ) -> Fields | None:
        if "Date" not in mail:
            mail["Date"] = formatdate(usegmt=True)
        if "Bcc" in mail:
            del mail["Bcc"]
        secret = unseal(self.channel.credentials)
        try:
            with smtplib.SMTP_SSL(
                self.smtp_host, 465, timeout=25, context=ssl.create_default_context()
            ) as smtp:
                if "refresh_token" in secret:
                    token = self.oauth.access_token(self.channel)
                    # SMTP.auth does not send EHLO automatically, unlike login().
                    smtp.ehlo_or_helo_if_needed()
                    smtp.auth(
                        "XOAUTH2",
                        lambda challenge=None: (
                            ""
                            if challenge
                            else f"user={self.channel.identity}\x01auth=Bearer {token}\x01\x01"
                        ),
                    )
                else:
                    smtp.login(self.channel.identity, str(secret["password"]))
                refused = smtp.sendmail(
                    self.channel.identity, recipients, mail.as_bytes(policy=policy.SMTP)
                )
                if refused:
                    return {
                        "partial": True,
                        "sent": True,
                        "accepted_count": len(set(recipients) - refused.keys()),
                        "rejected_count": len(refused),
                    }
                return None
        except (
            smtplib.SMTPRecipientsRefused,
            smtplib.SMTPSenderRefused,
            smtplib.SMTPAuthenticationError,
            smtplib.SMTPDataError,
        ) as exc:
            logging.getLogger(__name__).warning(
                "%s SMTP rejected delivery (%s, code %s)",
                self.id,
                type(exc).__name__,
                getattr(exc, "smtp_code", None),
            )
            raise ProviderRejected(
                f"The SMTP server rejected the outgoing email for {self.label}.", 502
            ) from None
        except smtplib.SMTPException as exc:
            raise SourceFailure("SMTP") from exc

    def changes(self, location: str, cursor: str) -> ChangePage:
        with self.session() as client:
            try:
                folder = self.select(client, location)
            except Unavailable as exc:
                raise UpdateGap(cursor) from exc
            next_uid = folder[b"UIDNEXT"]
            if not cursor or int(cursor) >= next_uid:
                return ChangePage(str(next_uid), watermark=next_uid - 1)
            upper = min(next_uid, int(cursor) + 100)
            ids = client.search(["UID", f"{cursor}:{upper - 1}"])
            return ChangePage(
                str(upper),
                {
                    native_key(location, uid): uid
                    for uid in ids
                    if int(cursor) <= uid < upper
                },
            )


class MailRuConnector(ImapMailbox):
    id = "mailru"
    label = "Mail.ru"
    imap_host = "imap.mail.ru"
    smtp_host = "smtp.mail.ru"
    registration_url = MAIL_APP_REGISTRATION
    oauth = MailRuOAuth(
        id,
        label,
        "openid email mail.imap offline_access",
        mailru_endpoints,
        "email",
        basic_auth=True,
        required_scope="mail.imap",
        prompt="consent",
    )

    @staticmethod
    def folder_statuses(
        client: IMAPClient, names: list[str]
    ) -> Iterator[tuple[str, int, int]]:
        """Read UIDVALIDITY and MESSAGES before selecting any folder on this connection."""
        # IMAPClient exposes only synchronous STATUS. Use its folder quoting and
        # imaplib's tagged commands here so a batch needs a single network round trip.
        connection = client._imap
        for group in batched(names, 16):
            tags = [
                connection._command(
                    "STATUS", client._normalise_folder(name), "(UIDVALIDITY MESSAGES)"
                )
                for name in group
            ]
            for tag in tags:
                status, _ = connection._command_complete("STATUS", tag)
                if status != "OK":
                    raise HubError(
                        f"Mail.ru rejected IMAP STATUS ({status}). The folder list is incomplete.",
                        502,
                    )
            _, raw = connection.response("STATUS")
            yield from MailRuConnector.parse_status_batch(group, parse_response(raw))

    @staticmethod
    def parse_status_batch(
        names: tuple[str, ...], replies: tuple[object, ...]
    ) -> Iterator[tuple[str, int, int]]:
        """Accept a complete, unambiguous response to one STATUS batch."""
        # Untagged replies are matched by name, never by their position in the batch.
        remaining = set(names)
        if len(replies) != 2 * len(names):
            raise HubError(
                f"Mail.ru returned {len(replies)} STATUS entries for {len(names)} folders.",
                502,
            )
        for name, fields in batched(replies, 2):
            label = decode_folder(name) if isinstance(name, bytes) else str(name)
            if (
                label not in remaining
                or not isinstance(fields, tuple)
                or len(fields) % 2
            ):
                raise HubError(
                    "Mail.ru returned a duplicate, unknown or invalid STATUS entry.",
                    502,
                )
            remaining.remove(label)
            counts = {
                field.upper(): number
                for field, number in batched(fields, 2)
                if isinstance(field, bytes)
            }
            epoch = counts.get(b"UIDVALIDITY")
            messages = counts.get(b"MESSAGES")
            if not isinstance(epoch, int) or not isinstance(messages, int):
                raise HubError(
                    "Incomplete response from Mail.ru to STATUS (UIDVALIDITY MESSAGES).", 502
                )
            yield label, epoch, messages


class YandexConnector(ImapMailbox):
    id = "yandex"
    label = "Yandex Mail"
    imap_host = "imap.yandex.ru"
    smtp_host = "smtp.yandex.ru"
    oauth = MailOAuth(
        id,
        label,
        "mail:imap_full mail:smtp login:email",
        OAuthEndpoints(
            "https://oauth.yandex.ru/authorize",
            "https://oauth.yandex.ru/token",
            "https://login.yandex.ru/info?format=json",
        ),
        "default_email",
        required_scope="mail:imap_full",
        profile_scheme="OAuth",
    )

    def available_actions(self) -> tuple[Action, ...]:
        actions = super().available_actions()
        if not actions:
            return ()
        scope = unseal(self.channel.credentials).get("scope")
        if isinstance(scope, str) and "mail:smtp" not in scope.split():
            smtp = (
                REPLY,
                REPLY_FILES,
                REPLY_ALL,
                SEND_MAIL,
                SEND_FILES,
                FORWARD_MAIL,
                DRAFT_SEND,
            )
            return tuple(action for action in actions if action not in smtp)
        return actions
