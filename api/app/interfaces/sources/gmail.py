import base64
import json
import os
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage

import httpx

from api.app import config
from api.app.config import now
from api.app.interfaces.sources.base import (
    MAIL_SIZE_LIMIT,
    ChangePage,
    parse_email,
)
from api.app.interfaces.sources.connector import Action, UpdateGap, WebhookSource
from api.app.interfaces.sources.families import (
    DRAFT_ACTIONS,
    MailChange,
    MessageUpdates,
    OAuthMailConnector,
)
from api.app.interfaces.sources.source_oauth import MailOAuth, OAuthEndpoints
from api.app.models.contracts import Fields, Search
from api.app.models.db.sources import set_watch_expiry
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.mail import Destination, GmailMove
from api.app.models.messages import Message
from api.app.models.policies import CommandScope

ROOT = "https://gmail.googleapis.com/gmail/v1/users/me"


# Gmail returns the snippet and body data by default in full format. Request only
# headers and the MIME structure needed for authorization and attachment status.
def part_fields(depth: int) -> str:
    fields = "filename,headers"
    if depth:
        fields += f",parts({part_fields(depth - 1)})"
    return fields


MESSAGE_FIELDS = f"labelIds,internalDate,payload({part_fields(8)})"


def contains_attachment(part: Fields) -> bool:
    return (
        bool(part.get("filename"))
        or any(
            h["name"].lower() == "content-disposition"
            and h["value"].lower().startswith("attachment")
            for h in part.get("headers", [])
        )
        or any(contains_attachment(child) for child in part.get("parts", []))
    )


def encoded_message(mail: EmailMessage) -> Fields:
    return {"raw": base64.urlsafe_b64encode(mail.as_bytes(policy=policy.SMTP)).decode()}


