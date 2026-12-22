"""Spotify Web API client service."""

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any

import httpx

from app import metrics
from app.config import get_settings
from app.services.credentials import SpotifySignInExpiredError

logger = logging.getLogger(__name__)

SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"

# Per-phase httpx timeout. Spotify can take several seconds over a page of
# episodes with resume points, longer than httpx's own 5s default.
HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)

MAX_RETRIES = 3

# Failures that say nothing about the request itself, so the same request can
# simply be sent again (issue #434). Only for methods that are safe to repeat:
# a POST that timed out may have gone through, and creating a playlist or
# appending to one twice leaves duplicates.
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
IDEMPOTENT_METHODS = frozenset({"GET", "PUT", "DELETE"})
# Pause before the first such retry; doubles for each one after it.
TRANSIENT_RETRY_DELAY_SECONDS = 1.0

# Sliding-window soft throttle. We track the last 30 seconds of request
# timestamps and, once the window is full, wait for the oldest surplus
# timestamp to age out before issuing the next request — keeps us well
# under Spotify's actual 429 line without bursting.
RATE_LIMIT_WINDOW_SECONDS = 30.0
RATE_LIMIT_THRESHOLD = 150
# Floor for the computed wait; the real duration comes from the window.
SOFT_THROTTLE_SLEEP_SECONDS = 0.1

# In ``cleanup_mode``, we abort the run if Spotify asks us to wait longer
# than this — the daily rebuild has priority and we don't want a stuck
# cleanup loop holding the rate-limit budget hostage.
CLEANUP_MODE_RETRY_AFTER_LIMIT = 60

# Longest Retry-After we will sleep through. Above this the request fails
# fast with the 429 rather than sleeping the cap and retrying into another
# 429 — a playlist build holds ``playlist_write_lock`` while it waits.
MAX_RETRY_AFTER_SECONDS = 300

# The same cap for a client serving an HTTP request (``routers/_deps.py`` and
# the manual playlist runs). A job can afford to wait minutes; a request
# sleeping that long holds its lock and a connection well past any proxy
# timeout, so it fails fast and the user retries (issue #314).
REQUEST_MAX_RETRY_AFTER_SECONDS = 10

# Sliding-window throttle state, shared by every ``SpotifyService`` in the
# process. Spotify's limit applies to the app as a whole, so a manual sync
# and a scheduled job running together have to pace against one window;
# with a window each, both could run at full speed (issue #314). Same
# single-process assumption as the locks in ``jobs/locks.py``.
_shared_request_timestamps: deque[float] = deque()

# The ``fields`` mask for a playlist's items: just enough to spot played ones.
_ENTRY_FIELDS = "(uri,resume_point(fully_played))"
PLAYLIST_ITEMS_FIELDS = f"items(item{_ENTRY_FIELDS},track{_ENTRY_FIELDS}),next,total"

# A multi-batch playlist replace that fails after its first write is retried
# once as a whole (see ``replace_playlist_items``).
REPLACE_PLAYLIST_ATTEMPTS = 2


class CleanupBudgetExceeded(Exception):
    """Raised when a cleanup-mode request hits a Retry-After above the cleanup limit.

    The 5-minute cleanup loop must yield to the daily rebuild rather than
    sleep for minutes; the scheduler catches this and finalises the run
    with a clear SyncLog entry (issue #89).
    """


class PlaylistTruncatedError(Exception):
    """A multi-batch replace failed after it had overwritten the playlist.

    Spotify has no transactional replace, so the playlist holds only the
    batches written so far. Raised ``from`` the error that stopped it.
    """


def playlist_entry_content(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    """The episode or track in a playlist entry, or None if it is unavailable."""
    return ((entry or {}).get("item") or (entry or {}).get("track")) or None


def new_http_client() -> httpx.AsyncClient:
    """An httpx client set up for Spotify; every client is made here."""
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT)


def _is_invalid_grant(response: httpx.Response) -> bool:
    """Whether the token endpoint said the refresh token is no longer valid.

    Its other 400s (``invalid_client``, ``invalid_request``) are a fault in
    this server's configuration, which signing in again would not fix.
    """
    if response.status_code != 400:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("error") == "invalid_grant"


