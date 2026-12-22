"""Playlists router for managing playlist configurations."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.database import get_db
from app.jobs import locks, manual_run
from app.jobs.sync_log import SyncLogRun, sync_log_run
from app.models.playlist import (
    SLEEP_DEFAULT_EPISODE_LIMIT,
    Arrangement,
    PickFrom,
    Playlist,
    PlaylistKind,
)
from app.models.playlist_podcast import PlaylistPodcast
from app.models.podcast import Podcast
from app.models.session import Session
from app.models.sync_log import SyncStatus
from app.models.user import User
from app.rate_limit import limiter
from app.routers._deps import ReauthRequired, sign_out_for_reauth, spotify_client
from app.routers.auth import get_current_user_id, validate_csrf_token
from app.schemas.common import MessageResponse
from app.schemas.playlist import (
    DB_ID_MAX,
    AddPodcastsResponse,
    AssignmentOverride,
    AssignmentOverrideUpdate,
    AssignmentRule,
    PlaylistCreate,
    PlaylistListResponse,
    PlaylistPodcastAdd,
    PlaylistPodcastListResponse,
    PlaylistPodcastReorder,
    PlaylistPodcastResponse,
    PlaylistPodcastsReplace,
    PlaylistResponse,
    PlaylistUpdate,
    RunAcceptedResponse,
    RunAllPlaylistsResponse,
    RunPlaylistResponse,
    SpotifyPlaylistOption,
    SpotifyPlaylistOptionListResponse,
)
from app.services.assignment_rules import resolve_rule
from app.services.playlist_builder import PlaylistBuilder, spotify_playlist_description
from app.services.spotify import REQUEST_MAX_RETRY_AFTER_SECONDS
from app.services.token_manager import TokenManager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/playlists", tags=["Playlists"])

# How long a manual run will wait for the shared write lock before giving up.
# A scheduled rebuild can hold it for many minutes, and nginx cuts the request
# off at 30s anyway — so fail fast with a 409 the UI can explain, rather than
# blocking until the client times out (issue #153).
WRITE_LOCK_WAIT_SECONDS = 5

# Refusal for a manual run of a disabled playlist (issue #239). Checked twice:
# once up front, and again once the write lock is held.
DISABLED_PLAYLIST_DETAIL = "This playlist is disabled. Enable it to run it."

# ``GET /me/playlists`` pages at 50; this bounds the link picker to 1000.
SPOTIFY_PLAYLIST_PAGE_SIZE = 50
SPOTIFY_PLAYLIST_MAX_PAGES = 20

# Path IDs are bounded to what SQLite's INTEGER can hold: a larger int
# reaches the driver and raises OverflowError (a 500) rather than a 422.
PlaylistId = Annotated[int, Path(ge=1, le=DB_ID_MAX)]
PodcastId = Annotated[int, Path(ge=1, le=DB_ID_MAX)]

DUPLICATE_LINK_DETAIL = "That Spotify playlist is already linked to another playlist."


@asynccontextmanager
async def _playlist_write_lock() -> AsyncIterator[None]:
    """Acquire the shared playlist write lock or raise 409.

    Serialises manual runs against the daily rebuild and the cleanup job
    (issue #89, PR3) without leaving the caller hanging (issue #153).
    """
    try:
        await asyncio.wait_for(locks.playlist_write_lock.acquire(), timeout=WRITE_LOCK_WAIT_SECONDS)
    except TimeoutError:
        logger.info("Manual run rejected — playlist_write_lock held by another job")
        raise HTTPException(
            status_code=409,
            detail="A playlist update is already running. Please try again shortly.",
        ) from None

    try:
        yield
    finally:
        locks.playlist_write_lock.release()


def _is_not_found(exc: Exception) -> bool:
    """True for a Spotify 404 — the playlist is already gone on Spotify."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404


async def _get_podcast_count(db: AsyncSession, playlist_id: int) -> int:
    """Get the number of podcasts assigned to a playlist."""
    result = await db.execute(
        select(func.count()).select_from(PlaylistPodcast).where(PlaylistPodcast.playlist_id == playlist_id)
    )
    return result.scalar() or 0


def _build_playlist_response(playlist: Playlist, podcast_count: int) -> PlaylistResponse:
    """Build a PlaylistResponse with podcast_count."""
    return PlaylistResponse(
        id=playlist.id,
        name=playlist.name,
        is_enabled=playlist.is_enabled,
        kind=playlist.kind,
        default_episode_limit=playlist.default_episode_limit,
        default_pick_from=playlist.default_pick_from,
        arrangement=playlist.arrangement,
        date_direction=playlist.date_direction,
        spotify_playlist_id=playlist.spotify_playlist_id,
        last_updated_at=playlist.last_updated_at,
        last_run_status=playlist.last_run_status,
        last_run_error=playlist.last_run_error,
        last_run_at=playlist.last_run_at,
        created_at=playlist.created_at,
        podcast_count=podcast_count,
    )


_RANDOM_NEEDS_SLEEP = "A random pick is only available on sleep playlists"


def _apply_sleep_defaults(playlist: Playlist, fields_set: set[str]) -> None:
    """Give a playlist that just became a sleep playlist its defaults.

    Only for the settings the request didn't set itself: shuffle, a random
    pick, at most 10 episodes per show (issue #331).
    """
    if "arrangement" not in fields_set:
        playlist.arrangement = Arrangement.SHUFFLE.value
    if "default_pick_from" not in fields_set:
        playlist.default_pick_from = PickFrom.RANDOM.value
    if "default_episode_limit" not in fields_set:
        playlist.default_episode_limit = SLEEP_DEFAULT_EPISODE_LIMIT


async def _commit_playlist(db: AsyncSession) -> None:
    """Commit a playlist write, turning a duplicate link into a 409.

    ``_check_spotify_playlist_link`` reads before it writes, so two concurrent
    saves can both find no clash; the unique constraint is what actually
    stops them, and this is where that shows up (issue #245).
    """
    try:
        await db.commit()  # persist before the response is sent (see get_db)
    except IntegrityError:
        await db.rollback()
        logger.info("Playlist save lost the race for a Spotify link")
        raise HTTPException(status_code=409, detail=DUPLICATE_LINK_DETAIL) from None


async def _flush_playlist_link(db: AsyncSession) -> None:
    """Write a new link ahead of a Spotify call, turning a duplicate into a 409.

    Like ``_commit_playlist``, but the transaction stays open: the unique
    constraint is checked now, and the caller can still fail and roll the
    whole save back afterwards.
    """
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        logger.info("Playlist save lost the race for a Spotify link")
        raise HTTPException(status_code=409, detail=DUPLICATE_LINK_DETAIL) from None


async def _get_user(db: AsyncSession, user_id: int) -> User:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


async def _check_spotify_playlist_link(
    db: AsyncSession,
    user_id: int,
    spotify_playlist_id: str,
    *,
    playlist_id: int | None = None,
) -> None:
    """Refuse to link a Spotify playlist unless the user owns it (issue #245).

    Every rebuild is a full ``replace_playlist_items``, so linking someone
    else's playlist, or a mistyped ID that happens to hit one of the user's
    music playlists, would wipe it on the next run. Linking one Spotify
    playlist to two managed playlists is refused too: they would overwrite
    each other on every rebuild.
    """
    clash_query = select(Playlist.name).where(
        (Playlist.user_id == user_id) & (Playlist.spotify_playlist_id == spotify_playlist_id)
    )
    if playlist_id is not None:
        clash_query = clash_query.where(Playlist.id != playlist_id)
    clash = (await db.execute(clash_query)).scalars().first()
    if clash is not None:
        raise HTTPException(
            status_code=409,
            detail=f"That Spotify playlist is already linked to '{clash}'.",
        )

    user = await _get_user(db, user_id)
    spotify = await spotify_client(db, user_id)
    try:
        data = await spotify.get_playlist(spotify_playlist_id)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (400, 403, 404):
            raise HTTPException(
                status_code=400,
                detail="No Spotify playlist with that ID was found in your account.",
            ) from None
        logger.warning(f"Spotify playlist lookup failed with {e.response.status_code}")
        raise HTTPException(
            status_code=502,
            detail="Could not check the Spotify playlist. Please try again.",
        ) from None
    except httpx.HTTPError as e:
        logger.warning(f"Spotify playlist lookup failed: {e}")
        raise HTTPException(
            status_code=502,
            detail="Could not check the Spotify playlist. Please try again.",
        ) from None

    owner_id = (data.get("owner") or {}).get("id")
    if owner_id != user.spotify_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "That Spotify playlist isn't yours. Only playlists you own can be linked, "
                "because every rebuild replaces their contents."
            ),
        )


