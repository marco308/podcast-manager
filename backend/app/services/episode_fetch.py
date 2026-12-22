"""Reads a show's episodes from Spotify, only as far as a rule needs.

Which episodes count is an :data:`EpisodeFilter`; how many, and from which end
of the show, comes from the assignment's rule. See
docs/design/assignment-rules.md.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.models.playlist import Playlist, PlaylistKind
from app.models.podcast import Podcast
from app.services.playlist_ordering import Episode, listed_oldest_first
from app.services.spotify import SpotifyService

logger = logging.getLogger(__name__)

# Per-show fetch cap. Bounds the work for an unlimited rule on a show with a
# huge back-catalogue; a limited rule stops as soon as it has enough.
MAX_EPISODES_PER_SHOW = 500
# Spotify's page size for /shows/{id}/episodes.
PAGE_SIZE = 50

# Decides whether a raw Spotify episode belongs in a build.
EpisodeFilter = Callable[[dict[str, Any] | None], bool]


class EpisodeFetchError(Exception):
    """Raised when a podcast's episodes could not be fetched from Spotify.

    Previously a failed fetch was swallowed and reported as "no unplayed
    episodes", which is indistinguishable from a genuinely empty podcast —
    see ``PlaylistBuildError`` in ``playlist_builder`` for why that mattered (issue #145).
    """


def is_listenable(ep: dict[str, Any] | None) -> bool:
    """True for a playable, unrestricted episode."""
    if not ep:
        return False
    if not ep.get("is_playable", True):
        return False
    restrictions = ep.get("restrictions", {})
    return not (restrictions and restrictions.get("reason"))


def is_fully_played(ep: dict[str, Any]) -> bool:
    resume_point = ep.get("resume_point") or {}
    return bool(resume_point.get("fully_played", False))


def is_unplayed(ep: dict[str, Any] | None) -> bool:
    """True for a playable, unrestricted episode that is not fully played."""
    return is_listenable(ep) and not is_fully_played(ep)


def episode_filter(playlist: Playlist, ledger: set[str]) -> EpisodeFilter:
    """What a build of ``playlist`` keeps (issue #331).

    Standard: unplayed, and never served by a sleep playlist — falling
    asleep to a finished episode makes Spotify call it partially played,
    and it mustn't come back as new. Sleep: fully played, or served by a
    sleep playlist before (for the same reason, Spotify no longer says
    it's played).
    """
    if playlist.kind == PlaylistKind.SLEEP.value:
        return lambda ep: is_listenable(ep) and (is_fully_played(ep) or ep.get("id") in ledger)
    return lambda ep: is_unplayed(ep) and ep.get("id") not in ledger


def _unseen(episodes: list[dict[str, Any]], seen: set[str]) -> list[dict[str, Any]]:
    """``episodes`` without the unavailable (null) ones and those in ``seen``, which it adds to."""
    fresh = []
    for ep in episodes:
        ep_id = ep.get("id") if ep else None
        if ep_id and ep_id not in seen:
            seen.add(ep_id)
            fresh.append(ep)
    return fresh


async def walk_from_head(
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
    wanted = wanted or is_unplayed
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


async def walk_from_tail(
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
    then falls back to reading from the head (``walk_from_head_fallback``)
    rather than returning nothing.
    """
    wanted = wanted or is_unplayed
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
            return await walk_from_head_fallback(spotify, show_id)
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


async def walk_from_head_fallback(spotify: SpotifyService, show_id: str) -> tuple[list[dict[str, Any]], bool]:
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
    items, complete = await walk_from_head(spotify, show_id, None)
    if not items:
        raise EpisodeFetchError(f"show {show_id} returned no episodes despite a non-zero total")
    return items, complete


async def fetch_episodes(
    spotify: SpotifyService,
    podcast: Podcast,
    *,
    need: int | None,
    from_oldest: bool,
    wanted: EpisodeFilter | None = None,
) -> list[Episode]:
    """Fetch a show's unplayed episodes, reading only as much as the rule needs.

    ``wanted`` replaces "unplayed" as the test of what to keep — a sleep
    playlist keeps played episodes instead (see :func:`episode_filter`).

    Args:
        spotify: Client to read with.
        podcast: The podcast to fetch for.
        need: How many unplayed episodes the caller wants, or ``None`` for
            all (up to :data:`MAX_EPISODES_PER_SHOW`).
        from_oldest: The rule wants the oldest unplayed episodes (a
            serial's "next unfinished") rather than the newest. With a
            ``need``, the walk reads from whichever end of the listing
            holds them (see :func:`listed_oldest_first`).

    Returns:
        Unplayed, playable episodes newest-first, whichever way Spotify
        lists the show. The caller sorts and trims; this function only
        bounds the read.

    Raises:
        EpisodeFetchError: if Spotify could not be reached or refused the
            request. Callers must distinguish this from an empty result —
            returning ``[]`` here used to let a transient outage clear the
            user's playlist (issue #145).
    """
    try:
        first = await spotify.get_show_episodes(podcast.spotify_id, limit=PAGE_SIZE, offset=0)
        oldest_first = listed_oldest_first(first.get("items", []))
        # The wanted episodes are at the far end of the listing when the
        # rule's direction and the listing's disagree.
        if need is not None and from_oldest != oldest_first:
            raw, complete = await walk_from_tail(spotify, podcast.spotify_id, need, first, wanted)
        else:
            raw, complete = await walk_from_head(spotify, podcast.spotify_id, need, first, wanted)
    except Exception as e:
        logger.error(f"Failed to fetch episodes for {podcast.name}: {e}")
        raise EpisodeFetchError(f"{podcast.name}: {e}") from e

    if oldest_first:
        raw = raw[::-1]

    wanted = wanted or is_unplayed
    kept = [
        Episode(
            id=ep["id"],
            uri=ep.get("uri") or f"spotify:episode:{ep['id']}",
            name=ep.get("name", ""),
            release_date=ep.get("release_date", ""),
            duration_ms=ep.get("duration_ms", 0),
            fully_played=is_fully_played(ep),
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
        podcast.unplayed_episodes = sum(1 for ep in raw if is_unplayed(ep))
        podcast.unplayed_counted_at = datetime.now(UTC)

    return kept
