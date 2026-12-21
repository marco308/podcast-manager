"""Playlist builder service for generating playlist content based on assignments.

What each show contributes is decided per assignment through
``resolve_rule`` (limit + direction); the playlist decides how the
contributions are assembled (``arrangement`` + ``date_direction``). See
docs/design/assignment-rules.md.
"""

import logging
import random
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import httpx
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.playlist import (
    LAST_RUN_ERROR_MAX_LENGTH,
    Arrangement,
    DateDirection,
    LastRunStatus,
    PickFrom,
    Playlist,
    PlaylistKind,
)
from app.models.playlist_podcast import PlaylistPodcast
from app.models.podcast import Podcast
from app.models.sleep_episode import SleepEpisode
from app.models.user import User
from app.services.assignment_rules import ResolvedRule, resolve_rule
from app.services.credentials import find_reauth_error
from app.services.spotify import MAX_RETRY_AFTER_SECONDS, PlaylistTruncatedError, SpotifyService, new_http_client
from app.services.token_manager import TokenManager

logger = logging.getLogger(__name__)

# Per-show fetch cap. Bounds the work for an unlimited rule on a show with a
# huge back-catalogue; a limited rule stops as soon as it has enough.
MAX_EPISODES_PER_SHOW = 500
# Spotify's page size for /shows/{id}/episodes.
PAGE_SIZE = 50

# Decides whether a raw Spotify episode belongs in a build.
EpisodeFilter = Callable[[dict[str, Any] | None], bool]


def describe_build_failure(exc: BaseException) -> str:
    """A client-safe line for a failed build, stored as ``last_run_error``.

    Built from the exception's type and HTTP status, never its text, which
    can hold anything Spotify or a library put in it (issue #161).
    """
    if reauth_error := find_reauth_error(exc):
        return reauth_error.user_message
    if isinstance(exc, PlaylistBuildError):
        return "No podcast's episodes could be fetched, so the playlist was left unchanged."
    if isinstance(exc, PlaylistTruncatedError):
        return "Spotify failed partway through the update, so the playlist is missing episodes until the next one."
    http_error = _find_http_status_error(exc)
    if http_error is not None:
        status = http_error.response.status_code
        if status == 429:
            return "Spotify's rate limit was hit, so the playlist was left unchanged."
        if status == 401:
            return "Spotify refused the sign-in, so the playlist was left unchanged."
        return f"Spotify returned an error ({status}), so the playlist was left unchanged."
    return "The update failed, so the playlist was left unchanged. Check the server logs for details."


