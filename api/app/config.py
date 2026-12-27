import os
from datetime import UTC, datetime
from urllib.parse import urlsplit

PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")
origin = urlsplit(PUBLIC_URL)
LOCAL = (
    origin.scheme == "http"
    and origin.hostname == "localhost"
    and PUBLIC_URL == f"http://{origin.netloc}"
    and origin.username is None
    and os.environ.get("TLS_MODE") == "local"
)
if not LOCAL and PUBLIC_URL != f"https://{origin.hostname}":
    raise ValueError("PUBLIC_URL must be an HTTPS origin")
CHANNEL_KEY = os.environ["CHANNEL_KEY"]


def now() -> datetime:
    return datetime.now(UTC)
