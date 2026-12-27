import hashlib
import json
import secrets

from cryptography.fernet import Fernet

from api.app import config
from api.app.models.contracts import Fields


def seal(fields: Fields) -> str:
    return Fernet(config.CHANNEL_KEY).encrypt(json.dumps(fields).encode()).decode()


def unseal(encrypted: str, ttl: int | None = None) -> Fields:
    decoded = json.loads(
        Fernet(config.CHANNEL_KEY).decrypt(encrypted.encode(), ttl=ttl)
    )
    if not isinstance(decoded, dict):
        raise TypeError("Encrypted record must contain an object")
    return decoded


def random_token() -> str:
    return secrets.token_urlsafe(40)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()