def _find_http_status_error(exc: BaseException) -> httpx.HTTPStatusError | None:
    """The first ``httpx.HTTPStatusError`` in ``exc``'s cause/context chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, httpx.HTTPStatusError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _unseen(episodes: list[dict[str, Any]], seen: set[str]) -> list[dict[str, Any]]:
    """``episodes`` without the unavailable (null) ones and those in ``seen``, which it adds to."""
    fresh = []
    for ep in episodes:
        ep_id = ep.get("id") if ep else None
        if ep_id and ep_id not in seen:
            seen.add(ep_id)
            fresh.append(ep)
    return fresh


def _clip(text: str) -> str:
    """Fit ``text`` into ``playlists.last_run_error``."""
    if len(text) <= LAST_RUN_ERROR_MAX_LENGTH:
        return text
    return text[: LAST_RUN_ERROR_MAX_LENGTH - 1] + "…"


def spotify_playlist_description(name: str) -> str:
    """Description written on the Spotify playlist (on create, and on rename)."""
    return f"{name} - auto-managed by Podcast Manager"


class EpisodeFetchError(Exception):
    """Raised when a podcast's episodes could not be fetched from Spotify.

    Previously a failed fetch was swallowed and reported as "no unplayed
    episodes", which is indistinguishable from a genuinely empty podcast —
    see :class:`PlaylistBuildError` for why that mattered (issue #145).
    """


class PlaylistBuildError(Exception):
    """Raised when a playlist's content could not be built safely.

    ``replace_playlist_items`` is a full replace: writing an empty URI list
    clears the playlist on Spotify. If *every* assigned podcast failed to
    fetch, an empty build is a transient upstream failure rather than a real
    "nothing to play", so we refuse to write it (issue #145).
    """


def parse_release_date(value: str | None) -> date:
    """Turn Spotify's mixed-precision ``release_date`` into a comparable date.

    Spotify reports ``release_date_precision`` of ``year``, ``month`` or
    ``day`` and formats the string accordingly: ``"2024"``, ``"2024-03"`` or
    ``"2024-03-15"``. Comparing those as raw strings puts ``"2024"`` before
    ``"2024-03"`` before any day in March — so an episode with only a year
    sorted ahead of everything else that year, whichever direction the
    playlist was ordered (issue #161). Missing components round down to the
    first month/day; an empty or unparseable value sorts as the earliest
    possible date so it lands at a predictable end of the list.
    """
    if not value:
        return date.min
    parts = value.split("-")
    if len(parts) > 3:
        # Anything beyond YYYY-MM-DD is not a Spotify precision; treat it as
        # unparseable rather than silently truncating to the first three.
        return date.min
    try:
        year = int(parts[0])
        month = int(parts[1]) if len(parts) > 1 else 1
        day = int(parts[2]) if len(parts) > 2 else 1
        return date(year, month, day)
    except (ValueError, IndexError):
        return date.min


def listed_oldest_first(items: list[dict[str, Any] | None]) -> bool:
    """Whether a page of a show's episodes runs oldest-first.

    Spotify lists most shows newest-first, but some (serials, typically) come
    back oldest-first, and nothing in the response says which. Code that
    assumed newest-first read a same-day tie backwards, so Bear Hunt's Ep 2
    played before Ep 1. The first and last dated episodes on the page decide;
    a page without two distinct dates reads as newest-first, Spotify's usual
    order. Undated episodes are skipped rather than compared as the earliest
    possible date.
    """
    dates = [d for ep in items if ep and (d := parse_release_date(ep.get("release_date"))) != date.min]
    return len(dates) >= 2 and dates[0] < dates[-1]


@dataclass
class Episode:
    """Simplified episode data for playlist building."""

    id: str
    uri: str
    name: str
    release_date: str
    duration_ms: int
    fully_played: bool
    show_id: str
    show_name: str

    @property
    def release_date_key(self) -> date:
        """Sort key for ``release_date`` that is safe across precisions."""
        return parse_release_date(self.release_date)


@dataclass
class PlaylistUpdateResult:
    """Result of a playlist update operation."""

    playlist_id: int
    playlist_name: str
    success: bool
    episode_count: int
    error: str | None = None
    # True when the playlist *was* written but from incomplete data — some
    # podcasts failed to fetch. Distinguishes "degraded" from "didn't run",
    # which callers report differently (issue #145).
    partial: bool = False
    # True when the playlist was deliberately left untouched because it is
    # disabled (issue #239). Not a failure: `success` stays True.
    skipped: bool = False
    # The exception behind a failed update, so the scheduler can classify
    # the failure from its type and HTTP status rather than from ``error``,
    # whose text includes user-chosen names like the playlist's.
    exception: BaseException | None = None


@dataclass
class AssignmentEntry:
    """A podcast together with its assignment row in a playlist."""

    podcast: Podcast
    assignment: PlaylistPodcast

    @property
    def position(self) -> int | None:
        return self.assignment.position


@dataclass
class ShowContribution:
    """What one assignment contributed to a build: its rule and its episodes."""

    show_id: str
    rule: ResolvedRule
    episodes: list[Episode]


class PlaylistBuilder:
    """Service for building and updating playlists based on direct assignments."""

    def __init__(
        self,
        db: AsyncSession,
        user: User,
        token_manager: TokenManager | None = None,
        *,
        max_retry_after: int = MAX_RETRY_AFTER_SECONDS,
    ) -> None:
        """Initialize playlist builder.

        Args:
            db: Database session.
            user: The user whose playlists to update.
            token_manager: Per-user token manager. If not supplied, one is
                constructed for ``user.id`` — this preserves backward
                compatibility with existing call sites while letting
                schedulers/routers inject a shared instance (issue #89).
            max_retry_after: Longest 429 ``Retry-After`` the build's Spotify
                client sleeps through. Manual runs pass the shorter request
                cap; the scheduled rebuild keeps the default.
        """
        self._db = db
        self._user = user
        self._token_manager = token_manager if token_manager is not None else TokenManager(user.id)
        self._max_retry_after = max_retry_after
        self._spotify: SpotifyService | None = None
        # One httpx client per build (see ``_shared_http_client``), so the
        # dozens of page reads reuse a connection instead of each opening one.
        self._http_client: httpx.AsyncClient | None = None
        # Draws ``pick_from = random`` samples; replaceable in tests.
        self._rng = random.Random()

    @asynccontextmanager
    async def _shared_http_client(self) -> AsyncIterator[None]:
        """Share one httpx client across every Spotify call made inside.

        Re-entrant: a nested use (``update_all_playlists`` → ``update_playlist``)
        keeps the outer client, which the outermost use closes.
        """
        if self._http_client is not None:
            yield
            return
        async with new_http_client() as client:
            self._http_client = client
            try:
                yield
            finally:
                self._http_client = None
                if self._spotify is not None:
                    self._spotify._client = None

    async def _get_spotify_client(self) -> SpotifyService:
        """Get authenticated Spotify client with a freshly-checked token.

        Call it again right before a write that follows a long read, so the
        write starts on a token with time left. A 401 in between is recovered
        by the client itself.
        """
        access_token = await self._token_manager.get_token(min_remaining_seconds=300)
        if self._spotify is None:
            self._spotify = SpotifyService(
                access_token=access_token,
                client=self._http_client,
                max_retry_after=self._max_retry_after,
                on_unauthorized=self._token_manager.force_refresh,
            )
        else:
            # Refresh the cached client's token so any subsequent reads
            # (and future shared-client write paths) see the new value.
            self._spotify.set_access_token(access_token)
            self._spotify._client = self._http_client
        return self._spotify

    async def _get_playlist_podcasts(self, playlist_id: int) -> list[AssignmentEntry]:
        """Get podcasts assigned to a playlist with their assignment rows, by position.

        Podcasts marked ``missing_since`` are left out: the show has left the
        user's Spotify library, so it should stop contributing episodes now
        rather than when the row is finally deleted. Marking starts a grace
        period of several days before deletion (issue #155), and for all of it
        the old build kept serving episodes from a show the user had
        unsubscribed from (issue #240). The assignment row is untouched, so a
        show that comes back inside the grace period returns to the playlist
        exactly as it was.

        Returns:
            List of AssignmentEntry ordered by position (nulls last, then name).
        """
        result = await self._db.execute(
            select(Podcast, PlaylistPodcast)
            .join(PlaylistPodcast, PlaylistPodcast.podcast_id == Podcast.id)
            .where((PlaylistPodcast.playlist_id == playlist_id) & (Podcast.missing_since.is_(None)))
            .order_by(
                PlaylistPodcast.position.is_(None),  # nulls last
                PlaylistPodcast.position,
                Podcast.name,
            )
        )
        return [AssignmentEntry(podcast=podcast, assignment=assignment) for podcast, assignment in result.all()]

    @staticmethod
    def _is_listenable(ep: dict[str, Any] | None) -> bool:
        """True for a playable, unrestricted episode."""
        if not ep:
            return False
        if not ep.get("is_playable", True):
            return False
        restrictions = ep.get("restrictions", {})
        return not (restrictions and restrictions.get("reason"))

    @staticmethod
    def _is_fully_played(ep: dict[str, Any]) -> bool:
        resume_point = ep.get("resume_point") or {}
        return bool(resume_point.get("fully_played", False))

    @classmethod
    def _is_unplayed(cls, ep: dict[str, Any] | None) -> bool:
        """True for a playable, unrestricted episode that is not fully played."""
        return cls._is_listenable(ep) and not cls._is_fully_played(ep)

    async def _load_sleep_ledger(self) -> set[str]:
        """Episode IDs a sleep build has served (see :class:`SleepEpisode`)."""
        result = await self._db.execute(select(SleepEpisode.episode_id))
        return set(result.scalars().all())

    def _episode_filter(self, playlist: Playlist, ledger: set[str]) -> EpisodeFilter:
        """What a build of ``playlist`` keeps (issue #331).

        Standard: unplayed, and never served by a sleep playlist — falling
        asleep to a finished episode makes Spotify call it partially played,
        and it mustn't come back as new. Sleep: fully played, or served by a
        sleep playlist before (for the same reason, Spotify no longer says
        it's played).
        """
        if playlist.kind == PlaylistKind.SLEEP.value:
            return lambda ep: self._is_listenable(ep) and (self._is_fully_played(ep) or ep.get("id") in ledger)
        return lambda ep: self._is_unplayed(ep) and ep.get("id") not in ledger

    async def _walk_from_head(
        self,
        spotify: SpotifyService,
        show_id: str,
        need: int | None,
        first: dict[str, Any] | None = None,
        wanted: EpisodeFilter | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read episodes in catalogue order from offset 0.

        Stops once ``need`` wanted episodes (default: unplayed) have been seen
        (``None`` means read everything up to the cap). ``first`` is the
        offset-0 page when the caller has already read it. Returns
        ``(raw_episodes, complete)`` where ``complete`` is True only if the
        whole catalogue was read.
        """
        wanted = wanted or self._is_unplayed
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        unplayed = 0
        offset = 0
        while offset < MAX_EPISODES_PER_SHOW:
            limit = min(PAGE_SIZE, MAX_EPISODES_PER_SHOW - offset)
            if offset == 0 and first is not None:
                data = first
            else:
                data = await spotify.get_show_episodes(show_id, limit=limit, offset=offset)
            page = data.get("items", [])
            if not page:
                return items, True
            # A release between two reads shifts the offsets, so a page can
            # repeat the end of the one before it.
            fresh = _unseen(page, seen)
            items.extend(fresh)
            offset += len(page)
            unplayed += sum(1 for ep in fresh if wanted(ep))
            if need is not None and unplayed >= need:
                return items, not data.get("next")
            if not data.get("next"):
                return items, True
        return items, False

    async def _walk_from_tail(
        self,
        spotify: SpotifyService,
        show_id: str,
        need: int,
        first: dict[str, Any],
        wanted: EpisodeFilter | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read episodes from the *end* of the catalogue until ``need`` wanted are found.

        Spotify only pages from the head of a show's listing, so the episodes
        at the far end (the oldest of a newest-first show, the newest of an
        oldest-first one) would otherwise mean reading the whole catalogue.
        ``first`` is the offset-0 page and gives ``total``; pages are then
        read backwards from the tail. The result keeps the catalogue order;
        ``complete`` is True when the head and tail reads met (the whole
        catalogue was seen).

        The cap applies to the tail candidates only, and the head page is
        only merged in when the reads met. If the walk stops short, the
        unread middle sits between the head and the tail, so the head must
        not compete for the tail's end. It would be trimmed in ahead of
        episodes we never looked at.

        An empty tail page means ``total`` overstated the catalogue (episodes
        counted but not returnable, e.g. outside the user's market); the walk
        then falls back to reading from the head (``_walk_from_head_fallback``)
        rather than returning nothing.
        """
        wanted = wanted or self._is_unplayed
        head: list[dict[str, Any]] = list(first.get("items", []))
        total = first.get("total")
        if not isinstance(total, int) or total <= len(head) or not first.get("next"):
            return head, True

        covered_end = len(head)  # indices [0, covered_end) are in ``head``
        tail: list[dict[str, Any]] = []
        unplayed = 0
        end = total  # exclusive index of the unread region
        while end > covered_end and len(tail) < MAX_EPISODES_PER_SHOW:
            start = max(end - PAGE_SIZE, covered_end)
            data = await spotify.get_show_episodes(show_id, limit=end - start, offset=start)
            page = data.get("items", [])
            if not page:
                # ``total`` promised episodes this offset doesn't return —
                # typically ones not available in the user's market. The
                # tail can't be located from ``total``, so read forwards
                # instead of letting the show silently contribute nothing.
                return await self._walk_from_head_fallback(spotify, show_id)
            tail = page + tail  # keep catalogue order overall
            unplayed += sum(1 for ep in page if wanted(ep))
            end = start
            if unplayed >= need:
                break

        complete = end <= covered_end
        candidates = head + tail if complete else tail

        # A release between two reads shifts offsets by one; drop any
        # episode seen twice rather than double-adding it.
        return _unseen(candidates, set()), complete

    async def _walk_from_head_fallback(
        self, spotify: SpotifyService, show_id: str
    ) -> tuple[list[dict[str, Any]], bool]:
        """Tail-walk fallback: read the catalogue forwards, up to the cap.

        Used when a tail page came back empty, i.e. ``total`` overstates what
        Spotify will actually return. Reading from the head until ``next`` runs
        out finds the real end. Past the cap the result is the newest
        :data:`MAX_EPISODES_PER_SHOW` episodes, the best available.

        Raises:
            EpisodeFetchError: nothing came back at all, so the show is
                reported as failed rather than as having no episodes.
        """
        logger.warning(f"Show {show_id}: tail page empty below the reported total; reading from the head instead")
        items, complete = await self._walk_from_head(spotify, show_id, None)
        if not items:
            raise EpisodeFetchError(f"show {show_id} returned no episodes despite a non-zero total")
        return items, complete

    async def _fetch_unplayed(
        self,
        podcast: Podcast,
        *,
        need: int | None,
        from_oldest: bool,
        wanted: EpisodeFilter | None = None,
    ) -> list[Episode]:
        """Fetch a show's unplayed episodes, reading only as much as the rule needs.

        ``wanted`` replaces "unplayed" as the test of what to keep — a sleep
        playlist keeps played episodes instead (see :meth:`_episode_filter`).

        Args:
            podcast: The podcast to fetch for.
            need: How many unplayed episodes the caller wants, or ``None`` for
                all (up to :data:`MAX_EPISODES_PER_SHOW`).
            from_oldest: The rule wants the oldest unplayed episodes (a
                serial's "next unfinished") rather than the newest. With a
                ``need``, the walk reads from whichever end of the listing
                holds them (see :func:`listed_oldest_first`).

        Returns:
            Unplayed, playable episodes newest-first, whichever way Spotify
            lists the show. The caller sorts and trims; this method only
            bounds the read.

        Raises:
            EpisodeFetchError: if Spotify could not be reached or refused the
                request. Callers must distinguish this from an empty result —
                returning ``[]`` here used to let a transient outage clear the
                user's playlist (issue #145).
        """
        spotify = await self._get_spotify_client()

        try:
            first = await spotify.get_show_episodes(podcast.spotify_id, limit=PAGE_SIZE, offset=0)
            oldest_first = listed_oldest_first(first.get("items", []))
            # The wanted episodes are at the far end of the listing when the
            # rule's direction and the listing's disagree.
            if need is not None and from_oldest != oldest_first:
                raw, complete = await self._walk_from_tail(spotify, podcast.spotify_id, need, first, wanted)
            else:
                raw, complete = await self._walk_from_head(spotify, podcast.spotify_id, need, first, wanted)
        except Exception as e:
            logger.error(f"Failed to fetch episodes for {podcast.name}: {e}")
            raise EpisodeFetchError(f"{podcast.name}: {e}") from e

        if oldest_first:
            raw = raw[::-1]

        wanted = wanted or self._is_unplayed
        kept = [
            Episode(
                id=ep["id"],
                uri=ep.get("uri") or f"spotify:episode:{ep['id']}",
                name=ep.get("name", ""),
                release_date=ep.get("release_date", ""),
                duration_ms=ep.get("duration_ms", 0),
                fully_played=self._is_fully_played(ep),
                show_id=podcast.spotify_id,
                show_name=podcast.name,
            )
            for ep in raw
            if wanted(ep)
        ]

        # Record the real count as a by-product, but only when the walk saw
        # the whole catalogue (issue #155). A limited rule reads a slice and
        # must not overwrite the count with a partial number. The timestamp
        # lets the UIs say how old the count is (issue #241).
        # Spotify's own count, whatever this build keeps.
        if complete:
            podcast.unplayed_episodes = sum(1 for ep in raw if self._is_unplayed(ep))
            podcast.unplayed_counted_at = datetime.now(UTC)

        return kept

    @staticmethod
    def sort_within_show(episodes: list[Episode], pick_from: PickFrom) -> list[Episode]:
        """Order one show's episodes the way its rule says they are listened to.

        ``episodes`` arrive newest-first (``_fetch_unplayed`` turns an
        oldest-first listing round), and that order is the only thing that
        separates episodes released on the same day: a serial that drops
        parts 1 and 2 together has part 2 first. The
        sorts are stable, so ties keep that order when picking newest and
        must be read from the reversed list when picking oldest; sorting the
        list as given put part 2 ahead of part 1, and a limit of one then
        skipped part 1 altogether.
        """
        if pick_from in (PickFrom.NEWEST, PickFrom.RANDOM):
            # Random picks are sampled after this; newest-first is just a
            # deterministic starting point.
            return sorted(episodes, key=lambda e: e.release_date_key, reverse=True)
        return sorted(reversed(episodes), key=lambda e: e.release_date_key)

    @staticmethod
    def assemble(
        contributions: list[ShowContribution],
        arrangement: str,
        date_direction: str,
        rng: random.Random | None = None,
    ) -> list[Episode]:
        """Assemble per-show contributions into the final playlist order.

        ``by_position`` concatenates the groups as given (assignment order).
        ``by_date`` merges everything by release date in ``date_direction``;
        a show whose rule resolved to ``oldest`` then keeps the slots it won
        in the merge but fills them oldest-first, so a serial is never played
        out of order. ``newest`` is only a preference and follows the
        playlist direction.
        ``shuffle`` interleaves the shows at random but keeps each show's
        episodes in the order its rule set, so a serial still plays in
        sequence; ``date_direction`` is ignored. Every call draws a fresh
        order (``rng`` is injectable for tests).

        The slot refill is done explicitly rather than by grouping a sorted
        list — a show's episodes are rarely adjacent after a date merge, which
        is what silently broke ``itertools.groupby`` before (issue #146).

        Each group arrives in its rule's order (see :meth:`sort_within_show`),
        which already settles same-day ties; the merge starts from every
        group oldest-first and reverses the whole list for ``newest_first``,
        so those ties are never re-decided by the date sort.
        """
        if arrangement == Arrangement.BY_POSITION.value:
            return [episode for group in contributions for episode in group.episodes]

        if arrangement == Arrangement.SHUFFLE.value:
            # Shuffle one token per episode, then take each show's next episode
            # in token order: a uniformly random interleaving that never
            # reorders episodes within a show.
            rng = rng or random.Random()
            queues = [iter(group.episodes) for group in contributions]
            tokens = [i for i, group in enumerate(contributions) for _ in group.episodes]
            rng.shuffle(tokens)
            return [next(queues[i]) for i in tokens]

        oldest_first_groups = [
            (group, group.episodes if group.rule.pick_from == PickFrom.OLDEST else group.episodes[::-1])
            for group in contributions
        ]
        ordered = sorted(
            (episode for _, episodes in oldest_first_groups for episode in episodes),
            key=lambda e: (e.release_date_key, e.show_id),
        )
        if date_direction != DateDirection.NEWEST_FIRST.value:
            return ordered
        ordered.reverse()

        for group, oldest_first in oldest_first_groups:
            if group.rule.pick_from != PickFrom.OLDEST:
                continue
            slots = [i for i, episode in enumerate(ordered) if episode.show_id == group.show_id]
            if len(slots) < 2:
                continue
            for slot, episode in zip(slots, oldest_first, strict=True):
                ordered[slot] = episode
        return ordered

    async def _build_playlist_content(self, playlist: Playlist) -> tuple[list[str], list[str]]:
        """Build playlist content, reporting which podcasts failed to fetch.

        Args:
            playlist: The playlist configuration.

        Returns:
            ``(episode_uris, failed_podcast_names)``. A non-empty failure list
            means the URIs are incomplete — the caller decides whether that is
            safe to write.

        Raises:
            PlaylistBuildError: if the playlist has assigned podcasts but every
                one of them failed to fetch. Writing the resulting empty list
                would clear the playlist on Spotify (issue #145).
        """
        entries = await self._get_playlist_podcasts(playlist.id)

        if not entries:
            return [], []

        contributions: list[ShowContribution] = []
        failed_podcasts: list[str] = []
        wanted = self._episode_filter(playlist, await self._load_sleep_ledger())

        for entry in entries:
            podcast = entry.podcast
            rule = resolve_rule(playlist, podcast, entry.assignment)
            # A random sample needs the whole catalogue to draw from.
            sampled = rule.pick_from == PickFrom.RANDOM
            try:
                episodes = await self._fetch_unplayed(
                    podcast,
                    need=None if rule.unlimited or sampled else rule.episode_limit,
                    from_oldest=rule.pick_from == PickFrom.OLDEST,
                    wanted=wanted,
                )
            except EpisodeFetchError:
                # Keep going: one permanently-broken show (region-locked,
                # delisted) shouldn't block the rest of the playlist forever.
                failed_podcasts.append(podcast.name)
                continue

            episodes = self.sort_within_show(episodes, rule.pick_from)
            if sampled:
                episodes = self._rng.sample(
                    episodes, len(episodes) if rule.unlimited else min(rule.episode_limit, len(episodes))
                )
            elif not rule.unlimited:
                episodes = episodes[: rule.episode_limit]
            contributions.append(ShowContribution(show_id=podcast.spotify_id, rule=rule, episodes=episodes))

        if failed_podcasts and len(failed_podcasts) == len(entries):
            # Nothing fetched. An empty write here would wipe the playlist,
            # so refuse it and let the next run retry (issue #145).
            raise PlaylistBuildError(
                f"All {len(entries)} podcast(s) failed to fetch; refusing to overwrite '{playlist.name}' with an empty list"
            )

        if failed_podcasts:
            logger.warning(
                f"Playlist '{playlist.name}' built without {len(failed_podcasts)} "
                f"of {len(entries)} podcast(s): {', '.join(failed_podcasts)}"
            )

        ordered = self.assemble(contributions, playlist.arrangement, playlist.date_direction)
        return [ep.uri for ep in ordered], failed_podcasts

    async def _ensure_spotify_playlist(self, playlist: Playlist) -> str:
        """Ensure a Spotify playlist exists, creating one if needed.

        Args:
            playlist: The playlist configuration.

        Returns:
            The Spotify playlist ID.
        """
        if playlist.spotify_playlist_id:
            return playlist.spotify_playlist_id

        # Create a new Spotify playlist
        spotify = await self._get_spotify_client()

        spotify_playlist = await spotify.create_playlist(
            name=playlist.name,
            description=spotify_playlist_description(playlist.name),
            public=False,
        )

        # Save the Spotify playlist ID — commit, not just flush. The playlist
        # already exists on Spotify (a committed external side effect); if a
        # later build step fails and the session rolls back, a flushed-only
        # write is forgotten and the next run creates a duplicate (issue
        # #175). Mid-flow commit is safe: the session factory uses
        # expire_on_commit=False.
        playlist.spotify_playlist_id = spotify_playlist["id"]
        await self._db.commit()

        logger.info(f"Created Spotify playlist '{playlist.name}' with ID {playlist.spotify_playlist_id}")

        return playlist.spotify_playlist_id

    async def _record_sleep_served(self, episode_uris: list[str]) -> None:
        """Add the episodes a sleep build just wrote to the ledger (issue #331).

        Runs under ``playlist_write_lock`` like every build, so the
        read-then-insert can't race another writer.
        """
        ids = {uri.rsplit(":", 1)[-1] for uri in episode_uris if uri.startswith("spotify:episode:")}
        if not ids:
            return
        now = datetime.now(UTC)
        result = await self._db.execute(select(SleepEpisode).where(SleepEpisode.episode_id.in_(ids)))
        for row in result.scalars().all():
            row.last_served_at = now
            ids.discard(row.episode_id)
        self._db.add_all(SleepEpisode(episode_id=i, first_served_at=now, last_served_at=now) for i in ids)

    async def update_playlist(self, playlist: Playlist) -> PlaylistUpdateResult:
        """Update a single playlist, sharing one HTTP connection for the build."""
        async with self._shared_http_client():
            return await self._update_playlist(playlist)

    @staticmethod
    def _skipped(playlist: Playlist) -> PlaylistUpdateResult:
        logger.info(f"Skipping disabled playlist '{playlist.name}'")
        return PlaylistUpdateResult(
            playlist_id=playlist.id,
            playlist_name=playlist.name,
            success=True,
            episode_count=0,
            skipped=True,
        )

    async def _update_playlist(self, playlist: Playlist) -> PlaylistUpdateResult:
        """Update a single playlist based on its assigned podcasts.

        If the playlist doesn't have a Spotify playlist ID, one will be created.

        Args:
            playlist: The playlist to update.

        Returns:
            Result of the update operation.
        """
        # A disabled playlist is never written to, by any path — scheduled
        # rebuild, cleanup or a manual run (issue #239). The gate lives here
        # so no caller can write one by accident; the routers refuse a manual
        # run before they get this far.
        if not playlist.is_enabled:
            return self._skipped(playlist)

        # Read before anything can fail: after a failed flush the row is
        # expired and unreadable until the session is rolled back.
        playlist_id, playlist_name = playlist.id, playlist.name

        try:
            # Build episode list (may take many minutes for users with deep
            # back-catalogues — issue #89). Raises PlaylistBuildError rather
            # than returning an empty list when every fetch failed, so a
            # transient outage can't clear the playlist (issue #145).
            episode_uris, failed_podcasts = await self._build_playlist_content(playlist)

            # Re-acquire a fresh token immediately before the write. The
            # build step above may have taken long enough for the cached
            # token to age out; _get_spotify_client routes through
            # TokenManager.get_token, which refreshes if under the
            # 5-minute threshold. force_refresh handles the residual race
            # where the token expires between this check and Spotify
            # actually processing the request.
            spotify = await self._get_spotify_client()
            # The build can take minutes and PATCH /playlists/{id} doesn't wait
            # for it, so act on the row as it is now: disabled means don't
            # write, and a changed link means write to the new one (issue #435).
            await self._db.refresh(playlist)
            if not playlist.is_enabled:
                return self._skipped(playlist)
            # Creates the Spotify playlist if there isn't one yet.
            spotify_playlist_id = await self._ensure_spotify_playlist(playlist)
            await spotify.replace_playlist_items(
                spotify_playlist_id,
                episode_uris,
            )

            # Update last_updated_at — and commit, together with any unplayed
            # counts recorded during the fetch. A flush would open SQLite's
            # single write transaction and hold it across the *next*
            # playlist's Spotify calls, so every other writer (a rotated
            # refresh token, any request) timed out with "database is
            # locked" until the whole run finished.
            now = datetime.now(UTC)
            playlist.last_updated_at = now
            # The build's outcome travels in the same commit (issue #246).
            playlist.last_run_at = now
            if failed_podcasts:
                playlist.last_run_status = LastRunStatus.PARTIAL.value
                playlist.last_run_error = _clip(f"Episodes could not be fetched for: {', '.join(failed_podcasts)}")
            else:
                playlist.last_run_status = LastRunStatus.SUCCESS.value
                playlist.last_run_error = None
            if playlist.kind == PlaylistKind.SLEEP.value:
                await self._record_sleep_served(episode_uris)
            await self._db.commit()

            logger.info(f"Updated playlist '{playlist.name}' with {len(episode_uris)} episodes")

            if failed_podcasts:
                # The write went through, but on incomplete data. Report it as
                # a failure so the SyncLog and the UI don't imply the playlist
                # is a faithful rebuild (issue #145).
                return PlaylistUpdateResult(
                    playlist_id=playlist.id,
                    playlist_name=playlist.name,
                    success=False,
                    episode_count=len(episode_uris),
                    error=f"Episodes could not be fetched for: {', '.join(failed_podcasts)}",
                    partial=True,
                )

            return PlaylistUpdateResult(
                playlist_id=playlist.id,
                playlist_name=playlist.name,
                success=True,
                episode_count=len(episode_uris),
            )

        except Exception as e:
            logger.error(f"Failed to update playlist '{playlist_name}': {e}")
            # Roll back so a failed flush/commit doesn't leave the session
            # unusable (PendingRollbackError) for the rest of the run, then
            # reload the row the rollback expired: callers keep reading it,
            # and a lazy load can't run under asyncio.
            await self._db.rollback()
            try:
                await self._db.refresh(playlist)
            except Exception as refresh_error:
                logger.warning(f"Could not reload playlist '{playlist_name}' after rollback: {refresh_error}")
            else:
                await self._record_failed_run(playlist, e)
            return PlaylistUpdateResult(
                playlist_id=playlist_id,
                playlist_name=playlist_name,
                success=False,
                episode_count=0,
                error=str(e),
                exception=e,
            )

    async def _record_failed_run(self, playlist: Playlist, exc: BaseException) -> None:
        """Store a failed build as the playlist's last run (issue #246).

        Best effort: the run has already failed, and a failure to record that
        must not turn into a second one.
        """
        playlist_id = playlist.id
        try:
            playlist.last_run_status = LastRunStatus.FAILED.value
            playlist.last_run_error = describe_build_failure(exc)
            playlist.last_run_at = datetime.now(UTC)
            await self._db.commit()
        except Exception as record_error:
            logger.warning(f"Could not record the failed run of playlist {playlist_id}: {record_error}")
            try:
                await self._db.rollback()
                await self._db.refresh(playlist)
            except Exception as reload_error:
                logger.warning(f"Could not reload playlist {playlist_id} after that: {reload_error}")

    async def update_all_playlists(self) -> list[PlaylistUpdateResult]:
        """Update all enabled playlists.

        Disabled playlists are filtered out here as well as gated in
        ``update_playlist`` (issue #239).

        Returns:
            List of results for each playlist update.
        """
        result = await self._db.execute(
            select(Playlist).where((Playlist.user_id == self._user.id) & (Playlist.is_enabled == True))
        )
        playlists = result.scalars().all()

        results = []
        async with self._shared_http_client():
            for playlist in playlists:
                # Reload: this playlist may have been disabled, relinked or
                # changed while the ones before it were built (issue #435), and
                # a failed update expires every loaded row.
                try:
                    await self._db.refresh(playlist)
                except Exception as e:
                    logger.warning(f"Skipping playlist {sa_inspect(playlist).identity}: could not reload it: {e}")
                    continue
                result = await self.update_playlist(playlist)
                results.append(result)

        return results
