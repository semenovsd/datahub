"""Download one Data Hub attachment into a new local file using the service token."""

import argparse
import base64
import hashlib
import os
import re
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit


def hub_connection(origin: str) -> HTTPConnection:
    """Connect directly to the configured origin without following redirects."""
    url = urlsplit(origin)
    if (
        not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("DATAHUB_URL должен содержать только адрес сервера и порт.")
    if url.scheme == "https":
        return HTTPSConnection(url.hostname, url.port, timeout=180)
    if url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"):
        return HTTPConnection(url.hostname, url.port, timeout=180)
    raise ValueError("Для удалённого сервера Data Hub требуется HTTPS.")


def save_verified(response: HTTPResponse, destination: Path) -> int:
    """Publish a private file without replacing an existing destination."""
    if response.status != 200:
        raise ValueError(f"Скачивание вложения отклонено, HTTP {response.status}.")
    length = response.getheader("Content-Length", "")
    if not length.isdecimal():
        raise ValueError("Data Hub не подтвердил размер вложения.")
    expected = int(length)
    checksum = hashlib.sha256()
    with NamedTemporaryFile(dir=destination.parent) as staging:
        while block := response.read(128 * 1024):
            staging.write(block)
            checksum.update(block)
        received = staging.tell()
        if received != expected:
            raise ValueError(f"Получено {received} байт из {expected}.")
        digest = base64.b64encode(checksum.digest()).decode("ascii")
        if response.getheader("Content-Digest") != f"sha-256=:{digest}:":
            raise ValueError("Проверка SHA-256 вложения не пройдена.")
        staging.flush()
        os.link(staging.name, destination)
    return received


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("download_path", help="Поле download_path из messages_get")
    parser.add_argument("destination", type=Path, help="Путь к новому файлу")
    args = parser.parse_args()
    token = os.environ.get("DATAHUB_TOKEN")
    if not token or not token.isascii() or not token.isprintable():
        parser.error("Укажите сервисный токен в DATAHUB_TOKEN.")
    if not re.fullmatch(
        r"/v1/messages/[a-f0-9-]{36}/attachments/[a-z0-9_]+", args.download_path
    ):
        parser.error("Ожидается относительный download_path вложения Data Hub.")
    if args.destination.exists():
        parser.error("Файл назначения уже существует.")
    origin = os.environ.get("DATAHUB_URL", "http://localhost:8780")
    try:
        with closing(hub_connection(origin)) as client:
            client.request(
                "GET", args.download_path, headers={"Authorization": f"Bearer {token}"}
            )
            with client.getresponse() as response:
                size = save_verified(response, args.destination)
    except (OSError, HTTPException, ValueError) as exc:
        parser.exit(1, f"Не удалось скачать вложение. {exc}\n")
    print(f"Сохранено {size} байт. SHA-256 проверен.")


if __name__ == "__main__":
    main()
