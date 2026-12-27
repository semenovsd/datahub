"""IMAP wire details for the shared mailbox connector. All message IDs are UIDs."""

import imaplib
import json
import re
from collections.abc import Mapping

from imapclient import IMAPClient
from imapclient.response_types import BodyData

from api.app.interfaces.sources.base import SourceFailure, native_key
from api.app.models.errors import HubError, ProviderRejected, Unavailable
from api.app.models.policies import AccessPolicy


def message_flags(fields: Mapping[bytes, object]) -> set[bytes]:
    flags = fields.get(b"FLAGS")
    if not isinstance(flags, tuple) or not all(
        isinstance(flag, bytes) for flag in flags
    ):
        raise SourceFailure("IMAP FETCH FLAGS")
    return {flag.lower() for flag in flags}


def _named(parameters: object, key: bytes) -> bool:
    # RFC 2231 allows a name to be split into filename*0*, filename*1*, ...
    return isinstance(parameters, tuple) and any(
        isinstance(name, bytes) and name.lower().split(b"*", 1)[0] == key
        for name in parameters[::2]
    )


def attachment_present(structure: object) -> bool:
    """Read IMAPClient BodyData without downloading bodies or changing Seen."""
    if not isinstance(structure, tuple) or len(structure) < 2:
        raise SourceFailure("IMAP BODYSTRUCTURE")
    # IMAPClient wraps multipart parts but leaves embedded RFC822 bodies raw.
    if isinstance(structure[0], tuple):
        structure = BodyData.create(structure)
    if isinstance(structure[0], list):
        return any(attachment_present(part) for part in structure[0])
    if (
        len(structure) < 7
        or not isinstance(structure[0], bytes)
        or not isinstance(structure[1], bytes)
    ):
        raise SourceFailure("IMAP BODYSTRUCTURE")
    if _named(structure[2], b"name"):
        return True
    # RFC 3501 section 7.4.2: disposition follows the per-type fields and MD5.
    kind = structure[0].lower()
    index = 8
    if kind == b"text":
        index = 9
    elif kind == b"message" and structure[1].lower() == b"rfc822":
        index = 11
    if len(structure) > index and isinstance(structure[index], tuple):
        disposition = structure[index]
        if len(disposition) != 2 or not isinstance(disposition[0], bytes):
            raise SourceFailure("IMAP BODYSTRUCTURE DISPOSITION")
        if disposition[0].lower() == b"attachment" or _named(
            disposition[1], b"filename"
        ):
            return True
    if index == 11 and len(structure) > 8:
        return attachment_present(structure[8])
    return False


FLAG_CHANGES = {
    "mark_read": (b"\\Seen", True),
    "mark_unread": (b"\\Seen", False),
    "flag": (b"\\Flagged", True),
    "unflag": (b"\\Flagged", False),
}


def change_flags(client: IMAPClient, operation: str, uids: list[int]) -> set[int]:
    """Apply a flag delta and return UIDs whose new state could not be confirmed."""
    flag, enabled = FLAG_CHANGES[operation]
    store = client.add_flags if enabled else client.remove_flags
    store(uids, [flag], silent=True)
    # UID STORE may return OK even for UIDs that disappeared. Verify the effect.
    flags = client.get_flags(uids)
    return {
        uid
        for uid in uids
        if (
            uid not in flags
            or (flag.lower() in {f.lower() for f in flags[uid]}) != enabled
        )
    }


def validate_message_set(client: IMAPClient, uids: list[int]) -> None:
    requested = set(uids)
    if (
        not requested
        or len(requested) != len(uids)
        or requested - client.get_flags(uids).keys()
    ):
        raise Unavailable()


type Listing = list[tuple[tuple[bytes, ...], bytes | None, str]]


def special_folder(listing: Listing, role: bytes) -> str:
    """Only trust one explicitly advertised special-use mailbox, never a guessed name."""
    names = [name for flags, _, name in listing if role in {f.lower() for f in flags}]
    if len(names) != 1:
        raise ProviderRejected("The mail server could not identify the system folder.", 409)
    return names[0]


def require_current(client: IMAPClient, location: str) -> tuple[str, int]:
    name, epoch = json.loads(location)
    status = client.folder_status(name, [b"UIDVALIDITY", b"MESSAGES"])
    if epoch != status[b"UIDVALIDITY"]:
        raise Unavailable()
    return name, status[b"MESSAGES"]


