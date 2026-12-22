"""The cleanup job: remove fully-played episodes from the managed playlists."""

import contextlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import select

from app.database import async_session_maker
from app.jobs import locks
from app.jobs.playlist_update import PLAYLIST_UPDATE_JOB_TYPE
from app.jobs.schedule import upsert_app_setting
from app.jobs.sync_log import SyncLogRun, classify_failure, sync_log_run
from app.models.playlist import Playlist, PlaylistKind
from app.models.settings import AppSetting
from app.models.sync_log import SyncLog, SyncStatus
from app.models.user import User
from app.services.credentials import find_reauth_error
from app.services.spotify import CleanupBudgetExceeded, SpotifyService, playlist_entry_content
from app.services.token_manager import TokenManager

CLEANUP_JOB_TYPE = "cleanup"

# How recently a successful playlist_update must have run for cleanup
# to defer to it (issue #89, PR3). Stops the cleanup job from starving
# the daily rebuild when both want the write lock.
CLEANUP_RECENCY_WINDOW = timedelta(minutes=60)

# Per-run cap on Spotify API calls for the cleanup job (issue #89, PR2).
# Keeps a misbehaving run from burning through the user's rate-limit
# budget and starving the daily rebuild.
CLEANUP_API_CALL_BUDGET = 200

# AppSetting key for the cleanup rotation cursor (issue #182): when a run
# exhausts its budget, the next run starts at the first deferred playlist
# instead of re-cleaning the same head of the list every time.
CLEANUP_ROTATION_KEY = "cleanup_rotation_offset"

logger = logging.getLogger(__name__)


def _cleanup_candidates():
    """Playlists the cleanup job may remove played episodes from.

    Enabled ones only (issue #239), and never a sleep playlist, which is
    made of played episodes on purpose (issue #331).
    """
    return Playlist.is_enabled.is_(True) & (Playlist.kind != PlaylistKind.SLEEP.value)


async def _current_links() -> dict[int, str | None] | None:
    """The Spotify playlist each cleanable playlist is linked to right now.

    Cleanup reads its playlists before it takes ``playlist_write_lock``, and
    ``PATCH /playlists/{id}`` doesn't take that lock, so a playlist can be
    disabled or relinked at any point in the run. A disabled playlist is never
    written to (issue #239), and neither is one that is no longer linked
    (issue #435), so this is read again before each playlist is written.

    Returns ``None`` if the read failed: cleanup then falls back to what it
    read earlier rather than skipping every playlist.
    """
    try:
        async with async_session_maker() as db:
            # Same query shape as the phase-1 read, minus the user filter.
            result = await db.execute(select(Playlist).where(_cleanup_candidates()))
            return {p.id: p.spotify_playlist_id for p in result.scalars().all()}
    except Exception as e:
        logger.error(f"Cleanup could not re-check its playlists (using the earlier read): {e}")
        return None


def _played_uris_from_items(items: list[dict]) -> list[str]:
    """Extract URIs of fully-played episodes from a playlist-items page.

    Relies on the ``fields`` mask in :meth:`SpotifyService.get_playlist_tracks`
    which requests ``resume_point(fully_played)`` — so no second
    per-episode round-trip is needed (issue #89, PR2).
    """
    if items and not any(item and ("item" in item or "track" in item) for item in items):
        # Better noisy than silently cleaning nothing if Spotify renames it again.
        logger.warning("Spotify returned playlist entries with neither 'item' nor 'track'; nothing can be cleaned")
    played: list[str] = []
    for item in items:
        content = playlist_entry_content(item)
        if not content:
            continue
        uri = content.get("uri")
        if not uri or not uri.startswith("spotify:episode:"):
            continue
        resume_point = content.get("resume_point") or {}
        if resume_point.get("fully_played"):
            played.append(uri)
    return played


class CleanupTarget(NamedTuple):
    """One playlist to clean, as it was when the run started."""

    playlist_id: int
    name: str
    spotify_id: str


@dataclass
class CleanupTally:
    """What one cleanup run did, for its SyncLog row and the rotation cursor."""

    attempted: int = 0
    # Deliberately distinct from ``attempted``: a playlist cut off
    # mid-pagination doesn't count as attempted (its read was incomplete,
    # issue #161) but does count as consumed, so the cursor steps over it.
    # Otherwise one playlist too big for a whole budget would pin the cursor
    # at its index and starve everything behind it (issue #182).
    consumed: int = 0
    failed: int = 0
    removed: int = 0
    api_calls: int = 0
    errors: list[str] = field(default_factory=list)
    exceptions: list[BaseException] = field(default_factory=list)
    aborted_for_rate_limit: bool = False

    def add_error(self, message: str, error: BaseException) -> None:
        self.errors.append(message)
        self.exceptions.append(error)

    def add_failed_playlist(self, target: CleanupTarget, error: BaseException) -> None:
        self.failed += 1
        self.add_error(f"Playlist {target.name}: {error}", error)


