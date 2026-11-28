from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine

from src.core.config import config

engine = create_async_engine(
    config.POSTGRES_URL,
    echo=bool(config.DEBUG and config.SQLALCHEMY_ECHO),
    hide_parameters=True,
    future=True,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=True,
)


async def get_session() -> AsyncGenerator[AsyncSession]:
    """Use function-scoped Depends so commit completes before sending the HTTP response."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
