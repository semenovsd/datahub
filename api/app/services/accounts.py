import base64
import gzip
import hashlib
import secrets
import unicodedata
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.config import now
from api.app.models.db.generated import Owner
from api.app.models.errors import HubError

ITERATIONS = 1_000_000


@cache
def common_passwords() -> frozenset[str]:
    """Use the same Django common-password list as the admin password validator."""
    with gzip.open(
        Path(__file__).parent / "passwords" / "common-passwords.txt.gz",
        "rt",
        encoding="utf-8",
    ) as words:
        return frozenset(word.strip() for word in words)


def password_hash(password: str) -> str:
    salt = secrets.token_urlsafe(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt}${base64.b64encode(hashed).decode()}"


def matches_password(password: str, encoded: str) -> bool:
    parts = encoded.split("$")
    if len(parts) == 4 and parts[0] in ("pbkdf2_sha256", "pbkdf2_sha1"):
        algorithm, rounds, salt, expected = parts
        hashed = hashlib.pbkdf2_hmac(
            algorithm.removeprefix("pbkdf2_"),
            password.encode(),
            salt.encode(),
            int(rounds),
        )
    elif len(parts) == 6 and parts[0] == "scrypt":
        _, work, salt, r, p, expected = parts
        hashed = hashlib.scrypt(
            password.encode(),
            salt=salt.encode(),
            n=int(work),
            r=int(r),
            p=int(p),
            maxmem=2**30,
        )
    else:
        return False
    return secrets.compare_digest(expected, base64.b64encode(hashed).decode())


async def sign_in(db: AsyncSession, username: str, password: str) -> Owner:
    user = await db.scalar(select(Owner).where(Owner.username == username))
    if user is None:
        await run_in_threadpool(password_hash, password)
    if (
        user is None
        or not user.is_active
        or not await run_in_threadpool(matches_password, password, user.password)
    ):
        raise HubError("Неверное имя пользователя или пароль.", 400)
    user.last_login = now()
    return user


async def register(
    db: AsyncSession, username: str, password: str, confirmation: str
) -> Owner:
    name = unicodedata.normalize("NFKC", username.strip())
    if (
        not name
        or len(name) > 150
        or not all(c.isalnum() or c in "@.+-_" for c in name)
    ):
        raise HubError("Укажите корректное имя пользователя.")
    if password != confirmation:
        raise HubError("Введённые пароли различаются.")
    if (
        len(password) < 8
        or SequenceMatcher(None, name.lower(), password.lower()).quick_ratio() >= 0.7
    ):
        raise HubError(
            "Используйте пароль из 8 или более символов, отличный от имени пользователя."
        )
    if password.lower().strip() in common_passwords():
        raise HubError("Этот пароль слишком распространён.")
    encoded = await run_in_threadpool(password_hash, password)
    user = await db.scalar(
        insert(Owner)
        .values(
            username=name,
            password=encoded,
            is_active=True,
            is_staff=False,
            is_superuser=False,
            date_joined=now(),
            last_login=now(),
            email="",
            first_name="",
            last_name="",
        )
        .on_conflict_do_nothing(index_elements=[Owner.username])
        .returning(Owner)
    )
    if user is None:
        raise HubError("Это имя пользователя уже занято.")
    return user
