// Works out what saving the playlist form sends for the playlist's podcasts.
// Pure (no React, no API), so it can be unit-tested.
import type { PickFrom, PlaylistKind, PlaylistPodcastsReplace } from '../../types';

// The parts of an editor row that are saved.
export interface MembershipRow {
  id: number;
  episode_limit: number | null;
  pick_from: PickFrom | null;
}

// The body for PUT /playlists/{id}/podcasts, or null if nothing changed.
// `shownRows` is the list the editor opened with. The server gets its ids so
// it can tell a podcast the user removed from one they never saw (issue #431).
export function membershipToSave(
  shownRows: MembershipRow[],
  draftRows: MembershipRow[],
  kind: PlaylistKind
): PlaylistPodcastsReplace | null {
  // A standard playlist can't keep a `random` override; the server clears
  // those when the kind changes, so the draft drops them too.
  const rows = draftRows.map((r) =>
    kind !== 'sleep' && r.pick_from === 'random' ? { ...r, pick_from: null } : r
  );
  const changed =
    rows.length !== shownRows.length ||
    rows.some((r, i) => {
      const shown = shownRows[i];
      return (
        shown.id !== r.id ||
        shown.episode_limit !== r.episode_limit ||
        shown.pick_from !== r.pick_from
      );
    });
  if (!changed) return null;

  return {
    items: rows.map(({ id, episode_limit, pick_from }) => ({
      podcast_id: id,
      episode_limit,
      pick_from,
    })),
    shown_podcast_ids: shownRows.map((r) => r.id),
  };
}
