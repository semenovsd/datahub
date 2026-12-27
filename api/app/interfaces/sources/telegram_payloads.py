"""TDLib 1.8.72 payloads shared by the Telegram connector and its session owner."""

import hashlib
import hmac
import json
import time
from uuid import UUID, uuid4

from api.app import config
from api.app.models.contracts import Fields
from api.app.models.errors import HubError
from api.app.models.telegram import DraftState


def draft_version(source: UUID, chat: int, draft: Fields | None) -> str | None:
    if draft is None:
        return None
    snapshot = json.dumps(
        [str(source), chat, draft], sort_keys=True, separators=(",", ":")
    )
    return hmac.new(
        config.CHANNEL_KEY.encode(), snapshot.encode(), hashlib.sha256
    ).hexdigest()


def draft_state(source: UUID, chat: int, draft: Fields | None) -> DraftState:
    if draft is None:
        return DraftState(exists=False, editable=False)
    # A quoted reply, paid post or media draft must not silently turn into a text.
    content = draft.get("content")
    if (
        not isinstance(content, dict)
        or content.get("@type") != "draftMessageContentText"
        or draft.get("reply_to")
        or draft.get("suggested_post_info")
        or draft.get("effect_id") not in (None, 0, "0")
    ):
        return DraftState(exists=True, editable=False)
    formatted = content.get("text")
    if not isinstance(formatted, dict) or not isinstance(formatted.get("text"), str):
        raise HubError("Telegram вернул некорректный текст черновика.", 502)
    return DraftState(
        exists=True,
        editable=True,
        version=draft_version(source, chat, draft),
        text=formatted["text"],
    )


def text_draft(text: str) -> Fields:
    return {
        "@type": "draftMessage",
        "date": int(time.time()),
        "content": {
            "@type": "draftMessageContentText",
            "text": {"@type": "formattedText", "text": text},
        },
    }


def media_payload(location: str, arguments: Fields) -> Fields:
    # Only inputFileGenerated is allowed. The observer receives the bytes through
    # the encrypted call, and never opens a caller-supplied path on disk.
    kind = str(arguments.get("kind", "document"))
    names = {
        "document": "Document",
        "photo": "Photo",
        "video": "Video",
        "audio": "Audio",
        "voice_note": "VoiceNote",
    }
    media: Fields = {
        "@type": "input" + names[kind],
        kind: {
            "@type": "inputFileGenerated",
            "original_path": arguments["filename"],
            "conversion": f"datahub:{uuid4()}",
        },
    }
    if kind == "document":
        media["disable_content_type_detection"] = True
    if kind in ("photo", "video"):
        media.update(width=arguments["width"], height=arguments["height"])
    if kind in ("video", "audio", "voice_note"):
        media["duration"] = arguments["duration"]
    return {
        "chat_id": int(location),
        "input_message_content": {
            "@type": "inputMessage" + names[kind],
            kind: media,
            "caption": {"@type": "formattedText", "text": arguments.get("text", "")},
        },
        "file_base64": arguments["file_base64"],
        "upload_kind": kind,
    }