def user_folder(
    client: IMAPClient, listing: Listing, location: str, *, empty: bool
) -> str:
    """Never rename/delete special folders, their ancestors or non-empty trees."""
    name, count = require_current(client, location)
    if name.casefold() == "inbox" or (empty and count):
        raise Unavailable()
    for flags, delimiter, folder in listing:
        if folder != name:
            continue
        ordinary = {
            b"\\hasnochildren",
            b"\\marked",
            b"\\unmarked",
            b"\\subscribed",
            b"\\noinferiors",
        }
        if {f.lower() for f in flags} - ordinary:
            raise Unavailable()
        if delimiter:
            prefix = name + delimiter.decode("ascii")
            if any(other.startswith(prefix) for _, _, other in listing):
                raise Unavailable()
        return name
    raise Unavailable()


def new_folder_name(listing: Listing, name: str, policy: AccessPolicy | None) -> str:
    """Keep creation and renaming to a single new top-level folder."""
    if policy is not None and not policy.permits_location(native_key(name, 0)):
        raise Unavailable()
    if any(c in name for c in ("%", "*")) or name.casefold() == "inbox":
        raise Unavailable()
    for _, delimiter, current in listing:
        if current.casefold() == name.casefold() or (
            delimiter and delimiter.decode("ascii") in name
        ):
            raise ProviderRejected("Specify a unique top-level folder name.", 409)
    return name


def transfer_target(
    client: IMAPClient,
    operation: str,
    source: str,
    destination: str | None,
    policy: AccessPolicy | None,
) -> str:
    listing = client.list_folders()
    if operation in {"move", "copy"}:
        if destination is None:
            raise Unavailable()
        name, _ = require_current(client, destination)
    else:
        if operation in {"restore", "not_spam"}:
            role = b"\\trash" if operation == "restore" else b"\\junk"
            if special_folder(listing, role) != source:
                raise Unavailable()
            name = "INBOX"
        else:
            roles = {"archive": b"\\archive", "spam": b"\\junk", "trash": b"\\trash"}
            name = special_folder(listing, roles[operation])
        epoch = client.folder_status(name, [b"UIDVALIDITY"])[b"UIDVALIDITY"]
        destination = native_key(name, epoch)
    if name == source or (
        policy is not None and not policy.permits_location(destination)
    ):
        raise Unavailable()
    for flags, _, folder in listing:
        if folder in (name, source) and b"\\drafts" in {f.lower() for f in flags}:
            raise Unavailable()
    return name


def require_uidplus(client: IMAPClient) -> None:
    if not client.has_capability("UIDPLUS"):
        raise ProviderRejected("Deleting individual messages requires IMAP UIDPLUS.", 409)


def remove_uids(client: IMAPClient, uids: list[int]) -> None:
    """A plain EXPUNGE could delete unrelated messages flagged by another client."""
    require_uidplus(client)
    client.delete_messages(uids, silent=True)
    client.uid_expunge(uids)
    if set(uids).intersection(client.get_flags(uids)):
        raise SourceFailure("IMAP UID EXPUNGE")


def cleanup_draft(client: IMAPClient, uid: int) -> bool:
    """A cleanup failure does not invalidate a confirmed APPEND or SMTP submission."""
    try:
        remove_uids(client, [uid])
    except (HubError, imaplib.IMAP4.error, OSError):
        return False
    return True


def append_draft(client: IMAPClient, folder: str, epoch: int, payload: bytes) -> str:
    require_uidplus(client)
    response = client.append(folder, payload, flags=[b"\\Draft", b"\\Seen"])
    match = re.search(rb"\[APPENDUID (\d+) (\d+)\]", response, re.IGNORECASE)
    if not match or int(match[1]) != epoch:
        # Never infer the new UID from UIDNEXT: another client may have appended.
        raise SourceFailure("IMAP APPENDUID")
    uid = int(match[2])
    flags = client.get_flags([uid]).get(uid, ())
    if b"\\draft" not in {flag.lower() for flag in flags}:
        raise SourceFailure("IMAP APPEND FLAGS")
    return str(uid)