async def _recent_rebuild_time() -> datetime | None:
    """When a rebuild last succeeded, if that was inside the recency window.

    The playlists are fresh then, so there is nothing to clean, and skipping
    early keeps cleanup from contending for the write lock with a rebuild on
    a tight schedule (issue #89, PR3).
    """
    try:
        async with async_session_maker() as db:
            cutoff = datetime.now(UTC) - CLEANUP_RECENCY_WINDOW
            result = await db.execute(
                select(SyncLog)
                .where(
                    (SyncLog.job_type == PLAYLIST_UPDATE_JOB_TYPE)
                    & (SyncLog.status == SyncStatus.SUCCESS)
                    & (SyncLog.completed_at > cutoff)
                )
                .order_by(SyncLog.completed_at.desc())
                .limit(1)
            )
            recent = result.scalar_one_or_none()
            return recent.completed_at if recent is not None else None
    except Exception as e:
        logger.error(f"Cleanup recency check failed (continuing anyway): {e}")
        return None


async def _read_targets() -> tuple[int, list[tuple[int, list[CleanupTarget]]]]:
    """The rotation cursor, and each user's playlists starting from it.

    Disabled playlists are never written to, cleanup included (issue #239),
    and sleep playlists hold played episodes by design (issue #331). This read
    happens before the write lock is taken; see :func:`_current_links`.
    """
    rotation_offset = 0
    targets: list[tuple[int, list[CleanupTarget]]] = []
    async with async_session_maker() as db:
        offset_result = await db.execute(select(AppSetting).where(AppSetting.key == CLEANUP_ROTATION_KEY))
        offset_setting = offset_result.scalar_one_or_none()
        if offset_setting:
            with contextlib.suppress(ValueError, TypeError):
                rotation_offset = int(offset_setting.value)

        users = (await db.execute(select(User))).scalars().all()
        for user in users:
            result = await db.execute(select(Playlist).where((Playlist.user_id == user.id) & _cleanup_candidates()))
            playlists = [
                CleanupTarget(p.id, p.name, p.spotify_playlist_id)
                for p in result.scalars().all()
                if p.spotify_playlist_id
            ]
            if playlists:
                # Start where the previous incomplete run stopped (issue #182).
                k = rotation_offset % len(playlists)
                targets.append((user.id, playlists[k:] + playlists[:k]))
    return rotation_offset, targets


def _budget_spent(spotify: SpotifyService) -> bool:
    return spotify.api_calls_used >= CLEANUP_API_CALL_BUDGET


async def _read_played_uris(spotify: SpotifyService, target: CleanupTarget) -> list[str] | None:
    """Every fully-played episode in the playlist, read page by page.

    ``None`` if the run's budget ran dry before the last page: the playlist is
    then deferred whole rather than half-cleaned (issue #182).
    """
    offset = 0
    limit = 50
    played: list[str] = []
    while True:
        if _budget_spent(spotify):
            return None
        page = await spotify.get_playlist_tracks(target.spotify_id, limit=limit, offset=offset, cleanup_mode=True)
        items = page.get("items", [])
        if not items:
            return played
        played.extend(_played_uris_from_items(items))
        offset += limit
        if not page.get("next"):
            return played


async def _remove_episodes(
    spotify: SpotifyService,
    token_manager: TokenManager,
    target: CleanupTarget,
    uris: list[str],
    tally: CleanupTally,
) -> None:
    """Remove ``uris`` in batches, stopping at the first batch that fails."""
    logger.info(f"Playlist {target.name} ({target.spotify_id}) - found {len(uris)} fully-played episodes")
    for i in range(0, len(uris), 50):
        batch = uris[i : i + 50]
        try:
            # Refresh at the write boundary (issue #89, PR1).
            spotify.set_access_token(await token_manager.get_token(min_remaining_seconds=300))
            await spotify.remove_tracks_from_playlist(target.spotify_id, batch, cleanup_mode=True)
        except CleanupBudgetExceeded:
            raise
        except Exception as e:
            logger.error(f"Failed to remove batch from playlist {target.name}: {e} - batch: {batch}")
            tally.add_failed_playlist(target, e)
            return
        tally.removed += len(batch)
        logger.info(f"Removed {len(batch)} played episodes from playlist {target.name}")