class GmailConnector(MessageUpdates, OAuthMailConnector, WebhookSource):
    # Gmail has labels instead of physical folders. A move must explicitly
    # name its source because a message may belong to many permitted labels.
    actions = (
        *(
            a
            for a in OAuthMailConnector.actions
            if a.id not in {"mail.message.move", "mail.message.copy"}
        ),
        MailChange("move", "Change an email label", GmailMove),
        MailChange("label_add", "Add a label to an email", Destination),
        MailChange("label_remove", "Remove a label from an email", Destination),
    )
    id = "gmail"
    label = "Gmail"
    oauth = MailOAuth(
        id,
        label,
        "https://www.googleapis.com/auth/gmail.modify",
        OAuthEndpoints(
            "https://accounts.google.com/o/oauth2/v2/auth",
            "https://oauth2.googleapis.com/token",
            ROOT + "/profile",
            "https://oauth2.googleapis.com/revoke",
        ),
        "emailAddress",
        required_scope="https://www.googleapis.com/auth/gmail.modify",
        prompt="select_account consent",
        offline=True,
    )

    def request(
        self,
        path: str,
        params: dict[str, str] | None = None,
        payload: Fields | None = None,
        *,
        method: str | None = None,
    ) -> Fields:
        try:
            response = httpx.request(
                method or ("GET" if payload is None else "POST"),
                ROOT + path,
                params=params,
                json=payload,
                headers={
                    "Authorization": "Bearer " + self.oauth.access_token(self.channel)
                },
                timeout=25,
            )
        except httpx.RequestError as exc:
            raise HubError(f"Gmail did not confirm the request to {path}.", 502) from exc
        if response.status_code == 404:
            raise Unavailable()
        if 400 <= response.status_code < 500:
            raise ProviderRejected("Gmail rejected the request.", 403)
        if not response.is_success:
            raise HubError("Gmail rejected the request.", 502)
        if not response.content and (
            path in {"/stop", "/messages/batchModify"} or method == "DELETE"
        ):
            return {}
        try:
            body: object = response.json()
        except ValueError as exc:
            raise HubError(f"Gmail returned invalid JSON for {path}.", 502) from exc
        if not isinstance(body, dict):
            raise HubError(f"Gmail returned an invalid object for {path}.", 502)
        return body

    def locations(self) -> dict[str, str]:
        return {
            label["id"]: label["name"] for label in self.request("/labels")["labels"]
        }

    def search(
        self, location: str, cursor: str, filters: Search, senders: list[str]
    ) -> tuple[list[Message], str]:
        params = {"labelIds": location, "maxResults": "30"}
        if location in {"SPAM", "TRASH"}:
            params["includeSpamTrash"] = "true"
        if filters.query:
            params["q"] = chr(34) + filters.query.replace(chr(34), " ") + chr(34)
        if senders:
            params["q"] = (
                params.get("q", "")
                + " {"
                + " ".join("from:" + sender for sender in senders)
                + "}"
            ).strip()
        if filters.unread is not None:
            status = "is:unread" if filters.unread else "is:read"
            params["q"] = (params.get("q", "") + " " + status).strip()
        if filters.flagged is not None:
            flag = "is:starred" if filters.flagged else "-is:starred"
            params["q"] = (params.get("q", "") + " " + flag).strip()
        if cursor:
            params["pageToken"] = cursor
        page = self.request("/messages", params)
        messages = []
        for item in page.get("messages", []):
            try:
                messages.append(self.get(item["id"]))
            except Unavailable:
                continue
        return messages, page.get("nextPageToken", "")

    def get(self, native: str, body: bool = False) -> Message:
        if body:
            metadata = self.request(
                f"/messages/{native}", {"format": "metadata", "fields": "sizeEstimate"}
            )
            if metadata.get("sizeEstimate", 0) > MAIL_SIZE_LIMIT:
                raise HubError("The email exceeds the 40 MiB read limit.", 413)
        entry = self.request(
            f"/messages/{native}",
            {"format": "raw"} if body else {"format": "full", "fields": MESSAGE_FIELDS},
        )
        if body:
            raw = base64.urlsafe_b64decode(entry["raw"] + "===")
        else:
            raw = (
                b"".join(
                    (
                        h["name"] + ": " + " ".join(h["value"].splitlines()) + "\r\n"
                    ).encode()
                    for h in entry["payload"]["headers"]
                    if h["name"].lower()
                    in {"from", "reply-to", "subject", "message-id"}
                )
                + b"\r\n"
            )
        labels = set(entry.get("labelIds", []))
        return parse_email(
            native,
            labels,
            raw,
            body,
            int(entry["internalDate"]) // 1000,
            unread="UNREAD" in labels,
            flagged="STARRED" in labels,
            preferred_location=next(
                (tag for tag in ("TRASH", "SPAM") if tag in labels), None
            ),
            has_attachments=None if body else contains_attachment(entry["payload"]),
        )

    def trash(self, location: str, message: Message, arguments: Fields) -> None:
        if "DRAFT" in message.locations:
            raise Unavailable()
        if self.policy is not None and not self.policy.permits_location("TRASH"):
            raise Unavailable()
        self.request(f"/messages/{message.native}/trash", payload={})

    def transmit(
        self,
        mail: EmailMessage,
        recipients: list[str],
        original: Message | None = None,
    ) -> Fields:
        payload = encoded_message(mail)
        if original:
            payload["threadId"] = self.request(
                f"/messages/{original.native}", {"format": "minimal"}
            )["threadId"]
        result = self.request("/messages/send", payload=payload)
        return {"message_native": result["id"]}

    def message_scope(
        self, action: Action, message: Message, arguments: Fields
    ) -> CommandScope:
        required = {
            "mail.message.restore": "TRASH",
            "mail.message.not_spam": "SPAM",
            "mail.message.archive": "INBOX",
        }.get(action.id)
        if required:
            return CommandScope(location=required)
        return super().message_scope(action, message, arguments)

    def _user_label(self, label: str, *, empty: bool = False) -> None:
        data = self.request(f"/labels/{label}")
        if data.get("type") != "user" or (empty and data.get("messagesTotal") != 0):
            raise Unavailable()

    def batch_location(self, action: Action, location: str) -> str:
        # Gmail edits status labels by account-wide message IDs.
        if action.id in {
            "mail.message.mark_read",
            "mail.message.mark_unread",
            "mail.message.flag",
            "mail.message.unflag",
        }:
            return ""
        return location

    def change_messages(
        self,
        operation: str,
        location: str,
        messages: list[Message],
        destination: str | None,
    ) -> None:
        if any("DRAFT" in msg.locations for msg in messages):
            raise Unavailable()
        if destination:
            if destination != "INBOX" or operation != "move":
                self._user_label(destination)
            if operation == "move":
                if location == destination:
                    raise ProviderRejected(
                        "Source and destination labels are identical.", 409
                    )
                if location != "INBOX":
                    self._user_label(location)
                add, remove = [destination], [location]
            elif operation == "label_add":
                add, remove = [destination], []
            elif operation == "label_remove":
                add, remove = [], [destination]
            else:
                raise Unavailable()
        else:
            add, remove = {
                "mark_read": ([], ["UNREAD"]),
                "mark_unread": (["UNREAD"], []),
                "flag": (["STARRED"], []),
                "unflag": ([], ["STARRED"]),
                "archive": ([], ["INBOX"]),
                "restore": (["INBOX"], ["TRASH"]),
                "spam": (["SPAM"], ["INBOX"]),
                "not_spam": (["INBOX"], ["SPAM"]),
            }[operation]
        if self.policy and not all(
            self.policy.permits_location(label) for label in add + remove
        ):
            raise Unavailable()
        payload = {"addLabelIds": add, "removeLabelIds": remove}
        if len(messages) == 1:
            self.request(f"/messages/{messages[0].native}/modify", payload=payload)
        else:
            self.request(
                "/messages/batchModify",
                payload={**payload, "ids": [m.native for m in messages]},
            )

    @staticmethod
    def _folder_name(arguments: Fields) -> str:
        name = str(arguments["name"])
        if "/" in name:
            raise ProviderRejected("Use a label name without a nested path.", 409)
        return name

    def create_folder(self, location: str, arguments: Fields) -> None:
        self.request("/labels", payload={"name": self._folder_name(arguments)})

    def rename_folder(self, location: str, arguments: Fields) -> None:
        self._user_label(location, empty=bool(self.policy and self.policy.needs_text))
        self.request(
            f"/labels/{location}",
            method="PATCH",
            payload={"name": self._folder_name(arguments)},
        )

    def delete_folder(self, location: str, arguments: Fields) -> None:
        self._user_label(location, empty=True)
        self.request(f"/labels/{location}", method="DELETE")

    @staticmethod
    def _require_drafts(location: str) -> None:
        if location != "DRAFT":
            raise Unavailable()

    def supports_location(self, action: Action, location: str) -> bool:
        return action not in DRAFT_ACTIONS or location == "DRAFT"

    def draft_ids(self, location: str, after: str, limit: int) -> tuple[list[str], str]:
        self._require_drafts(location)
        params = {"maxResults": str(limit)}
        if after:
            params["pageToken"] = after
        page = self.request("/drafts", params)
        return [item["id"] for item in page.get("drafts", [])], page.get(
            "nextPageToken", ""
        )

    def draft_bytes(self, location: str, native: str) -> bytes:
        self._require_drafts(location)
        entry = self.request(f"/drafts/{native}", {"format": "raw"})["message"]
        if entry.get("sizeEstimate", 0) > MAIL_SIZE_LIMIT or len(entry["raw"]) > 4 * (
            (MAIL_SIZE_LIMIT + 2) // 3
        ):
            raise HubError("The draft exceeds the 40 MiB limit.", 413)
        return base64.urlsafe_b64decode(entry["raw"] + "===")

    def store_draft(
        self, location: str, mail: EmailMessage, previous: str | None
    ) -> tuple[str, bool]:
        self._require_drafts(location)
        payload = {"message": encoded_message(mail)}
        if previous:
            result = self.request(f"/drafts/{previous}", payload=payload, method="PUT")
        else:
            result = self.request("/drafts", payload=payload)
        return result["id"], False

    def remove_draft(self, location: str, native: str) -> None:
        self._require_drafts(location)
        self.request(f"/drafts/{native}", method="DELETE")

    def submit_draft(
        self, location: str, native: str, mail: EmailMessage, recipients: list[str]
    ) -> Fields:
        self._require_drafts(location)
        # Send the checked MIME, never an externally mutable draft by ID alone.
        result = self.request(
            "/drafts/send", payload={"id": native, "message": encoded_message(mail)}
        )
        return {"message_native": result["id"]}

    def changes(self, location: str, cursor: str) -> ChangePage:
        if not cursor:
            high = self.request("/profile")["historyId"]
            return ChangePage(high, watermark=int(high))
        start, page = json.loads(cursor) if cursor.startswith("[") else (cursor, "")
        params = {
            "startHistoryId": start,
            "historyTypes": "messageAdded",
            "maxResults": "100",
            "labelId": location,
        }
        if page:
            params["pageToken"] = page
        try:
            history = self.request("/history", params)
        except Unavailable as exc:
            raise UpdateGap("") from exc
        changes = {
            change["message"]["id"]: int(h["id"])
            for h in history.get("history", [])
            for change in h.get("messagesAdded", [])
        }
        next_page = history.get("nextPageToken")
        return ChangePage(
            json.dumps([start, next_page]) if next_page else history["historyId"],
            changes,
        )

    def maintain_watch(self, observed: bool) -> None:
        if not observed:
            if self.channel.watch_until and self.channel.watch_until > now():
                self.request("/stop", payload={})
            set_watch_expiry(self.channel.id, None)
            return
        topic = os.getenv("GMAIL_PUBSUB_TOPIC")
        if not topic or (
            self.channel.watch_until
            and self.channel.watch_until > now() + timedelta(days=1)
        ):
            return
        response = self.request("/watch", payload={"topicName": topic})
        expiration = int(response["expiration"]) / 1000
        set_watch_expiry(self.channel.id, datetime.fromtimestamp(expiration, UTC))

    @classmethod
    def webhook_identity(cls, authorization: str, payload: Fields) -> str:
        from google.auth.transport.requests import Request as GoogleRequest
        from google.oauth2.id_token import verify_oauth2_token

        account = os.getenv("GMAIL_PUSH_ACCOUNT")
        subscription = os.getenv("GMAIL_PUBSUB_SUBSCRIPTION")
        if (
            not account
            or not subscription
            or payload.get("subscription") != subscription
        ):
            raise HubError("Google Pub/Sub is not configured.", 403)
        try:
            scheme, token = authorization.split(" ", 1)
            if scheme.lower() != "bearer":
                raise ValueError("Missing bearer")
            claims = verify_oauth2_token(
                token, GoogleRequest(), config.PUBLIC_URL + "/hooks/" + cls.id
            )
            if (
                claims.get("email") != account
                or claims.get("email_verified") is not True
            ):
                raise HubError("Could not verify the Pub/Sub sender.", 403)
            signal = json.loads(
                base64.b64decode(payload["message"]["data"], validate=True)
            )
            email = signal["emailAddress"]
            if not isinstance(email, str) or not email:
                raise ValueError("Missing mailbox identity")
            return email
        except (ValueError, KeyError, TypeError) as exc:
            raise HubError("Invalid Pub/Sub notification.", 403) from exc
