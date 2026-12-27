from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.app.interfaces.sources.connector import ConnectionMethod, Connector
from api.app.interfaces.sources.registry import CONNECTORS, owner_source
from api.app.models.contracts import Fields
from api.app.models.db.generated import Position, Source
from api.app.models.errors import Unavailable
from api.app.services.observation import configure_observation


def describe_method(connector: type[Connector], method: ConnectionMethod) -> Fields:
    schema = method.form.for_installation().model_json_schema()
    return {
        "id": method.id,
        "label": method.label,
        "available": connector.configured(method.id),
        "redirect": method.redirect,
        "fields": [
            {
                "name": name,
                "label": field["title"],
                "required": name in schema.get("required", []),
                "type": field.get("format", "text"),
            }
            for name, field in schema["properties"].items()
        ],
    }


def catalog() -> list[Fields]:
    return [
        {
            "id": cls.id,
            "label": cls.label,
            "family": cls.family,
            "methods": [describe_method(cls, m) for m in cls.methods],
            "actions": [a.description for a in cls.actions],
            "events": list(cls.events),
        }
        for cls in CONNECTORS.values()
    ]


async def owned_source(db: AsyncSession, owner_id: int, identifier: UUID) -> Source:
    source = await db.scalar(
        select(Source).where(
            Source.id == identifier, Source.owner_id == owner_id, Source.active
        )
    )
    if source is None:
        raise Unavailable()
    return source


async def scopes(db: AsyncSession, source: Source, owner_id: int) -> Fields:
    connector = owner_source(source, owner_id)
    watching = set(
        await db.scalars(
            select(Position.location).where(
                Position.channel_id == source.id, Position.owner_after.is_not(None)
            )
        )
    )
    names = await run_in_threadpool(connector.owner_locations)
    names.update({place: place for place in sorted(watching - names.keys())})
    return {
        "locations": [
            {
                "location": place,
                "label": label,
                "watching": place in watching,
                "observable": bool(connector.events)
                and connector.allows_location(place),
            }
            for place, label in names.items()
        ],
        "events": list(connector.events),
    }


async def observe(
    db: AsyncSession, source: Source, location: str, enabled: bool
) -> None:
    await configure_observation(db, source, location, enabled)
    await db.commit()