class SpotifyService:
    """Async client for Spotify Web API.

    Can be used as an async context manager to reuse a single httpx.AsyncClient
    across multiple calls, reducing connection overhead::

        async with SpotifyService(access_token=token) as spotify:
            shows = await spotify.get_user_shows()
            episodes = await spotify.get_show_episodes(show_id)

    When used without the context manager, each method creates (and closes) its
    own client for backward compatibility.
    """

    def __init__(
        self,
        access_token: str | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        max_retry_after: int = MAX_RETRY_AFTER_SECONDS,
        on_unauthorized: Callable[[str | None], Awaitable[str]] | None = None,
    ) -> None:
        """Initialize Spotify service.

        Args:
            access_token: Optional access token for authenticated requests.
            client: Optional shared httpx.AsyncClient to reuse across calls.
            max_retry_after: Longest 429 ``Retry-After`` (seconds) to sleep
                through before giving up. Request paths pass
                :data:`REQUEST_MAX_RETRY_AFTER_SECONDS`.
            on_unauthorized: Optional 401 recovery for every call made through
                this instance, usually ``TokenManager.force_refresh``. Takes
                the rejected token (``None`` if none was sent) and returns a
                new one. Covers a token that expires, or is revoked, between
                the caller's check and the request (issue #89).
        """
        self._access_token = access_token
        self._settings = get_settings()
        self._client = client
        self._owns_client = False

        self._max_retry_after = max_retry_after
        self._on_unauthorized = on_unauthorized

        # Sliding-window throttle state (issue #89, PR2): one window for the
        # whole process, see ``_shared_request_timestamps``. The call counter
        # below stays per instance, since it reports one run's traffic.
        self._request_timestamps = _shared_request_timestamps
        self.api_calls_used: int = 0

    async def __aenter__(self) -> "SpotifyService":
        """Enter async context manager, creating a shared client if needed."""
        if self._client is None:
            self._client = new_http_client()
            self._owns_client = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit async context manager, closing the client if we own it."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
            self._owns_client = False

    def _get_client_contextmanager(self) -> "_ClientContextManager":
        """Return a context manager that yields the shared client or a new one."""
        return _ClientContextManager(self._client)

    def set_access_token(self, access_token: str) -> None:
        """Swap in a fresh bearer token for subsequent requests."""
        self._access_token = access_token

    async def _throttle_if_needed(self) -> None:
        """Soft-throttle before issuing a request if the sliding window is hot.

        Drops timestamps that have aged out of ``RATE_LIMIT_WINDOW_SECONDS``,
        then — if the window still holds at least ``RATE_LIMIT_THRESHOLD``
        entries — sleeps until the oldest surplus entry has aged out, so the
        window genuinely has room for the request about to be issued.

        No loop is needed: :meth:`_issue_request` runs this before *every*
        request, so one slot is freed per request and a sustained burst is
        paced by the window itself. The previous fixed 0.1s nap simply let
        bursts sail past the threshold (issue #182).
        """
        now = time.monotonic()
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS
        while self._request_timestamps and self._request_timestamps[0] <= cutoff:
            self._request_timestamps.popleft()

        if len(self._request_timestamps) < RATE_LIMIT_THRESHOLD:
            return

        # Timestamps are appended in issue order, so index ``overflow`` is
        # the newest entry that must age out before the window drops below
        # the threshold. Waiting until it crosses ``cutoff`` evicts exactly
        # ``overflow + 1`` entries on the next pass.
        overflow = len(self._request_timestamps) - RATE_LIMIT_THRESHOLD
        wait = self._request_timestamps[overflow] - cutoff
        await asyncio.sleep(max(wait, SOFT_THROTTLE_SLEEP_SECONDS))

    @property
    def _headers(self) -> dict[str, str]:
        """Get headers for API requests."""
        headers = {"Content-Type": "application/json"}
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    async def _issue_request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        **kwargs,
    ) -> httpx.Response:
        """Soft-throttle, count, then issue a single request.

        Centralised so the 429-retry path and the 401-retry path both
        contribute to ``api_calls_used`` and both feed the sliding
        window — otherwise a retry storm wouldn't register as traffic.
        """
        await self._throttle_if_needed()
        self._request_timestamps.append(time.monotonic())
        self.api_calls_used += 1
        try:
            response = await client.request(method, url, **kwargs)
        except Exception:
            metrics.SPOTIFY_API_CALLS.labels(status="error").inc()
            raise
        metrics.SPOTIFY_API_CALLS.labels(status=str(response.status_code)).inc()
        return response

    async def _request_with_retry(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        cleanup_mode: bool = False,
        **kwargs,
    ) -> httpx.Response:
        """Make an HTTP request, retrying rate limits and transient failures.

        Issues at most MAX_RETRIES attempts in total (one initial request plus
        MAX_RETRIES - 1 retries). A 429 is retried after Spotify's Retry-After.
        A network error or a :data:`TRANSIENT_STATUSES` answer is retried after
        a short, growing pause, but only for :data:`IDEMPOTENT_METHODS`
        (issue #434). Every attempt counts towards ``api_calls_used``.

        If the instance has ``on_unauthorized`` and the server responds 401, the
        callback is invoked with the rejected token to obtain a fresh bearer
        token, the ``Authorization`` header on the request is rewritten, and
        the request is retried **once** (not part of the normal retry loop).
        The new token is also kept on the instance so later calls use it.
        Without the callback, 401 stays a hard failure — existing behaviour.

        A 429 whose ``Retry-After`` exceeds the instance's ``max_retry_after``
        (:data:`MAX_RETRY_AFTER_SECONDS` unless the caller chose a shorter one)
        is not slept through: the 429 is raised straight away as an
        ``httpx.HTTPStatusError``.

        In ``cleanup_mode`` (issue #89, PR2) a 429 with ``Retry-After`` above
        :data:`CLEANUP_MODE_RETRY_AFTER_LIMIT` raises
        :class:`CleanupBudgetExceeded` instead of sleeping — the cleanup
        loop should yield to the daily rebuild rather than hold the
        budget for minutes.

        Args:
            client: The httpx client to use.
            method: HTTP method (GET, POST, PUT, DELETE).
            url: Request URL.
            cleanup_mode: When True, bail out on long Retry-After waits
                instead of sleeping.
            **kwargs: Additional arguments passed to the request.

        Returns:
            The HTTP response.

        Raises:
            CleanupBudgetExceeded: ``cleanup_mode=True`` and Spotify
                returned 429 with Retry-After above the cleanup limit.
        """
        can_repeat = method.upper() in IDEMPOTENT_METHODS
        attempt = 1
        while True:
            last_attempt = attempt >= MAX_RETRIES
            try:
                response = await self._issue_request(client, method, url, **kwargs)
            except httpx.TransportError as e:
                if last_attempt or not can_repeat:
                    raise
                await self._pause_before_retry(attempt, type(e).__name__)
                attempt += 1
                continue

            if response.status_code in TRANSIENT_STATUSES and can_repeat and not last_attempt:
                await self._pause_before_retry(attempt, str(response.status_code))
                attempt += 1
                continue

            if response.status_code != 429 or last_attempt:
                break
            try:
                raw_retry_after = int(response.headers.get("Retry-After", "5"))
            except ValueError:
                # Retry-After may legally be an HTTP-date; we don't parse
                # dates, so fall back to a short default (issue #182).
                raw_retry_after = 5

            if cleanup_mode and raw_retry_after > CLEANUP_MODE_RETRY_AFTER_LIMIT:
                # The daily rebuild has priority; surface this so the
                # scheduler can finalise the run with a SyncLog row.
                raise CleanupBudgetExceeded(
                    f"Spotify Retry-After {raw_retry_after}s exceeds cleanup limit {CLEANUP_MODE_RETRY_AFTER_LIMIT}s"
                )

            if raw_retry_after > self._max_retry_after:
                # Sleeping the cap and retrying only earns another 429 while
                # holding the caller's locks; give up now and let the 429
                # surface through raise_for_status below.
                logger.warning(
                    f"Spotify requested {raw_retry_after}s wait — over the {self._max_retry_after}s cap, not retrying"
                )
                break
            retry_after = raw_retry_after
            attempt += 1
            logger.warning(f"Rate limited by Spotify, waiting {retry_after}s before attempt {attempt}/{MAX_RETRIES}")
            await asyncio.sleep(retry_after)

        # Single 401 recovery attempt: refresh the token via the callback and
        # retry once. We do this AFTER the 429 loop so a rate-limited refresh
        # doesn't burn the one retry.
        if response.status_code == 401 and self._on_unauthorized is not None:
            logger.warning("Spotify 401 — refreshing token and retrying once")
            headers = dict(kwargs.get("headers") or {})
            rejected_token = headers.get("Authorization", "").removeprefix("Bearer ") or None
            new_token = await self._on_unauthorized(rejected_token)
            # Keep the new token for every later call on this instance, not
            # just this retry — otherwise each later batch of a multi-request
            # write 401s and refreshes again.
            self._access_token = new_token
            headers["Authorization"] = f"Bearer {new_token}"
            kwargs["headers"] = headers
            response = await self._issue_request(client, method, url, **kwargs)

        response.raise_for_status()
        return response

    @staticmethod
    async def _pause_before_retry(attempt: int, reason: str) -> None:
        delay = TRANSIENT_RETRY_DELAY_SECONDS * 2 ** (attempt - 1)
        logger.warning(
            f"Spotify request failed ({reason}), waiting {delay}s before attempt {attempt + 1}/{MAX_RETRIES}"
        )
        await asyncio.sleep(delay)

    async def exchange_code_for_tokens(self, code: str, code_verifier: str | None = None) -> dict[str, Any]:
        """Exchange authorization code for access and refresh tokens.

        Args:
            code: The authorization code from Spotify OAuth callback.
            code_verifier: PKCE code verifier that matches the `code_challenge`
                sent on the authorize request. Required whenever the authorize
                call included a challenge.

        Returns:
            Dictionary containing access_token, refresh_token, expires_in.
        """
        data: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._settings.SPOTIFY_REDIRECT_URI,
        }
        if code_verifier is not None:
            data["code_verifier"] = code_verifier

        async with self._get_client_contextmanager() as client:
            response = await client.post(
                SPOTIFY_TOKEN_URL,
                data=data,
                auth=(
                    self._settings.SPOTIFY_CLIENT_ID,
                    self._settings.SPOTIFY_CLIENT_SECRET,
                ),
            )
            response.raise_for_status()
            payload = response.json()

            # Calculate absolute expiration time
            expires_at = datetime.now(UTC) + timedelta(seconds=payload["expires_in"])

            return {
                "access_token": payload["access_token"],
                "refresh_token": payload["refresh_token"],
                "expires_at": expires_at,
            }

    async def refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        """Refresh the access token using a refresh token.

        Args:
            refresh_token: The refresh token.

        Returns:
            Dictionary containing new access_token and expires_at.

        Raises:
            SpotifySignInExpiredError: Spotify no longer accepts the refresh
                token, so only a fresh sign-in helps. Any other failure (a
                429, a 5xx, a network error) says nothing about the token and
                raises the usual ``httpx`` error.
        """
        async with self._get_client_contextmanager() as client:
            response = await client.post(
                SPOTIFY_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
                auth=(
                    self._settings.SPOTIFY_CLIENT_ID,
                    self._settings.SPOTIFY_CLIENT_SECRET,
                ),
            )
            if _is_invalid_grant(response):
                raise SpotifySignInExpiredError("Spotify rejected the stored refresh token (invalid_grant)")
            response.raise_for_status()
            data = response.json()

            expires_at = datetime.now(UTC) + timedelta(seconds=data["expires_in"])

            return {
                "access_token": data["access_token"],
                "refresh_token": data.get("refresh_token", refresh_token),
                "expires_at": expires_at,
            }

    async def get_current_user(self) -> dict[str, Any]:
        """Get the current user's Spotify profile.

        Returns:
            User profile data from Spotify.
        """
        async with self._get_client_contextmanager() as client:
            response = await self._request_with_retry(
                client,
                "GET",
                f"{SPOTIFY_API_BASE}/me",
                headers=self._headers,
            )
            return response.json()

    async def get_user_shows(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Get user's saved/subscribed podcasts (shows).

        Args:
            limit: Maximum number of shows to return (max 50).
            offset: Index of the first show to return.

        Returns:
            Paginated list of saved shows.
        """
        async with self._get_client_contextmanager() as client:
            resp = await self._request_with_retry(
                client,
                "GET",
                f"{SPOTIFY_API_BASE}/me/shows",
                headers=self._headers,
                params={"limit": limit, "offset": offset},
            )
            return resp.json()

    async def get_show_episodes(self, show_id: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """Get episodes for a specific show.

        Args:
            show_id: Spotify show ID.
            limit: Maximum number of episodes to return (max 50).
            offset: Index of the first episode to return.

        Returns:
            Paginated list of episodes.
        """
        async with self._get_client_contextmanager() as client:
            resp = await self._request_with_retry(
                client,
                "GET",
                f"{SPOTIFY_API_BASE}/shows/{show_id}/episodes",
                headers=self._headers,
                params={
                    "limit": limit,
                    "offset": offset,
                    "market": "from_token",
                },
            )
            return resp.json()

    async def create_playlist(
        self,
        name: str,
        description: str = "",
        public: bool = False,
    ) -> dict[str, Any]:
        """Create a new playlist.

        Args:
            name: Playlist name.
            description: Playlist description.
            public: Whether the playlist should be public.

        Returns:
            Created playlist data.
        """
        async with self._get_client_contextmanager() as client:
            response = await self._request_with_retry(
                client,
                "POST",
                f"{SPOTIFY_API_BASE}/me/playlists",
                headers=self._headers,
                json={
                    "name": name,
                    "description": description,
                    "public": public,
                },
            )
            return response.json()

    async def update_playlist_details(
        self,
        playlist_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        """Change a playlist's name and/or description (``PUT /playlists/{id}``).

        Args:
            playlist_id: Spotify playlist ID.
            name: New name, or None to leave it unchanged.
            description: New description, or None to leave it unchanged.

        Raises:
            httpx.HTTPStatusError: If the request fails.
        """
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if description is not None:
            body["description"] = description
        if not body:
            return

        async with self._get_client_contextmanager() as client:
            await self._request_with_retry(
                client,
                "PUT",
                f"{SPOTIFY_API_BASE}/playlists/{playlist_id}",
                headers=self._headers,
                json=body,
            )

    async def unfollow_playlist(
        self,
        playlist_id: str,
    ) -> None:
        """Remove a playlist from the user's library (``DELETE /me/library``).

        Spotify has no "delete playlist" endpoint — unfollowing a playlist
        you own is how it is deleted from your library.

        Args:
            playlist_id: Spotify playlist ID.

        Raises:
            httpx.HTTPStatusError: If the request fails.
        """
        await self._remove_from_library(f"spotify:playlist:{playlist_id}")

    async def replace_playlist_items(
        self,
        playlist_id: str,
        uris: list[str],
    ) -> None:
        """Replace all items in a playlist.

        Args:
            playlist_id: Spotify playlist ID.
            uris: List of Spotify URIs (e.g., spotify:episode:xxx).

        Note:
            Over 100 URIs this is a PUT followed by POST appends, and
            Spotify offers no transactional replace — a failed append
            batch leaves the playlist truncated to the URIs written so
            far (issue #182). So a failure *after* the PUT landed retries
            the whole replace once, which usually repairs a transient
            error on the spot instead of leaving the playlist short until
            the next run. A 429 is not retried: the request layer has
            already waited out what Spotify allowed. A failure of the PUT
            itself leaves the playlist unchanged and is raised as is.

        Raises:
            PlaylistTruncatedError: the playlist was overwritten, but not
                everything could be appended.
        """
        url = f"{SPOTIFY_API_BASE}/playlists/{playlist_id}/items"
        # Spotify limits to 100 items per request: PUT the first batch
        # (replacing everything), then POST-append the rest.
        batches = [uris[i : i + 100] for i in range(0, len(uris), 100)] or [[]]
        async with self._get_client_contextmanager() as client:
            truncated = False
            for attempt in range(REPLACE_PLAYLIST_ATTEMPTS):
                replaced = False
                try:
                    for index, batch in enumerate(batches):
                        await self._request_with_retry(
                            client,
                            "PUT" if index == 0 else "POST",
                            url,
                            headers=self._headers,
                            json={"uris": batch},
                        )
                        replaced = True
                    return
                except Exception as e:
                    rate_limited = isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429
                    truncated = truncated or replaced
                    if not replaced or rate_limited or attempt + 1 >= REPLACE_PLAYLIST_ATTEMPTS:
                        if truncated:
                            raise PlaylistTruncatedError(f"Playlist {playlist_id} was only partly written") from e
                        raise
                    logger.warning(
                        f"Playlist {playlist_id} left truncated by a failed append ({e}); retrying the replace"
                    )

    async def remove_tracks_from_playlist(
        self,
        playlist_id: str,
        uris: list[str],
        *,
        cleanup_mode: bool = False,
    ) -> None:
        """Remove tracks from a playlist.

        Args:
            playlist_id: Spotify playlist ID.
            uris: List of Spotify URIs to remove (e.g., spotify:episode:xxx).
            cleanup_mode: When True, abort on long Retry-After waits (PR2).
        """
        async with self._get_client_contextmanager() as client:
            body = json.dumps({"items": [{"uri": uri} for uri in uris]})
            await self._request_with_retry(
                client,
                "DELETE",
                f"{SPOTIFY_API_BASE}/playlists/{playlist_id}/items",
                headers={**self._headers, "Content-Type": "application/json"},
                content=body,
                cleanup_mode=cleanup_mode,
            )

    async def get_playlist_tracks(
        self,
        playlist_id: str,
        limit: int = 50,
        offset: int = 0,
        *,
        cleanup_mode: bool = False,
    ) -> dict[str, Any]:
        """Get all tracks/episodes in a playlist.

        Args:
            playlist_id: Spotify playlist ID.
            limit: Maximum number of tracks to return (max 50).
            offset: Index of the first track to return.

        Returns:
            Paginated list of tracks in the playlist.

        Note:
            Each entry holds its episode under ``item``. ``track`` is the
            deprecated name for the same thing; it is still requested in case
            an entry only has that (issue #433). Read entries with
            :func:`playlist_entry_content`.
        """
        async with self._get_client_contextmanager() as client:
            resp = await self._request_with_retry(
                client,
                "GET",
                f"{SPOTIFY_API_BASE}/playlists/{playlist_id}/items",
                headers=self._headers,
                params={
                    "limit": limit,
                    "offset": offset,
                    "fields": PLAYLIST_ITEMS_FIELDS,
                },
                cleanup_mode=cleanup_mode,
            )
            return resp.json()

    async def get_playlist(
        self,
        playlist_id: str,
    ) -> dict[str, Any]:
        """Get a playlist's identity and owner (not its items).

        Used to check ownership before linking an existing Spotify playlist,
        since every rebuild fully replaces its contents (issue #245).

        Args:
            playlist_id: Spotify playlist ID.

        Returns:
            Playlist data limited to ``id``, ``name`` and ``owner(id)``.
        """
        async with self._get_client_contextmanager() as client:
            resp = await self._request_with_retry(
                client,
                "GET",
                f"{SPOTIFY_API_BASE}/playlists/{playlist_id}",
                headers=self._headers,
                params={"fields": "id,name,owner(id)"},
            )
            return resp.json()

    async def get_user_playlists(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Get one page of the playlists the user owns or follows.

        Args:
            limit: Maximum number of playlists to return (max 50).
            offset: Index of the first playlist to return.

        Returns:
            Paginated list of simplified playlist objects.
        """
        async with self._get_client_contextmanager() as client:
            resp = await self._request_with_retry(
                client,
                "GET",
                f"{SPOTIFY_API_BASE}/me/playlists",
                headers=self._headers,
                params={"limit": limit, "offset": offset},
            )
            return resp.json()

    async def unfollow_show(
        self,
        show_id: str,
    ) -> None:
        """Unfollow/remove a show from the user's library.

        Args:
            show_id: Spotify show ID to unfollow.

        Raises:
            httpx.HTTPStatusError: If the request fails.
        """
        await self._remove_from_library(f"spotify:show:{show_id}")

    async def _remove_from_library(self, uri: str) -> None:
        """Remove one item from the user's library.

        Replaces ``DELETE /me/shows`` and ``DELETE /playlists/{id}/followers``,
        which Spotify removed in February 2026 (issue #433).
        """
        async with self._get_client_contextmanager() as client:
            await self._request_with_retry(
                client,
                "DELETE",
                f"{SPOTIFY_API_BASE}/me/library",
                headers=self._headers,
                params={"uris": uri},
            )


class _ClientContextManager:
    """Helper that yields an existing client or creates a temporary one."""

    def __init__(self, shared_client: httpx.AsyncClient | None) -> None:
        self._shared = shared_client
        self._temp: httpx.AsyncClient | None = None

    async def __aenter__(self) -> httpx.AsyncClient:
        if self._shared is not None:
            return self._shared
        self._temp = new_http_client()
        return self._temp

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._temp is not None:
            await self._temp.aclose()
            self._temp = None
