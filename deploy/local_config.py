"""Create a local-only Compose configuration without overwriting existing credentials."""

import base64
import os
import secrets
from pathlib import Path

if __name__ == "__main__":
    path = Path(__file__).resolve().parent.parent / ".env"
    os.umask(0o077)
    with path.open("x") as stream:
        stream.write(
            "PUBLIC_URL=http://localhost:8780\nTLS_MODE=local\nHTTP_BIND=127.0.0.1:8780\n"
            "HTTPS_BIND=127.0.0.1:8443\nDOMAIN=localhost\n"
            f"POSTGRES_PASSWORD={secrets.token_hex(32)}\nBROKER_PASSWORD={secrets.token_hex(32)}\n"
            f"DJANGO_SECRET_KEY={secrets.token_urlsafe(64)}\n"
            f"CHANNEL_KEY={base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}\n"
            "MAILRU_CLIENT_ID=\nMAILRU_CLIENT_SECRET=\n"
            "GMAIL_CLIENT_ID=\nGMAIL_CLIENT_SECRET=\nYANDEX_CLIENT_ID=\nYANDEX_CLIENT_SECRET=\n"
            "TELEGRAM_API_ID=\nTELEGRAM_API_HASH=\nTELEGRAM_APPROVED_CHATS=\n"
            "TELEGRAM_ALL_CHATS=\n"
        )
