from collections.abc import Mapping
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.app.models.db.generated import (
    Consumer,
    Grant,
    LocationRef,
    Source,
    SourcePolicy,
    Subscription,
)
from api.app.models.errors import HubError, Unavailable
from api.app.models.policies import AllowRule, Exclusions, PolicyDraft


async def load_policy(
    db: AsyncSession, consumer_id: UUID, source_id: UUID
) -> PolicyDraft:
    policy = await db.scalar(
        select(SourcePolicy).where(
            SourcePolicy.consumer_id == consumer_id, SourcePolicy.source_id == source_id
        )
    )
    if policy is None:
        return PolicyDraft()
    grants = await db.scalars(
        select(Grant).where(Grant.policy_id == policy.id).order_by(Grant.id)
    )
    return PolicyDraft(
        rules=tuple(
            AllowRule.model_validate(row, from_attributes=True) for row in grants
        ),
        exclusions=Exclusions.model_validate(policy.exclusions),
    )


async def remember_locations(
    db: AsyncSession, source_id: UUID, locations: Mapping[str, str]
) -> None:
    if locations:
        query = insert(LocationRef).values(
            [
                {
                    "id": uuid4(),
                    "channel_id": source_id,
                    "native": native,
                    "label": label,
                }
                for native, label in locations.items()
            ]
        )
        await db.execute(
            query.on_conflict_do_update(
                constraint="hub_location_identity", set_={"label": query.excluded.label}
            )
        )


async def replace_policy(
    db: AsyncSession,
    owner_id: int,
    consumer_id: UUID,
    source_id: UUID,
    expected_revision: int,
    draft: PolicyDraft,
    locations: Mapping[str, str],
    event_scopes: list[str],
) -> int:
    """Replace grants, close disallowed subscriptions and advance the revision in one transaction."""
    consumer = await db.scalar(
        select(Consumer)
        .where(
            Consumer.id == consumer_id,
            Consumer.owner_id == owner_id,
            Consumer.active,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    active_source_id = await db.scalar(
        select(Source.id)
        .where(
            Source.id == source_id,
            Source.owner_id == owner_id,
            Source.active,
        )
        .with_for_update()
    )
    if consumer is None or active_source_id is None:
        raise Unavailable()
    if consumer.revision != expected_revision:
        raise HubError(
            "Consumer permissions have changed. Refresh the page before saving.",
            409,
        )
    exclusions = draft.exclusions.model_dump(mode="json")
    policy_id = (
        await db.scalars(
            insert(SourcePolicy)
            .values(
                id=uuid4(),
                consumer_id=consumer.id,
                source_id=source_id,
                exclusions=exclusions,
            )
            .on_conflict_do_update(
                constraint="hub_consumer_source_policy", set_={"exclusions": exclusions}
            )
            .returning(SourcePolicy.id)
        )
    ).one()
    await db.execute(delete(Grant).where(Grant.policy_id == policy_id))
    db.add_all(
        [
            Grant(id=uuid4(), policy_id=policy_id, **rule.model_dump(mode="json"))
            for rule in draft.rules
        ]
    )
    await remember_locations(db, source_id, locations)
    await db.execute(
        update(Subscription)
        .where(
            Subscription.integration_id == consumer.id,
            Subscription.channel_id == source_id,
            Subscription.active,
            Subscription.location.not_in(event_scopes),
        )
        .values(active=False, secret="")
    )
    consumer.revision += 1
    return consumer.revision
