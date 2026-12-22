"""The order episodes play in: within one show, and across a playlist.

Pure functions over episodes already fetched, with no Spotify or database
access. See docs/design/assignment-rules.md.
"""

import random
from dataclasses import dataclass
from datetime import date
from typing import Any

from app.models.playlist import Arrangement, DateDirection, PickFrom
from app.services.assignment_rules import ResolvedRule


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
class ShowContribution:
    """What one assignment contributed to a build: its rule and its episodes."""

    show_id: str
    rule: ResolvedRule
    episodes: list[Episode]


def sort_within_show(episodes: list[Episode], pick_from: PickFrom) -> list[Episode]:
    """Order one show's episodes the way its rule says they are listened to.

    ``episodes`` arrive newest-first (``fetch_episodes`` turns an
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

    Each group arrives in its rule's order (see :func:`sort_within_show`),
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
