from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from api.app.models.db.generated import Source
from api.app.models.db.session import provider_sessions
from api.app.models.errors import Unavailable


def new_source(
    owner_id: int,
    provider: str,
    identity: str,
    credentials: str,
    *,
    status: str = "ready",
    can_trash: bool = False,
) -> Source:
    return Source(
        id=uuid4(),
        owner_id=owner_id,
        provider=provider,
        identity=identity,
        name=identity[: Source.name.type.length],
        active=True,
        status=status,
        can_trash=can_trash,
        credentials=credentials,
    )


def active_source(db: Session, source_id: UUID, *, lock: bool = False) -> Source:
    query = select(Source).where(Source.id == source_id, Source.active)
    if lock:
        query = query.with_for_update()
    source = db.scalar(query)
    if source is None:
        raise Unavailable()
    return source


def finish_cleanup(source_id: UUID) -> None:
    with provider_sessions.begin() as db:
        db.execute(
            update(Source)
            .where(
                Source.id == source_id, ~Source.active, Source.status == "disconnecting"
            )
            .values(credentials="", status="disconnected")
        )


def set_trash_capability(source_id: UUID, enabled: bool) -> None:
    with provider_sessions.begin() as db:
        db.execute(
            update(Source)
            .where(Source.id == source_id, Source.active)
            .values(can_trash=enabled)
        )


def set_watch_expiry(source_id: UUID, expiry: datetime | None) -> None:
    with provider_sessions.begin() as db:
        db.execute(
            update(Source)
            .where(Source.id == source_id, Source.active)
            .values(watch_until=expiry)
        )
