"""Download one DataHub attachment into a new local file using the service token."""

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
        raise ValueError("DATAHUB_URL must contain only the server origin and optional port.")
    if url.scheme == "https":
        return HTTPSConnection(url.hostname, url.port, timeout=180)
    if url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"):
        return HTTPConnection(url.hostname, url.port, timeout=180)
    raise ValueError("Remote DataHub servers require HTTPS.")


def save_verified(response: HTTPResponse, destination: Path) -> int:
    """Publish a private file without replacing an existing destination."""
    if response.status != 200:
        raise ValueError(f"Attachment download rejected with HTTP {response.status}.")
    length = response.getheader("Content-Length", "")
    if not length.isdecimal():
        raise ValueError("DataHub did not confirm the attachment size.")
    expected = int(length)
    checksum = hashlib.sha256()
    with NamedTemporaryFile(dir=destination.parent) as staging:
        while block := response.read(128 * 1024):
            staging.write(block)
            checksum.update(block)
        received = staging.tell()
        if received != expected:
            raise ValueError(f"Received {received} of {expected} bytes.")
        digest = base64.b64encode(checksum.digest()).decode("ascii")
        if response.getheader("Content-Digest") != f"sha-256=:{digest}:":
            raise ValueError("Attachment SHA-256 verification failed.")
        staging.flush()
        os.link(staging.name, destination)
    return received


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("download_path", help="download_path from messages_get")
    parser.add_argument("destination", type=Path, help="Path to a new file")
    args = parser.parse_args()
    token = os.environ.get("DATAHUB_TOKEN")
    if not token or not token.isascii() or not token.isprintable():
        parser.error("Set DATAHUB_TOKEN to your service token.")
    if not re.fullmatch(
        r"/v1/messages/[a-f0-9-]{36}/attachments/[a-z0-9_]+", args.download_path
    ):
        parser.error("Expected a relative DataHub attachment download_path.")
    if args.destination.exists():
        parser.error("The destination file already exists.")
    origin = os.environ.get("DATAHUB_URL", "http://localhost:8780")
    try:
        with closing(hub_connection(origin)) as client:
            client.request(
                "GET", args.download_path, headers={"Authorization": f"Bearer {token}"}
            )
            with client.getresponse() as response:
                size = save_verified(response, args.destination)
    except (OSError, HTTPException, ValueError) as exc:
        parser.exit(1, f"Could not download the attachment. {exc}\n")
    print(f"Saved {size} bytes. SHA-256 verified.")


if __name__ == "__main__":
    main()