@router.get("", response_model=PlaylistListResponse)
async def list_playlists(
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> PlaylistListResponse:
    """List all managed playlists."""
    result = await db.execute(select(Playlist).where(Playlist.user_id == user_id).order_by(Playlist.name))
    playlists = result.scalars().all()

    # Load all podcast counts in a single query instead of N+1
    playlist_ids = [p.id for p in playlists]
    counts_map: dict[int, int] = {pid: 0 for pid in playlist_ids}
    if playlist_ids:
        counts_result = await db.execute(
            select(PlaylistPodcast.playlist_id, func.count())
            .where(PlaylistPodcast.playlist_id.in_(playlist_ids))
            .group_by(PlaylistPodcast.playlist_id)
        )
        for playlist_id, count in counts_result.all():
            counts_map[playlist_id] = count

    items = []
    for playlist in playlists:
        count = counts_map.get(playlist.id, 0)
        items.append(_build_playlist_response(playlist, count))

    return PlaylistListResponse(items=items, total=len(items))


@router.get("/spotify-playlists", response_model=SpotifyPlaylistOptionListResponse)
async def list_spotify_playlists(
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> SpotifyPlaylistOptionListResponse:
    """List the Spotify playlists the user owns, as link targets (issue #245).

    Followed playlists are left out: the builder fully replaces a linked
    playlist, and the server refuses to link one the user doesn't own.
    Declared before ``/{playlist_id}`` so the path isn't parsed as an ID.
    """
    user = await _get_user(db, user_id)
    linked_result = await db.execute(
        select(Playlist.spotify_playlist_id, Playlist.id).where(
            (Playlist.user_id == user_id) & Playlist.spotify_playlist_id.is_not(None)
        )
    )
    linked = {spotify_id: pid for spotify_id, pid in linked_result.all()}

    spotify = await spotify_client(db, user_id)
    items: list[SpotifyPlaylistOption] = []
    offset = 0
    # Stays True only if every page had a ``next`` — the cap cut the walk short.
    truncated = True
    for _ in range(SPOTIFY_PLAYLIST_MAX_PAGES):
        try:
            page = await spotify.get_user_playlists(
                limit=SPOTIFY_PLAYLIST_PAGE_SIZE,
                offset=offset,
            )
        except httpx.HTTPError as e:
            logger.warning(f"Listing Spotify playlists failed: {e}")
            raise HTTPException(
                status_code=502,
                detail="Could not load your Spotify playlists. Please try again.",
            ) from None

        for entry in page.get("items") or []:
            # Spotify can return null entries for unavailable playlists.
            if not entry or not entry.get("id"):
                continue
            if (entry.get("owner") or {}).get("id") != user.spotify_id:
                continue
            images = entry.get("images") or []
            # The item count moved from ``tracks`` to ``items`` in the 2026
            # API changes; accept either.
            counts = entry.get("items") or entry.get("tracks") or {}
            items.append(
                SpotifyPlaylistOption(
                    id=entry["id"],
                    name=entry.get("name") or "",
                    image_url=images[0].get("url") if images else None,
                    item_count=counts.get("total", 0) if isinstance(counts, dict) else 0,
                    linked_playlist_id=linked.get(entry["id"]),
                )
            )

        if not page.get("next"):
            truncated = False
            break
        offset += SPOTIFY_PLAYLIST_PAGE_SIZE

    if truncated:
        logger.info(f"Spotify playlist listing stopped at {SPOTIFY_PLAYLIST_MAX_PAGES} pages")
    return SpotifyPlaylistOptionListResponse(items=items, total=len(items), truncated=truncated)


@router.post("", response_model=PlaylistResponse, status_code=201)
async def create_playlist(
    playlist_data: PlaylistCreate,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> PlaylistResponse:
    """Create a new playlist."""
    if playlist_data.kind != PlaylistKind.SLEEP and playlist_data.default_pick_from == PickFrom.RANDOM:
        raise HTTPException(status_code=422, detail=_RANDOM_NEEDS_SLEEP)
    if playlist_data.spotify_playlist_id is not None:
        await _check_spotify_playlist_link(db, session.user_id, playlist_data.spotify_playlist_id)

    playlist = Playlist(
        user_id=session.user_id,
        name=playlist_data.name,
        spotify_playlist_id=playlist_data.spotify_playlist_id,
        is_enabled=playlist_data.is_enabled,
        kind=playlist_data.kind.value,
        default_episode_limit=playlist_data.default_episode_limit,
        default_pick_from=playlist_data.default_pick_from.value,
        arrangement=playlist_data.arrangement.value,
        date_direction=playlist_data.date_direction.value,
    )
    if playlist_data.kind == PlaylistKind.SLEEP:
        _apply_sleep_defaults(playlist, playlist_data.model_fields_set)
    db.add(playlist)
    await _commit_playlist(db)

    return _build_playlist_response(playlist, 0)


@router.get("/{playlist_id}", response_model=PlaylistResponse)
async def get_playlist(
    playlist_id: PlaylistId,
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> PlaylistResponse:
    """Get a playlist by ID."""
    playlist = await _get_owned_playlist(db, playlist_id, user_id)

    count = await _get_podcast_count(db, playlist.id)
    return _build_playlist_response(playlist, count)


@router.patch("/{playlist_id}", response_model=PlaylistResponse)
async def update_playlist(
    playlist_id: PlaylistId,
    update_data: PlaylistUpdate,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> PlaylistResponse:
    """Update playlist configuration."""
    playlist = await _get_owned_playlist(db, playlist_id, session.user_id)

    new_kind = update_data.kind.value if update_data.kind is not None else playlist.kind
    if new_kind != PlaylistKind.SLEEP.value and update_data.default_pick_from == PickFrom.RANDOM:
        raise HTTPException(status_code=422, detail=_RANDOM_NEEDS_SLEEP)

    # Present-and-null unlinks (the Spotify playlist is left in place and a
    # new one is created on the next run); an absent field is left alone.
    newly_linked = False
    if "spotify_playlist_id" in update_data.model_fields_set:
        new_link = update_data.spotify_playlist_id
        if new_link != playlist.spotify_playlist_id:
            if new_link is not None:
                await _check_spotify_playlist_link(db, session.user_id, new_link, playlist_id=playlist.id)
                newly_linked = True
            playlist.spotify_playlist_id = new_link
            if newly_linked:
                # The name is pushed to the newly linked playlist below. The
                # check above is racy, so let the unique constraint refuse the
                # link now, before a playlist this save may not get is renamed
                # on Spotify. Only a flush: a failed rename still saves nothing.
                await _flush_playlist_link(db)
    renamed = update_data.name is not None and update_data.name != playlist.name
    if renamed or newly_linked:
        # The name is otherwise only used when the Spotify playlist is first
        # created, so push it through on a rename (issue #247) and to a newly
        # linked playlist, which would otherwise keep its old Spotify name
        # (issue #313). Spotify first: if it fails nothing is saved and the
        # user can retry, rather than the two names silently drifting apart.
        # A 404 means the Spotify playlist is gone — there is nothing to
        # rename, so the local change goes ahead.
        name = update_data.name if renamed else playlist.name
        if playlist.spotify_playlist_id:
            spotify = await spotify_client(db, session.user_id)
            try:
                await spotify.update_playlist_details(
                    playlist.spotify_playlist_id,
                    name=name,
                    description=spotify_playlist_description(name),
                )
            except ReauthRequired:
                raise
            except Exception as e:
                if not _is_not_found(e):
                    logger.exception(f"Failed to rename Spotify playlist {playlist.spotify_playlist_id}: {e}")
                    raise HTTPException(
                        status_code=502,
                        detail="Could not rename the playlist on Spotify, so nothing was saved. Please try again.",
                    ) from None
                logger.info(f"Spotify playlist {playlist.spotify_playlist_id} not found; renaming locally only")
        playlist.name = name
    if update_data.is_enabled is not None:
        playlist.is_enabled = update_data.is_enabled
    if update_data.default_episode_limit is not None:
        playlist.default_episode_limit = update_data.default_episode_limit
    if update_data.default_pick_from is not None:
        playlist.default_pick_from = update_data.default_pick_from.value
    if update_data.arrangement is not None:
        playlist.arrangement = update_data.arrangement.value
    if update_data.date_direction is not None:
        playlist.date_direction = update_data.date_direction.value
    if new_kind != playlist.kind:
        # The next rebuild replaces everything, so switching kind is just a
        # column change plus the settings that only make sense for one kind.
        playlist.kind = new_kind
        if new_kind == PlaylistKind.SLEEP.value:
            _apply_sleep_defaults(playlist, update_data.model_fields_set)
        else:
            if playlist.default_pick_from == PickFrom.RANDOM.value:
                playlist.default_pick_from = PickFrom.NEWEST.value
            await db.execute(
                update(PlaylistPodcast)
                .where(
                    (PlaylistPodcast.playlist_id == playlist.id) & (PlaylistPodcast.pick_from == PickFrom.RANDOM.value)
                )
                .values(pick_from=None)
            )

    await _commit_playlist(db)

    count = await _get_podcast_count(db, playlist.id)
    return _build_playlist_response(playlist, count)


@router.delete("/{playlist_id}", response_model=MessageResponse)
async def delete_playlist(
    playlist_id: PlaylistId,
    remove_from_spotify: bool = Query(False, description="Also delete (unfollow) the playlist on Spotify"),
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Delete a playlist mapping, optionally removing the Spotify playlist too.

    Without ``remove_from_spotify`` the Spotify playlist is left in place (and
    no longer updated). With it, the playlist is unfollowed on Spotify first —
    that is how Spotify deletes a playlist you own — and only then removed
    locally, so a Spotify failure leaves everything as it was (issue #247).
    """
    playlist = await _get_owned_playlist(db, playlist_id, session.user_id)

    if remove_from_spotify and playlist.spotify_playlist_id:
        # Hold the write lock so a rebuild can't be writing to the playlist
        # (or, for a new one, creating it) while it is removed.
        async with _playlist_write_lock():
            spotify = await spotify_client(db, session.user_id)
            try:
                await spotify.unfollow_playlist(
                    playlist.spotify_playlist_id,
                )
            except ReauthRequired:
                raise
            except Exception as e:
                # Already gone on Spotify is the outcome we wanted.
                if not _is_not_found(e):
                    logger.exception(f"Failed to remove Spotify playlist {playlist.spotify_playlist_id}: {e}")
                    raise HTTPException(
                        status_code=502,
                        detail="Could not remove the playlist from Spotify, so it was not deleted. Please try again.",
                    ) from None

            await db.delete(playlist)
            await db.commit()  # persist before the response is sent (see get_db)
        return {"message": "Playlist deleted from the app and Spotify"}

    # The write lock here too: a rebuild that is creating this playlist's
    # Spotify playlist would otherwise save its ID onto a deleted row, which
    # orphans the new Spotify playlist and fails the rest of the run.
    async with _playlist_write_lock():
        await db.delete(playlist)
        await db.commit()  # persist before the response is sent (see get_db)
    return {"message": "Playlist deleted"}


# --- Playlist-Podcast assignment endpoints ---


def _build_assignment_response(
    playlist: Playlist, podcast: Podcast, assignment: PlaylistPodcast
) -> PlaylistPodcastResponse:
    """Build one assignment row with its resolved rule and raw override."""
    rule = resolve_rule(playlist, podcast, assignment)
    return PlaylistPodcastResponse(
        id=podcast.id,
        spotify_id=podcast.spotify_id,
        name=podcast.name,
        description=podcast.description,
        image_url=podcast.image_url,
        publisher=podcast.publisher,
        total_episodes=podcast.total_episodes,
        unplayed_episodes=podcast.unplayed_episodes,
        unplayed_counted_at=podcast.unplayed_counted_at,
        is_sequential=podcast.is_sequential,
        missing_since=podcast.missing_since,
        position=assignment.position,
        rule=AssignmentRule(
            episode_limit=rule.episode_limit,
            pick_from=rule.pick_from,
            episode_limit_source=rule.episode_limit_source,
            pick_from_source=rule.pick_from_source,
        ),
        override=AssignmentOverride(
            episode_limit=assignment.episode_limit,
            pick_from=assignment.pick_from,
        ),
    )


async def _get_owned_playlist(db: AsyncSession, playlist_id: int, user_id: int) -> Playlist:
    """Load a playlist scoped to the user, or 404."""
    result = await db.execute(select(Playlist).where((Playlist.id == playlist_id) & (Playlist.user_id == user_id)))
    playlist = result.scalar_one_or_none()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return playlist


@router.get("/{playlist_id}/podcasts", response_model=PlaylistPodcastListResponse)
async def list_playlist_podcasts(
    playlist_id: PlaylistId,
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> PlaylistPodcastListResponse:
    """List podcasts assigned to a playlist, ordered by position.

    Each row carries the rule the next build will apply (resolved through
    ``resolve_rule``) and the raw override, so the UI can show which parts
    are inherited and offer "reset to default".
    """
    playlist = await _get_owned_playlist(db, playlist_id, user_id)
    return await _assignment_list(db, playlist)


async def _assignment_list(db: AsyncSession, playlist: Playlist) -> PlaylistPodcastListResponse:
    """The playlist's assignments as the API returns them, in order."""
    result = await db.execute(
        select(Podcast, PlaylistPodcast)
        .join(PlaylistPodcast, PlaylistPodcast.podcast_id == Podcast.id)
        .where(PlaylistPodcast.playlist_id == playlist.id)
        .order_by(
            PlaylistPodcast.position.is_(None),
            PlaylistPodcast.position,
            Podcast.name,
        )
    )
    rows = result.all()

    items = [_build_assignment_response(playlist, podcast, assignment) for podcast, assignment in rows]
    return PlaylistPodcastListResponse(items=items, total=len(items))


@router.put("/{playlist_id}/podcasts", response_model=PlaylistPodcastListResponse)
async def replace_playlist_podcasts(
    playlist_id: PlaylistId,
    data: PlaylistPodcastsReplace,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> PlaylistPodcastListResponse:
    """Save a playlist's podcasts, their order and their overrides in one go.

    All or nothing. Saving the same edit through the add, remove, override and
    reorder routes takes a request each, and one failing in the middle leaves
    the playlist half edited (issue #441).

    A listed podcast that has been archived or has left the library since the
    client loaded it is skipped, as when adding.
    """
    playlist = await _get_owned_playlist(db, playlist_id, session.user_id)

    wanted = {item.podcast_id: item for item in data.items}
    if len(wanted) != len(data.items):
        raise HTTPException(status_code=400, detail="Each podcast can only appear once in a playlist")
    if playlist.kind != PlaylistKind.SLEEP.value and any(i.pick_from == PickFrom.RANDOM for i in data.items):
        raise HTTPException(status_code=422, detail=_RANDOM_NEEDS_SLEEP)

    result = await db.execute(
        select(PlaylistPodcast)
        .where(PlaylistPodcast.playlist_id == playlist_id)
        .order_by(PlaylistPodcast.position.is_(None), PlaylistPodcast.position, PlaylistPodcast.id)
    )
    current = {assignment.podcast_id: assignment for assignment in result.scalars()}

    shown = set(data.shown_podcast_ids)
    unseen = [podcast_id for podcast_id in current if podcast_id not in wanted and podcast_id not in shown]
    for podcast_id, assignment in current.items():
        if podcast_id in shown and podcast_id not in wanted:
            await db.delete(assignment)

    new_ids = [podcast_id for podcast_id in wanted if podcast_id not in current]
    known: set[int] = set()
    if new_ids:
        known_result = await db.execute(
            select(Podcast.id).where(Podcast.id.in_(new_ids) & Podcast.is_archived.is_(False))
        )
        known = set(known_result.scalars())

    position = 0
    for podcast_id, item in wanted.items():
        assignment = current.get(podcast_id)
        if assignment is None:
            if podcast_id not in known:
                continue
            assignment = PlaylistPodcast(playlist_id=playlist_id, podcast_id=podcast_id)
            db.add(assignment)
        position += 1
        assignment.position = position
        assignment.episode_limit = item.episode_limit
        assignment.pick_from = item.pick_from.value if item.pick_from is not None else None
    for podcast_id in unseen:
        position += 1
        current[podcast_id].position = position

    try:
        await db.commit()  # persist before the response is sent (see get_db)
    except (IntegrityError, StaleDataError):
        # Another request added or removed one of the same podcasts meanwhile.
        await db.rollback()
        logger.info(f"Saving the podcasts of playlist {playlist_id} lost a race with another change")
        raise HTTPException(
            status_code=409,
            detail="This playlist's podcasts were changed at the same time. Please refresh and try again.",
        ) from None

    return await _assignment_list(db, playlist)


@router.patch("/{playlist_id}/podcasts/{podcast_id}", response_model=PlaylistPodcastResponse)
async def update_playlist_podcast(
    playlist_id: PlaylistId,
    podcast_id: PodcastId,
    data: AssignmentOverrideUpdate,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> PlaylistPodcastResponse:
    """Set or clear the per-assignment overrides.

    A field present in the body and ``null`` clears that override (the row
    goes back to inheriting); an absent field is left alone.
    """
    playlist = await _get_owned_playlist(db, playlist_id, session.user_id)

    result = await db.execute(
        select(Podcast, PlaylistPodcast)
        .join(PlaylistPodcast, PlaylistPodcast.podcast_id == Podcast.id)
        .where((PlaylistPodcast.playlist_id == playlist_id) & (PlaylistPodcast.podcast_id == podcast_id))
    )
    row = result.first()
    if row is None:
        raise HTTPException(status_code=404, detail="Podcast not assigned to this playlist")
    podcast, assignment = row

    if data.pick_from == PickFrom.RANDOM and playlist.kind != PlaylistKind.SLEEP.value:
        raise HTTPException(status_code=422, detail=_RANDOM_NEEDS_SLEEP)

    if "episode_limit" in data.model_fields_set:
        assignment.episode_limit = data.episode_limit
    if "pick_from" in data.model_fields_set:
        assignment.pick_from = data.pick_from.value if data.pick_from is not None else None

    await db.commit()  # persist before the response is sent (see get_db)

    return _build_assignment_response(playlist, podcast, assignment)


@router.post("/{playlist_id}/podcasts", response_model=AddPodcastsResponse)
async def add_podcasts_to_playlist(
    playlist_id: PlaylistId,
    data: PlaylistPodcastAdd,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Add podcasts to a playlist.

    Unknown, archived and already-assigned IDs are skipped. Two concurrent
    adds of the same podcast can both pass the "already assigned" check; the
    unique constraint stops the second, which gets a 409.
    """
    await _get_owned_playlist(db, playlist_id, session.user_id)

    # Get current max position
    max_pos_result = await db.execute(
        select(func.max(PlaylistPodcast.position)).where(PlaylistPodcast.playlist_id == playlist_id)
    )
    max_position = max_pos_result.scalar() or 0

    # Dedupe while preserving order — with autoflush off, a repeated ID in one
    # request would be added twice and 500 on the unique constraint (issue #182).
    requested = list(dict.fromkeys(data.podcast_ids))
    to_add: list[int] = []
    if requested:
        # Archived podcasts are hidden from the app, so they can't be assigned
        # (issue #247) — skip them like an unknown ID.
        known_result = await db.execute(
            select(Podcast.id).where(Podcast.id.in_(requested) & Podcast.is_archived.is_(False))
        )
        known = set(known_result.scalars())
        assigned_result = await db.execute(
            select(PlaylistPodcast.podcast_id).where(
                (PlaylistPodcast.playlist_id == playlist_id) & PlaylistPodcast.podcast_id.in_(requested)
            )
        )
        assigned = set(assigned_result.scalars())
        to_add = [podcast_id for podcast_id in requested if podcast_id in known and podcast_id not in assigned]

    for podcast_id in to_add:
        max_position += 1
        db.add(PlaylistPodcast(playlist_id=playlist_id, podcast_id=podcast_id, position=max_position))
    added = len(to_add)

    try:
        await db.commit()  # persist before the response is sent (see get_db)
    except IntegrityError:
        await db.rollback()
        logger.info(f"Adding podcasts to playlist {playlist_id} lost a race with another add")
        raise HTTPException(
            status_code=409,
            detail="Those podcasts were being added to this playlist at the same time. Please refresh and try again.",
        ) from None

    return {"message": f"Added {added} podcast(s) to playlist", "added": added}


@router.delete("/{playlist_id}/podcasts/{podcast_id}", response_model=MessageResponse)
async def remove_podcast_from_playlist(
    playlist_id: PlaylistId,
    podcast_id: PodcastId,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Remove a podcast from a playlist."""
    await _get_owned_playlist(db, playlist_id, session.user_id)

    result = await db.execute(
        select(PlaylistPodcast).where(
            (PlaylistPodcast.playlist_id == playlist_id) & (PlaylistPodcast.podcast_id == podcast_id)
        )
    )
    assignment = result.scalar_one_or_none()

    if not assignment:
        raise HTTPException(status_code=404, detail="Podcast not assigned to this playlist")

    await db.delete(assignment)
    await db.commit()  # persist before the response is sent (see get_db)

    return {"message": "Podcast removed from playlist"}


@router.put("/{playlist_id}/podcasts/reorder", response_model=MessageResponse)
async def reorder_playlist_podcasts(
    playlist_id: PlaylistId,
    data: PlaylistPodcastReorder,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Reorder podcasts within a playlist.

    The podcast_ids list defines the new order. Position is assigned
    based on the index in the list (1-based). It must name every assigned
    podcast exactly once: a partial or repeated list would leave two rows on
    the same position, so either is refused with a 400 and nothing changes.
    """
    await _get_owned_playlist(db, playlist_id, session.user_id)

    result = await db.execute(select(PlaylistPodcast).where(PlaylistPodcast.playlist_id == playlist_id))
    assignments = {assignment.podcast_id: assignment for assignment in result.scalars()}

    requested = data.podcast_ids
    if len(set(requested)) != len(requested):
        raise HTTPException(status_code=400, detail="Each podcast can only appear once in the new order")
    unknown = [podcast_id for podcast_id in requested if podcast_id not in assignments]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Podcast {unknown[0]} is not assigned to this playlist",
        )
    if len(requested) != len(assignments):
        raise HTTPException(
            status_code=400,
            detail="The new order must include every podcast in this playlist",
        )

    for position, podcast_id in enumerate(requested, start=1):
        assignments[podcast_id].position = position

    await db.commit()  # persist before the response is sent (see get_db)

    return {"message": "Podcasts reordered"}


# --- Playlist run endpoints ---

# The opt-in for an async run (issue #242): RFC 7240's ``Prefer:
# respond-async``. Without it a run is served synchronously, exactly as
# before, because installed iOS builds send no such header and decode the
# synchronous response.
RESPOND_ASYNC = "respond-async"

RUN_ACCEPTED_RESPONSES: dict[int | str, dict] = {
    202: {
        "model": RunAcceptedResponse,
        "description": "With `Prefer: respond-async`: the run has started; poll `Location`.",
    }
}


def _wants_async(request: Request) -> bool:
    """Whether the client asked for an async run with ``Prefer: respond-async``."""
    prefer = request.headers.get("prefer")
    # isinstance: tests call the handlers with a MagicMock request.
    return isinstance(prefer, str) and RESPOND_ASYNC in (p.strip().lower() for p in prefer.split(","))


async def _accept_async_run(
    stack: AsyncExitStack,
    work: Callable[[SyncLogRun], Awaitable[None]],
    message: str,
) -> JSONResponse:
    """Record the run and hand it, with the lock ``stack`` holds, to a background task.

    ``stack`` already holds ``playlist_write_lock``; the run's SyncLog row is
    added to it here and the background task closes it, so the lock is never
    free between the 202 and the work. If anything fails before the task owns
    the stack, the stack is closed here and the lock released.
    """
    try:
        run = await stack.enter_async_context(sync_log_run(manual_run.MANUAL_PLAYLIST_UPDATE_JOB_TYPE))
        if run.id is None:
            # Without a row there is nothing to poll, so don't start a run
            # the client could never see the end of.
            run.fail("Could not record the run; it was not started.")
            raise HTTPException(status_code=503, detail="Could not start the run. Please try again.")
        manual_run.start_in_background(stack, run, work)
    except BaseException:
        await stack.aclose()
        raise

    return JSONResponse(
        status_code=202,
        content=RunAcceptedResponse(run_id=run.id, status=SyncStatus.RUNNING.value, message=message).model_dump(),
        headers={"Location": f"/api/jobs/runs/{run.id}", "Preference-Applied": RESPOND_ASYNC},
    )


@router.post(
    "/{playlist_id}/run",
    response_model=RunPlaylistResponse,
    # skipped and partial are only sent when set, as before the model existed.
    response_model_exclude_unset=True,
    responses=RUN_ACCEPTED_RESPONSES,
)
@limiter.limit("3/10minutes")
async def run_playlist_update(
    request: Request,
    playlist_id: PlaylistId,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Manually trigger a playlist update.

    Synchronous unless the request sends ``Prefer: respond-async``, which
    gets a ``202`` with a run id to poll at ``GET /api/jobs/runs/{id}``
    (issue #242). Either way the run takes the write lock before anything
    else (409 if it stays busy) and is recorded in SyncLog as
    ``manual_playlist_update``.

    Disabled playlists are refused with a 409 — see the ``is_enabled`` gates
    below (issue #239): once up front, and again under the write lock.

    ``/run-all`` needs no such re-read: ``update_all_playlists`` runs its
    ``is_enabled`` query inside the lock, as the daily job does.
    """
    playlist = await _get_owned_playlist(db, playlist_id, session.user_id)

    # Disabled means "never written to on Spotify" — by the daily rebuild, by
    # the cleanup job, and by a manual run too (issue #239). Refuse here
    # rather than silently skipping, so a client that offers the button at
    # all gets told why nothing happened.
    if not playlist.is_enabled:
        raise HTTPException(status_code=409, detail=DISABLED_PLAYLIST_DETAIL)

    user = await _get_user(db, session.user_id)
    # Read before the run: a failed build rolls the session back, which expires
    # every loaded row, the login session included.
    user_id = user.id

    if _wants_async(request):
        stack = AsyncExitStack()
        # Taken here, in the request, so the 409 still reaches the client.
        await stack.enter_async_context(_playlist_write_lock())
        try:
            # The same re-check as the synchronous path below, under the lock.
            await db.refresh(playlist)
            if not playlist.is_enabled:
                raise HTTPException(status_code=409, detail=DISABLED_PLAYLIST_DETAIL)
        except BaseException:
            await stack.aclose()
            raise

        async def work(run: SyncLogRun) -> None:
            await manual_run.run_one_playlist(run, user_id, playlist_id)

        return await _accept_async_run(stack, work, f"Updating playlist '{playlist.name}'")

    # Build and update the playlist — use the same TokenManager-based
    # plumbing as the scheduled job so manual runs also get just-in-time
    # token refresh at the write boundary (issue #89, AC #5).
    # Take the shared write lock so a manual run serialises against
    # the daily rebuild and the cleanup job (issue #89, PR3, AC #3).
    async with _playlist_write_lock():
        # The check above ran before the wait, and PATCH /playlists/{id}
        # doesn't take this lock — so re-read the row now. A playlist
        # disabled while this request queued behind the daily rebuild must
        # not be written either (issue #239).
        await db.refresh(playlist)
        if not playlist.is_enabled:
            raise HTTPException(status_code=409, detail=DISABLED_PLAYLIST_DETAIL)

        async with sync_log_run(manual_run.MANUAL_PLAYLIST_UPDATE_JOB_TYPE) as run:
            builder = PlaylistBuilder(
                db,
                user,
                token_manager=TokenManager(user.id),
                max_retry_after=REQUEST_MAX_RETRY_AFTER_SECONDS,
            )
            result = await builder.update_playlist(playlist)
            manual_run.record_outcome(run, [result], message=manual_run.single_run_message(result))

    # Persist the builder's flushed writes (last_updated_at) before the
    # response is sent (see get_db). No-op on the failure path.
    await db.commit()

    if error := manual_run.reauth_error([result]):
        raise await sign_out_for_reauth(db, user_id, error)

    if not result.success and not result.partial:
        # Log the detail; don't hand raw exception text to the client (issue #161).
        logger.error(f"Manual run failed for playlist '{playlist.name}': {result.error}")
        raise HTTPException(status_code=500, detail=manual_run.GENERIC_FAILURE)

    response: dict = {
        "message": manual_run.single_run_message(result),
        "playlist_id": playlist_id,
        "episode_count": result.episode_count,
    }
    if result.skipped:
        # Disabled after the re-check above — update_playlist left it
        # untouched, so say so rather than claiming an update (issue #239).
        response["skipped"] = True
    elif result.partial:
        # The playlist was written, just from incomplete data — the message
        # names the podcasts we couldn't reach, which is ours, not an
        # arbitrary exception string.
        response["partial"] = True
    return response


@router.post("/run-all", response_model=RunAllPlaylistsResponse, responses=RUN_ACCEPTED_RESPONSES)
@limiter.limit("1/5minutes")
async def run_all_playlist_updates(
    request: Request,
    session: Session = Depends(validate_csrf_token),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Manually trigger all enabled playlist updates.

    Synchronous unless the request sends ``Prefer: respond-async``; see
    :func:`run_playlist_update`.
    """
    user = await _get_user(db, session.user_id)
    # Read before the run: a failed build rolls the session back, which expires
    # every loaded row, the login session included.
    user_id = user.id

    if _wants_async(request):
        stack = AsyncExitStack()
        await stack.enter_async_context(_playlist_write_lock())

        async def work(run: SyncLogRun) -> None:
            await manual_run.run_all_playlists(run, user_id)

        return await _accept_async_run(stack, work, "Updating all enabled playlists")

    # Update all playlists — same plumbing as the scheduled job (issue #89).
    # Take the shared write lock so manual fan-out serialises against the
    # daily rebuild and the cleanup job (issue #89, PR3, AC #3).
    async with _playlist_write_lock(), sync_log_run(manual_run.MANUAL_PLAYLIST_UPDATE_JOB_TYPE) as run:
        builder = PlaylistBuilder(
            db,
            user,
            token_manager=TokenManager(user.id),
            max_retry_after=REQUEST_MAX_RETRY_AFTER_SECONDS,
        )
        results = await builder.update_all_playlists()
        manual_run.record_outcome(run, results, message=manual_run.run_all_message(results))

    # Persist the builder's flushed writes (last_updated_at) before the
    # response is sent (see get_db).
    await db.commit()

    # An unusable sign-in fails every playlist the same way, and only a
    # fresh one fixes it (issues #308 and #432).
    if error := manual_run.reauth_error(results):
        raise await sign_out_for_reauth(db, user_id, error)

    # Log the detail; don't hand raw exception text to the client (issue #161).
    # Partial results keep their message — it names the podcasts we couldn't
    # reach, which is ours, not an arbitrary exception string.
    for r in results:
        if not r.success and not r.partial:
            logger.error(f"Manual run-all failed for playlist '{r.playlist_name}': {r.error}")

    return {
        "message": manual_run.run_all_message(results),
        "results": [manual_run.result_entry(r) for r in results],
    }
