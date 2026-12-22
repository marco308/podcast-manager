"""What the daily rebuild records about its run, whatever happens to each playlist."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.jobs import locks, playlist_update
from app.models import User
from app.models.sync_log import SyncLog, SyncStatus
from app.services.playlist_builder import PlaylistUpdateResult
from tests.job_patches import patch_job_sessions

REAL_SYNC = playlist_update.sync_all_libraries


@pytest_asyncio.fixture
async def maker(monkeypatch):
    monkeypatch.setattr(locks, "playlist_write_lock", asyncio.Lock())
    monkeypatch.setattr(playlist_update, "sync_all_libraries", AsyncMock())
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as db:
        db.add(User(id=1, spotify_id="me", access_token="x", refresh_token="x", token_expires_at=datetime.now(UTC)))
        await db.commit()
    try:
        with patch_job_sessions(maker):
            yield maker
    finally:
        await engine.dispose()


def _builds(monkeypatch, **update_all) -> None:
    builder = MagicMock(update_all_playlists=AsyncMock(**update_all))
    monkeypatch.setattr(playlist_update, "PlaylistBuilder", MagicMock(return_value=builder))


def _result(name: str, **kwargs) -> PlaylistUpdateResult:
    return PlaylistUpdateResult(
        **{"playlist_id": 1, "playlist_name": name, "success": True, "episode_count": 0, **kwargs}
    )


async def _run(maker) -> SyncLog:
    await playlist_update.update_all_playlists()
    async with maker() as db:
        return (await db.execute(select(SyncLog))).scalar_one()


@pytest.mark.asyncio
async def test_counts_built_failed_and_skipped_playlists_separately(maker, monkeypatch):
    results = [
        _result("News", episode_count=5),
        _result("Serials", success=False, error="Spotify said no", exception=RuntimeError("boom")),
        _result("Paused", skipped=True),
    ]
    _builds(monkeypatch, return_value=results)

    row = await _run(maker)

    assert row.status == SyncStatus.FAILED.value
    assert (row.playlists_attempted, row.playlists_failed) == (2, 1)
    assert "Updated 2 playlists with 5 episodes. Errors: 1 Skipped (disabled): 1." in row.details
    assert "Serials: Spotify said no" in row.details


@pytest.mark.asyncio
async def test_a_crash_is_recorded_and_the_lock_released(maker, monkeypatch):
    _builds(monkeypatch, side_effect=RuntimeError("boom"))

    row = await _run(maker)

    assert row.status == SyncStatus.FAILED.value
    assert "User 1: boom" in row.details
    assert not locks.playlist_write_lock.locked()


@pytest.mark.asyncio
async def test_a_library_sync_that_escapes_does_not_stop_the_rebuild(maker, monkeypatch):
    monkeypatch.setattr(playlist_update, "sync_all_libraries", AsyncMock(side_effect=RuntimeError("sync died")))
    _builds(monkeypatch, return_value=[_result("News", episode_count=3)])

    row = await _run(maker)

    assert row.status == SyncStatus.SUCCESS.value


@pytest.mark.asyncio
@pytest.mark.parametrize("job", [REAL_SYNC, playlist_update.update_all_playlists])
async def test_users_that_cannot_be_read_fail_the_run(maker, monkeypatch, job):
    monkeypatch.setattr(playlist_update, "_read_user_ids", AsyncMock(side_effect=RuntimeError("no database")))

    await job()

    async with maker() as db:
        row = (await db.execute(select(SyncLog))).scalar_one()
    assert row.status == SyncStatus.FAILED.value
    assert "Failed reading users" in row.details
