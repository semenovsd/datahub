import os
from collections.abc import AsyncIterator

from sqlalchemy import URL, create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

DATABASE_URL = URL.create(
    "postgresql+psycopg",
    username="datahub",
    password=os.environ["POSTGRES_PASSWORD"],
    host="postgres",
    database="datahub",
)
async_engine = create_async_engine(
    DATABASE_URL, pool_pre_ping=True, hide_parameters=True
)
sessions = async_sessionmaker(async_engine, expire_on_commit=False)
# Blocking provider SDKs and the Celery/TDLib processes own synchronous units of work.
provider_sessions = sessionmaker(
    create_engine(DATABASE_URL, pool_pre_ping=True, hide_parameters=True),
    expire_on_commit=False,
)


async def database() -> AsyncIterator[AsyncSession]:
    async with sessions() as session:
        yield session
