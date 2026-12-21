"""Run history is pruned after 90 days (issue #438), and the app's own
connections enforce foreign keys (issue #444)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import engine as app_engine
from app.jobs import scheduler, sync_log
from app.models import Base, SyncLog
from app.models.sync_log import SyncStatus


@pytest.mark.asyncio
async def test_old_runs_go_but_each_jobs_newest_stays():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    now = datetime.now(UTC)
    ages = [("cleanup", 200), ("cleanup", 91), ("cleanup", 89), ("cleanup", 0), ("library_sync", 400), ("rare", 300)]
    try:
        async with maker() as db:
            db.add_all(
                SyncLog(
                    job_type=job, status=SyncStatus.SUCCESS, started_at=now - timedelta(days=days), details=str(days)
                )
                for job, days in ages
            )
            await db.commit()

        with patch.object(sync_log, "async_session_maker", maker):
            await sync_log.prune_sync_logs()

        async with maker() as db:
            left = (await db.execute(select(SyncLog.job_type, SyncLog.details).order_by(SyncLog.id))).all()
        assert [tuple(row) for row in left] == [
            ("cleanup", "89"),
            ("cleanup", "0"),
            ("library_sync", "400"),
            ("rare", "300"),
        ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_failure_to_prune_is_not_raised():
    with patch.object(sync_log, "async_session_maker", side_effect=RuntimeError("db gone")):
        await sync_log.prune_sync_logs()


@pytest.mark.asyncio
async def test_hourly_cleanup_prunes():
    with (
        patch.object(scheduler, "_cleanup_expired_sessions", AsyncMock()) as sessions,
        patch.object(scheduler, "prune_sync_logs", AsyncMock()) as prune,
    ):
        await scheduler.cleanup_expired_sessions()
    sessions.assert_awaited_once()
    prune.assert_awaited_once()


@pytest.mark.asyncio
async def test_app_connections_enforce_foreign_keys():
    async with app_engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA foreign_keys"))).scalar_one() == 1
