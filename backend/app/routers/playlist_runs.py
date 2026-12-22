"""Manual playlist runs: one playlist, or all of them.

Separate from the ``playlists`` router, which manages the playlists
themselves. The work a run does is in ``app.jobs.manual_run``.
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.jobs import manual_run
from app.jobs.sync_log import SyncLogRun, sync_log_run
from app.models.session import Session
from app.models.sync_log import SyncStatus
from app.observability import log_old_client
from app.rate_limit import limiter
from app.routers._deps import PlaylistId, get_owned_playlist, get_user, playlist_write_lock_or_409, sign_out_for_reauth
from app.routers.auth import validate_csrf_token
from app.schemas.playlist import RunAcceptedResponse, RunAllPlaylistsResponse, RunPlaylistResponse
from app.services.playlist_builder import PlaylistBuilder
from app.services.spotify import REQUEST_MAX_RETRY_AFTER_SECONDS
from app.services.token_manager import TokenManager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/playlists", tags=["Playlist runs"])

# Refusal for a manual run of a disabled playlist (issue #239). Checked twice:
# once up front, and again once the write lock is held.
DISABLED_PLAYLIST_DETAIL = "This playlist is disabled. Enable it to run it."


# The opt-in for an async run (issue #242): RFC 7240's ``Prefer:
# respond-async``. Without it a run is served synchronously, exactly as
# before, for iOS builds up to 14, which send no such header and decode the
# synchronous response. When it can go: docs/old-app-versions.md.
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
    playlist = await get_owned_playlist(db, playlist_id, session.user_id)

    # Disabled means "never written to on Spotify" — by the daily rebuild, by
    # the cleanup job, and by a manual run too (issue #239). Refuse here
    # rather than silently skipping, so a client that offers the button at
    # all gets told why nothing happened.
    if not playlist.is_enabled:
        raise HTTPException(status_code=409, detail=DISABLED_PLAYLIST_DETAIL)

    user = await get_user(db, session.user_id)
    # Read before the run: a failed build rolls the session back, which expires
    # every loaded row, the login session included.
    user_id = user.id

    if _wants_async(request):
        stack = AsyncExitStack()
        # Taken here, in the request, so the 409 still reaches the client.
        await stack.enter_async_context(playlist_write_lock_or_409())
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

    log_old_client("sync_run")
    # Build and update the playlist — use the same TokenManager-based
    # plumbing as the scheduled job so manual runs also get just-in-time
    # token refresh at the write boundary (issue #89, AC #5).
    # Take the shared write lock so a manual run serialises against
    # the daily rebuild and the cleanup job (issue #89, PR3, AC #3).
    async with playlist_write_lock_or_409():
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
    user = await get_user(db, session.user_id)
    # Read before the run: a failed build rolls the session back, which expires
    # every loaded row, the login session included.
    user_id = user.id

    if _wants_async(request):
        stack = AsyncExitStack()
        await stack.enter_async_context(playlist_write_lock_or_409())

        async def work(run: SyncLogRun) -> None:
            await manual_run.run_all_playlists(run, user_id)

        return await _accept_async_run(stack, work, "Updating all enabled playlists")

    log_old_client("sync_run")
    # Update all playlists — same plumbing as the scheduled job (issue #89).
    # Take the shared write lock so manual fan-out serialises against the
    # daily rebuild and the cleanup job (issue #89, PR3, AC #3).
    async with playlist_write_lock_or_409(), sync_log_run(manual_run.MANUAL_PLAYLIST_UPDATE_JOB_TYPE) as run:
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
