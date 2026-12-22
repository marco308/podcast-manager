// The playlist form's fields, and how they map to and from the API's.
import type {
  Arrangement,
  DateDirection,
  PickFrom,
  Playlist,
  PlaylistCreate,
  PlaylistKind,
  PlaylistPodcast,
} from '../../types';
import type { EditorRow } from './PlaylistPodcastsEditor';

// The form keeps the episode limit as a mode plus an optional custom count so
// the Select can offer "All / Latest only / Up to…" while the API sees a single
// integer (0 = all, 1 = latest, n = up to n).
export type EpisodeLimitMode = 'all' | 'latest' | 'custom';

export interface PlaylistFormValues {
  name: string;
  kind: PlaylistKind;
  spotify_playlist_id?: string | null;
  arrangement: Arrangement;
  date_direction: DateDirection;
  episode_limit_mode: EpisodeLimitMode;
  custom_episode_limit?: number;
  default_pick_from: PickFrom;
  is_enabled: boolean;
}

function limitToMode(limit: number): EpisodeLimitMode {
  if (limit === 0) return 'all';
  if (limit === 1) return 'latest';
  return 'custom';
}

export function modeToLimit(mode: EpisodeLimitMode, custom: number | undefined): number {
  if (mode === 'all') return 0;
  if (mode === 'latest') return 1;
  return custom ?? 2;
}

// What choosing Sleep presets (the server's sleep defaults,
// docs/design/sleep-playlists.md). The user can still change any of them.
export const SLEEP_PRESET: Partial<PlaylistFormValues> = {
  arrangement: 'shuffle',
  default_pick_from: 'random',
  episode_limit_mode: 'custom',
  custom_episode_limit: 10,
};

const NEW_PLAYLIST_VALUES: PlaylistFormValues = {
  name: '',
  kind: 'standard',
  arrangement: 'by_position',
  date_direction: 'oldest_first',
  episode_limit_mode: 'all',
  custom_episode_limit: undefined,
  default_pick_from: 'newest',
  is_enabled: true,
};

export function valuesFor(playlist: Playlist | null): PlaylistFormValues {
  if (!playlist) return NEW_PLAYLIST_VALUES;
  const mode = limitToMode(playlist.default_episode_limit);
  return {
    name: playlist.name,
    kind: playlist.kind ?? 'standard',
    spotify_playlist_id: playlist.spotify_playlist_id ?? undefined,
    arrangement: playlist.arrangement,
    date_direction: playlist.date_direction,
    episode_limit_mode: mode,
    custom_episode_limit: mode === 'custom' ? playlist.default_episode_limit : undefined,
    default_pick_from: playlist.default_pick_from,
    is_enabled: playlist.is_enabled,
  };
}

// The request body for the settings part of the form. The same fields serve
// create and update.
export function settingsFrom(values: PlaylistFormValues) {
  return {
    name: values.name,
    kind: values.kind,
    // null, not undefined: the server reads a present-and-null as "unlink"
    // and an absent field as "leave the link alone".
    spotify_playlist_id: values.spotify_playlist_id ?? null,
    is_enabled: values.is_enabled,
    default_episode_limit: modeToLimit(values.episode_limit_mode, values.custom_episode_limit),
    default_pick_from:
      values.kind !== 'sleep' && values.default_pick_from === 'random'
        ? 'newest'
        : values.default_pick_from,
    arrangement: values.arrangement,
    date_direction: values.date_direction,
  } satisfies PlaylistCreate;
}

export function rowsFor(members: PlaylistPodcast[]): EditorRow[] {
  return members.map((m) => ({
    id: m.id,
    name: m.name,
    publisher: m.publisher,
    image_url: m.image_url,
    is_sequential: m.is_sequential,
    episode_limit: m.override.episode_limit,
    pick_from: m.override.pick_from,
  }));
}