async def _clean_playlist(
    spotify: SpotifyService, token_manager: TokenManager, target: CleanupTarget, tally: CleanupTally
) -> bool:
    """Remove one playlist's played episodes. ``False`` once the budget is spent.

    A failure is recorded and the run moves on; only
    ``CleanupBudgetExceeded`` (Spotify asked for a long wait) escapes.
    """
    # Checked before counting the playlist as attempted, so a deferred one
    # isn't reported as one we tried (issue #161).
    if _budget_spent(spotify):
        logger.warning(
            f"Cleanup API budget ({CLEANUP_API_CALL_BUDGET}) exhausted; deferring remaining playlists to next run"
        )
        return False

    tally.attempted += 1
    tally.consumed += 1
    try:
        played = await _read_played_uris(spotify, target)
        if played is None:
            tally.attempted -= 1
            logger.warning(
                f"Cleanup API budget ({CLEANUP_API_CALL_BUDGET}) exhausted mid-pagination in playlist "
                f"{target.name}; deferring to next run"
            )
            return False
        if not played:
            return True

        links = await _current_links()
        if links is not None and links.get(target.playlist_id) != target.spotify_id:
            logger.info(f"Playlist {target.name} changed during cleanup; leaving it")
            return True
        await _remove_episodes(spotify, token_manager, target, played, tally)
    except CleanupBudgetExceeded:
        raise
    except Exception as e:
        logger.error(f"Failed to clean playlist {target.name}: {e}")
        tally.add_failed_playlist(target, e)
    return True


async def _clean_user(user_id: int, playlists: list[CleanupTarget], tally: CleanupTally) -> None:
    """Clean one user's playlists with one token manager and one HTTP client."""
    token_manager = TokenManager(user_id)
    try:
        access_token = await token_manager.get_token(min_remaining_seconds=300)
    except RuntimeError:
        logger.warning(f"User {user_id} not found, skipping")
        return
    except Exception as e:
        # An unusable sign-in / network failures must not escape past the
        # SyncLog finalisation (issue #174).
        if reauth_error := find_reauth_error(e):
            logger.error(f"Cleanup skipped user {user_id}: {reauth_error}")
        else:
            logger.error(f"Failed to get token for user {user_id}: {e}")
        tally.add_error(f"User {user_id}: {e}", e)
        return

    spotify = SpotifyService(access_token=access_token, on_unauthorized=token_manager.force_refresh)
    try:
        # Reuse one httpx client for the whole user (issue #182): per-call
        # clients were opening a connection for every pagination request.
        async with spotify:
            for target in playlists:
                if not await _clean_playlist(spotify, token_manager, target, tally):
                    break
    except CleanupBudgetExceeded:
        logger.warning("cleanup aborted: Spotify rate-limit Retry-After > 60s")
        tally.aborted_for_rate_limit = True
    except Exception as e:
        logger.error(f"Failed to clean playlists for user {user_id}: {e}")
        tally.add_error(f"User {user_id}: {e}", e)
    finally:
        tally.api_calls += spotify.api_calls_used


async def _clean_all(targets: list[tuple[int, list[CleanupTarget]]], tally: CleanupTally) -> int:
    """Clean every target under the write lock.

    Returns how many playlists there were to clean once the ones disabled or
    relinked since :func:`_read_targets` were dropped. Dropping them before
    the walk keeps the rotation cursor counting the list it actually walks.
    """
    available = sum(len(playlists) for _, playlists in targets)
    try:
        # Serialise against rebuild and any concurrent manual run (issue #89, PR3).
        if locks.playlist_write_lock.locked():
            logger.info("Waiting on playlist_write_lock — another job is holding it")
        async with locks.playlist_write_lock:
            links = await _current_links()
            if links is not None:
                targets = [
                    (user_id, kept)
                    for user_id, playlists in targets
                    # A user left with nothing drops out: no point fetching a
                    # token and opening a client for them.
                    if (kept := [t for t in playlists if links.get(t.playlist_id) == t.spotify_id])
                ]
                available = sum(len(playlists) for _, playlists in targets)

            for user_id, playlists in targets:
                if tally.aborted_for_rate_limit:
                    break
                await _clean_user(user_id, playlists, tally)
    except Exception as e:
        # _clean_user is the intended last line of defence; if something still
        # escapes it, report it as this run's failure rather than as an
        # unexpected crash.
        logger.error(f"Cleanup job failed unexpectedly: {e}")
        tally.add_error(str(e), e)
    return available


