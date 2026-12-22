"""The hourly job that deletes expired sessions."""

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.jobs import session_cleanup
from app.models import Session, User


@pytest_asyncio.fixture
async def maker(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime.now(UTC)
    async with maker() as db:
        db.add(
            User(
                id=1,
                spotify_id="me",
                access_token="x",
                refresh_token="x",
                token_expires_at=now,
            )
        )
        await db.flush()
        for name, expires in (("old", now - timedelta(hours=1)), ("live", now + timedelta(hours=1))):
            db.add(Session(session_id_hash=name, csrf_token="c", user_id=1, expires_at=expires))
        await db.commit()
    monkeypatch.setattr(session_cleanup, "async_session_maker", maker)
    try:
        yield maker
    finally:
        await engine.dispose()


async def _left(maker) -> list[str]:
    async with maker() as db:
        return list((await db.execute(select(Session.session_id_hash))).scalars())


@pytest.mark.asyncio
async def test_only_expired_sessions_go_and_the_deletion_is_committed(maker):
    await session_cleanup.cleanup_expired_sessions()
    assert await _left(maker) == ["live"]


@pytest.mark.asyncio
async def test_a_failure_is_logged_and_deletes_nothing(maker, monkeypatch, caplog):
    service = MagicMock(cleanup_expired_sessions=AsyncMock(side_effect=RuntimeError("locked")))
    monkeypatch.setattr(session_cleanup, "get_session_service", lambda: service)
    with caplog.at_level(logging.ERROR):
        await session_cleanup.cleanup_expired_sessions()
    assert "Session cleanup failed" in caplog.text
    assert sorted(await _left(maker)) == ["live", "old"]
