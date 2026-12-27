"""Provider-owned mail drafts identified by sealed, version-specific references."""

import hashlib
from abc import ABC, abstractmethod
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses

from cryptography.fernet import InvalidToken

from api.app.interfaces.sources.base import (
    attach_uploads,
    outgoing,
    parse_email,
    recipient_headers,
)
from api.app.models.contracts import Fields
from api.app.models.db.generated import Source
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.policies import AccessPolicy
from api.app.services.security import seal, unseal


def draft_headers(mail: EmailMessage) -> dict[str, list[str]]:
    return {
        name: [addr for _, addr in getaddresses(mail.get_all(name, []))]
        for name in ("to", "cc", "bcc")
    }


def replace_draft_body(mail: EmailMessage, arguments: Fields) -> None:
    """Keep existing MIME attachments when the caller only changes the text."""
    previous = (
        list(mail.iter_attachments()) if arguments.get("attachments") is None else []
    )
    if arguments.get("text") is None:
        # Replace only explicit files at the mixed envelope level. Alternative
        # bodies and related inline resources must keep their original MIME tree.
        if mail.get_content_type() == "multipart/mixed":
            mail.set_payload(
                [part for part in mail.iter_parts() if not part.is_attachment()]
            )
        if any(
            part.is_attachment()
            or (
                part.get_filename()
                and not part.get("Content-ID")
                and part.get_content_disposition() != "inline"
            )
            for part in mail.walk()
        ):
            raise ProviderRejected(
                "Нельзя заменить вложенные файлы без изменения тела письма.", 409
            )
        attach_uploads(mail, arguments)
        return
    mail.clear_content()
    mail.set_content(str(arguments["text"]))
    if previous:
        mail.make_mixed()
        for part in previous:
            mail.attach(part)
    attach_uploads(mail, arguments)


class MailDrafts(ABC):
    """The connector resolves a native draft only in its real Drafts location."""

    channel: Source
    policy: AccessPolicy | None

    @abstractmethod
    def draft_ids(
        self, location: str, after: str, limit: int
    ) -> tuple[list[str], str]: ...

    @abstractmethod
    def draft_bytes(self, location: str, native: str) -> bytes: ...

    @abstractmethod
    def store_draft(
        self, location: str, mail: EmailMessage, previous: str | None
    ) -> tuple[str, bool]:
        """The new native identifier, and whether cleanup of the old version failed."""
        ...

    @abstractmethod
    def remove_draft(self, location: str, native: str) -> None: ...

    @abstractmethod
    def submit_draft(
        self, location: str, native: str, mail: EmailMessage, recipients: list[str]
    ) -> Fields | None: ...

    def _draft_ref(self, location: str, native: str, raw: bytes) -> str:
        return seal(
            {
                "draft": native,
                "source": str(self.channel.id),
                "location": location,
                "version": hashlib.sha256(raw).hexdigest(),
            }
        )

    def _current_draft(self, location: str, arguments: Fields) -> tuple[str, bytes]:
        if self.policy and (
            self.policy.needs_text or not self.policy.permits_location(location)
        ):
            raise Unavailable()
        try:
            ref = unseal(str(arguments["draft_ref"]))
        except InvalidToken as exc:
            raise Unavailable() from exc
        native = ref.get("draft")
        if (
            not isinstance(native, str)
            or ref.get("source") != str(self.channel.id)
            or ref.get("location") != location
        ):
            raise Unavailable()
        raw = self.draft_bytes(location, native)
        if hashlib.sha256(raw).hexdigest() != ref.get("version"):
            raise ProviderRejected("Черновик изменился. Запросите его заново.", 409)
        return native, raw

    def list_drafts(self, location: str, arguments: Fields) -> Fields:
        source = str(self.channel.id)
        position = ""
        if arguments["after"]:
            try:
                cursor = unseal(str(arguments["after"]))
            except InvalidToken as exc:
                raise Unavailable() from exc
            if (
                cursor.get("source") != source
                or cursor.get("location") != location
                or not isinstance(cursor.get("draft_page"), str)
            ):
                raise Unavailable()
            position = cursor["draft_page"]
        ids, after = self.draft_ids(location, position, int(arguments["limit"]))
        drafts = []
        for native in ids:
            raw = self.draft_bytes(location, native)
            mail = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
            drafts.append(
                {
                    "draft_ref": self._draft_ref(location, native, raw),
                    "subject": str(mail.get("Subject", "")),
                }
            )
        following = (
            seal({"source": source, "location": location, "draft_page": after})
            if after
            else None
        )
        return {"drafts": drafts, "next_after": following}

    def get_draft(self, location: str, arguments: Fields) -> Fields:
        native, raw = self._current_draft(location, arguments)
        mail = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        parsed = parse_email(native, {location}, raw, True)
        offset = int(arguments["offset"])
        end = offset + int(arguments["length"])
        return {
            "draft_ref": arguments["draft_ref"],
            "subject": parsed.subject,
            **draft_headers(mail),
            "text": parsed.body[offset:end],
            "next_offset": end if len(parsed.body) > end else None,
            "filenames": [a.filename for a in parsed.attachments],
        }

    def save_draft(self, location: str, arguments: Fields) -> Fields:
        if "draft_ref" in arguments:
            previous, mail, _ = self.checked_draft(location, arguments, updating=True)
        else:
            previous = None
            headers = recipient_headers(None, arguments, draft=True)
            mail, _ = outgoing(self.channel, None, arguments, headers=headers)
        native, cleanup_failed = self.store_draft(location, mail, previous)
        # Providers may normalize the raw MIME when saving it.
        try:
            raw = self.draft_bytes(location, native)
        except (HubError, OSError):
            return {"partial": True, "saved": True, "cleanup_failed": cleanup_failed}
        result = {"draft_ref": self._draft_ref(location, native, raw)}
        if cleanup_failed:
            result.update(partial=True, cleanup_failed=True)
        return result

    def delete_draft(self, location: str, arguments: Fields) -> None:
        native, _ = self._current_draft(location, arguments)
        self.remove_draft(location, native)

    def checked_draft(
        self, location: str, arguments: Fields, *, updating: bool = False
    ) -> tuple[str, EmailMessage, list[str]]:
        native, raw = self._current_draft(location, arguments)
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        if not isinstance(mail, EmailMessage) or mail.defects:
            raise Unavailable()
        # Never let provider-specific alternate recipient headers bypass the grant.
        if any(name.lower().startswith("resent-") for name in mail):
            raise Unavailable()
        for name in ("From", "To", "Cc", "Bcc"):
            fields = mail.get_all(name, [])
            if len(fields) > 1 or any(h.defects for h in fields):
                raise Unavailable()
        current = draft_headers(mail)
        if updating:
            for name in current:
                if arguments.get(name) is not None:
                    current[name] = arguments[name]
            if arguments.get("subject") is not None:
                del mail["Subject"]
                mail["Subject"] = str(arguments["subject"])
            if (
                arguments.get("text") is not None
                or arguments.get("attachments") is not None
            ):
                replace_draft_body(mail, arguments)
        headers = recipient_headers(None, current, draft=updating)
        for name in ("From", "Sender", "To", "Cc", "Bcc"):
            del mail[name]
        mail["From"] = self.channel.identity
        for name, group in headers.items():
            mail[name.title()] = ", ".join(group)
        return native, mail, [addr for group in headers.values() for addr in group]

    def send_draft(self, location: str, arguments: Fields) -> Fields | None:
        native, mail, recipients = self.checked_draft(location, arguments)
        return self.submit_draft(location, native, mail, recipients)