def _finish_run(run: SyncLogRun, tally: CleanupTally) -> None:
    """Close the run's SyncLog row with what the tally says happened."""
    details = f"Removed {tally.removed} episodes across {tally.attempted} playlists."
    status = SyncStatus.FAILED
    failure_code: str | None
    if tally.aborted_for_rate_limit:
        failure_code = "rate_limit"
        details = (
            f"cleanup aborted: Spotify rate-limit Retry-After > 60s. Removed {tally.removed} episodes before abort."
        )
    elif tally.errors:
        failure_code = classify_failure(
            playlists_attempted=tally.attempted,
            playlists_failed=tally.failed,
            error_messages=tally.errors,
            exceptions=tally.exceptions,
        )
        details += f" Errors: {len(tally.errors)}\n" + "\n".join(tally.errors[:10])
    else:
        status = SyncStatus.SUCCESS
        failure_code = None

    run.finish(
        status=status,
        details=details,
        failure_code=failure_code,
        playlists_attempted=tally.attempted,
        playlists_failed=tally.failed,
        api_calls_used=tally.api_calls,
    )


async def remove_played_episodes_from_playlists() -> None:
    """Remove fully-played episodes from every cleanable playlist.

    Runs every 30 minutes (issue #89, PR2). Filters played episodes
    directly from the playlist-items pages (the ``fields`` mask already
    pulls ``resume_point.fully_played``), so no per-episode follow-up
    fetch — that fan-out is what was burning the rate limit.

    Each cleanup run gets a budget of :data:`CLEANUP_API_CALL_BUDGET`
    Spotify calls, enforced both between playlists and between pagination
    pages of a single playlist (issue #182). If Spotify replies with a long
    Retry-After the SpotifyService raises ``CleanupBudgetExceeded`` and the
    run ends there rather than blocking the daily rebuild.

    Any run that doesn't reach every playlist persists a rotation cursor
    (:data:`CLEANUP_ROTATION_KEY`) so the next one starts on the first
    playlist it missed instead of re-cleaning the same head of the list
    and starving the tail (issue #182).
    """
    logger.info("Starting remove played episodes job")

    if rebuilt_at := await _recent_rebuild_time():
        logger.info(f"Skipping cleanup — successful playlist_update at {rebuilt_at} (<60min ago)")
        return

    tally = CleanupTally()
    # The SyncLog row is written only past the recency gate: a skipped run
    # did no work and must not show up as the last run.
    async with sync_log_run(CLEANUP_JOB_TYPE) as run:
        try:
            rotation_offset, targets = await _read_targets()
        except Exception as e:
            logger.error(f"Remove played episodes job failed reading DB: {e}")
            run.finish(
                status=SyncStatus.FAILED,
                details=f"Failed reading users/playlists: {e}",
                failure_code="unknown",
                api_calls_used=0,
            )
            return

        available = await _clean_all(targets, tally)
        # The row is finalised as the block exits, before the rotation-cursor
        # write below: closing out the RUNNING row is the obligation (issue
        # #174), the cursor is best-effort bookkeeping.
        _finish_run(run, tally)

    # A run that covered everything resets the cursor; any other advances it
    # by what it did consume. Single-user by construction (see CLAUDE.md), so
    # one cursor over the concatenated per-user lists is exact.
    new_offset = 0
    if tally.consumed < available:
        new_offset = (rotation_offset + tally.consumed) % available
    if new_offset != rotation_offset:
        await _persist_cleanup_rotation_offset(new_offset)

    logger.info(
        f"Remove played episodes job completed: removed {tally.removed} episodes, "
        f"{len(tally.errors)} errors, {tally.api_calls} API calls used"
    )


async def _persist_cleanup_rotation_offset(offset: int) -> None:
    """Store the cleanup rotation cursor (issue #182).

    Best-effort: losing the cursor costs one repeated head-of-list pass,
    not correctness — and a write failure here must never stop the caller
    from finalising its RUNNING SyncLog row (issue #174), so everything is
    swallowed and logged.
    """
    try:
        async with async_session_maker() as db:
            await upsert_app_setting(db, CLEANUP_ROTATION_KEY, str(offset))
            await db.commit()
    except Exception as e:
        logger.error(f"Failed to persist cleanup rotation cursor: {e}")
